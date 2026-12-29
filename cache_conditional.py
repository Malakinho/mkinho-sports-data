"""Proposed optional central v3 producer. One request per league per run:
initial/changed full refresh, one bounded scheduled table-basis refresh, OR
one cheap group-change poll. No live polling,
new schedule, app integration, public upload, or automatic API retry.
"""
from collections import Counter
from datetime import datetime,timezone,timedelta
from pathlib import Path
from email.utils import parsedate_to_datetime
import copy,json,os,random,re,time
import urllib.error,urllib.request

from normalize_multi import SPECS,MAX_BUNDLE,MAX_RAW,utc,strict_json,num
from normalize_v3 import (normalize_grouped,bundle_grouped,load_grouped,
    observation,canonical_change,compare_change,check_change)
# Reuse validated v2 helper utilities, not its producer or output path.
from cache_common import NoRedirect,wall_timeout,select_season,atomic_write,REQUEST_TIMEOUT
from match_details import FILENAME,normalize_details,update_details

OUTPUT=Path(__file__).parent/"data"/"competitions-v3.json"
STATE=Path(__file__).parent/"data"/"competitions-v3-poll-state.json"
API="https://api.openligadb.de/"
UA="MKinho-Sports-Data/3 (+https://github.com/Malakinho/mkinho-sports-data/issues)"
STATE_SCHEMA="mkinho-sports-poll-state/v1"
STATE_LIMIT=32*1024
POLL_LIMIT=512
STATE_FIELDS={"schema","lastSlot","lastRunUtc","blockedUntilUtc","failures","leagues"}
TABLE_REFRESH_FIELD="tableRefreshNext"
TABLE_LEAGUES=("bl3","bl2")
TABLE_REFRESH_AGE=timedelta(hours=36)
LEAGUE_STATE={"season","pollCount","pending"}
PENDING_FIELDS={"groupId","sourceChangeStamp"}

class UpstreamBackoff(Exception):
    def __init__(self,status,retry_after=None):
        super().__init__("upstream backoff required")
        self.status=status
        self.retry_after=retry_after

def request(cid,season,group=None):
    if cid not in SPECS or type(season)!=int or not 2000<=season<=2100:raise ValueError("unapproved request")
    if group is not None:num(group,1,500)
    endpoint="getmatchdata" if group is None else "getlastchangedate"
    url=f"{API}{endpoint}/{cid}/{season}"+("" if group is None else f"/{group}")
    limit=MAX_RAW if group is None else POLL_LIMIT
    req=urllib.request.Request(url,headers={"User-Agent":UA,"Accept":"application/json"})
    try:
        with wall_timeout(REQUEST_TIMEOUT):
            with urllib.request.build_opener(NoRedirect()).open(req,timeout=REQUEST_TIMEOUT) as reply:
                if reply.geturl()!=url or reply.status!=200:raise ValueError("unexpected upstream response")
                declared=reply.headers.get("Content-Length")
                if declared is not None and (not declared.isdecimal() or int(declared)>limit):raise ValueError("oversized upstream response")
                mime=reply.headers.get_content_type()
                if mime not in ("application/json","text/json","text/plain"):raise ValueError("unexpected content type")
                raw=reply.read(limit+1)
                if not raw or len(raw)>limit:raise ValueError("empty/oversized response")
                if group is None:return raw
                # Swagger documents date-time string for JSON and text/plain.
                # No HTML, untyped fallback or locale-dependent parsing.
                plain=raw.decode("utf-8",errors="strict").strip() if mime=="text/plain" else None
                marker=plain if plain is not None and not plain.startswith('"') else strict_json(raw)
                return canonical_change(marker)
    except urllib.error.HTTPError as error:
        if error.code==429 or 500<=error.code<=599:
            raise UpstreamBackoff(error.code,error.headers.get("Retry-After")) from None
        raise

def state_initial():return dict(schema=STATE_SCHEMA,lastSlot=None,lastRunUtc=None,blockedUntilUtc=None,failures=0,leagues={})
def slot(now):return now.strftime("%Y-%m-%d")+("-AM" if now.hour<12 else "-PM")
def validate_state(state):
    if not isinstance(state,dict) or set(state) not in (STATE_FIELDS,STATE_FIELDS|{TABLE_REFRESH_FIELD}) or state["schema"]!=STATE_SCHEMA:
        raise ValueError("invalid poll state")
    if TABLE_REFRESH_FIELD in state and state[TABLE_REFRESH_FIELD] not in TABLE_LEAGUES:
        raise ValueError("invalid table refresh rotation")
    last=state["lastSlot"]
    if last is not None:
        if not isinstance(last,str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}-(AM|PM)",last):
            raise ValueError("invalid run slot")
        datetime.strptime(last[:10],"%Y-%m-%d")
    run=state["lastRunUtc"]
    if (last is None)!=(run is None):raise ValueError("inconsistent run timestamp")
    if run is not None and slot(utc(run))!=last:raise ValueError("inconsistent run slot")
    if state["blockedUntilUtc"] is not None:utc(state["blockedUntilUtc"])
    num(state["failures"],0,4)
    leagues=state["leagues"]
    if not isinstance(leagues,dict) or len(leagues)>len(SPECS):raise ValueError("invalid league state")
    for cid,item in leagues.items():
        if cid not in SPECS or not isinstance(item,dict) or set(item)!=LEAGUE_STATE:raise ValueError("invalid league polling state")
        num(item["season"],2000,2100);num(item["pollCount"],0,1_000_000)
        pending=item["pending"]
        if pending is not None:
            if not isinstance(pending,dict) or set(pending)!=PENDING_FIELDS:raise ValueError("invalid pending change")
            num(pending["groupId"],1,500)
            if canonical_change(pending["sourceChangeStamp"])!=pending["sourceChangeStamp"]:raise ValueError("noncanonical pending marker")
    return state

def load_state(path):
    if not path.exists():return state_initial()
    with path.open("rb") as f:raw=f.read(STATE_LIMIT+1)
    if len(raw)>STATE_LIMIT:raise ValueError("oversized poll state")
    return validate_state(strict_json(raw))

def save_state(path,state):
    validate_state(state)
    raw=(json.dumps(state,separators=(",",":"),sort_keys=True)+"\n").encode()
    if len(raw)>STATE_LIMIT:raise ValueError("oversized poll state")
    atomic_write(path,raw)

def load_existing(path,now):
    if not path.exists():return {}
    with path.open("rb") as f:raw=f.read(MAX_BUNDLE+1)
    return load_grouped(raw,now)

def retry_after(value,now):
    if value is None:return now
    try:
        if value.isdecimal() and len(value)<=9:return now+timedelta(seconds=int(value))
        parsed=parsedate_to_datetime(value)
        if parsed.tzinfo is None:return now
        return parsed.astimezone(timezone.utc)
    except (ValueError,TypeError,OverflowError):return now

def stop_backoff(state,error,now):
    failures=min(state["failures"]+1,4)
    state["failures"]=failures
    exponential=now+timedelta(hours=12*(2**(failures-1)))
    state["blockedUntilUtc"]=observation(max(exponential,retry_after(error.retry_after,now)))

def choose_group(comp,now,poll_count):
    """Prioritize active/recent and upcoming groups, but rotate every fourth
    poll through oldest verified group so older corrections are not starved."""
    groups={g["groupId"]:g for g in comp["groupVerification"]}
    by_group={gid:[] for gid in groups}
    for row in comp["matches"]:
        by_group[row["groupId"]].append(utc(row["kickoffUtc"]))
    oldest=lambda gid:(groups[gid]["verifiedAtUtc"],gid)
    if poll_count%4==3:return min(groups,key=oldest)
    recent=now-timedelta(hours=36);soon=now+timedelta(days=3)
    def rank(gid):
        dates=by_group[gid]
        # Active/near starts win, then nearest group by next or last start.
        near=any(recent<=d<=soon for d in dates)
        distance=min(abs((d-now).total_seconds()) for d in dates)
        return (0 if groups[gid]["needsRefresh"] else 1 if near else 2,
                groups[gid]["verifiedAtUtc"] if near else "",distance,gid)
    return min(groups,key=rank)

def choose_table_refresh(previous,state,now):
    """One *replacement* for a normal group poll, only for the two table leagues.
    No extra request; rotate even when an actual selected attempt fails. Avoid
    bypassing a known pending revision or the ordinary season/import path.
    """
    next_league=state.get(TABLE_REFRESH_FIELD,TABLE_LEAGUES[0])
    for cid in (next_league,*(x for x in TABLE_LEAGUES if x!=next_league)):
        old=previous.get(cid)
        season=select_season(cid,now)
        ls=state["leagues"].get(cid)
        if (old is not None and ls is not None and old["season"]==season==ls["season"]
                and ls["pending"] is None and not any(g["needsRefresh"] for g in old["groupVerification"])
                and now-utc(old["fetchedAtUtc"])>=TABLE_REFRESH_AGE):
            return cid
    return None


def validate_table_refresh(old,item,spec):
    """Reject partial/rolled-back full responses before refreshing observations.
    Ordinary normalizer validates exact teams, round robin and result coverage;
    additionally require the complete expected matchday shape and no rollback
    against any prior observed group revision.
    """
    expected_groups=set(range(1,2*(spec.teams-1)+1))
    groups={g["groupId"]:g for g in item["groupVerification"]}
    if set(groups)!=expected_groups:
        raise ValueError("incomplete scheduled table refresh groups")
    if Counter(m["groupId"] for m in item["matches"])!=Counter({g:spec.teams//2 for g in expected_groups}):
        raise ValueError("incomplete scheduled table refresh fixtures")
    for g in old["groupVerification"]:
        current=groups.get(g["groupId"])
        if current is None or compare_change(current["sourceChangeStamp"],g["sourceChangeStamp"]) not in (0,1):
            raise ValueError("scheduled table refresh rolled back observed revision")
    prior={(m["team1Id"],m["team2Id"]):m for m in old["matches"]}
    for row in item["matches"]:
        before=prior.get((row["team1Id"],row["team2Id"]))
        if before is not None and before["finalScore"] is not None and row["finalScore"] is None:
            raise ValueError("scheduled table refresh lost a known final score")


def jitter():time.sleep(random.SystemRandom().uniform(1.1,2.9))

def update(output=OUTPUT,state_path=STATE,fetch=request,now=None,pause=jitter,details_path=None,scheduled=False):
    """Inject fetch/time/pause for deterministic offline tests. A marker
    change schedules a full fetch at the NEXT normal invocation; no pair
    of requests to the same league in a single run, even on failure.
    On an ordinary schedule only, one due table-basis retrieval may replace
    a marker poll; all original transport, backoff and revision guards apply."""
    testing=now is not None
    clock=now or datetime.now(timezone.utc)
    if clock.tzinfo is None:raise ValueError("UTC clock required")
    clock=clock.astimezone(timezone.utc).replace(microsecond=0)
    output=Path(output);state_path=Path(state_path)
    previous=load_existing(output,clock);state=load_state(state_path)
    result=copy.deepcopy(previous)
    details_path=Path(details_path) if details_path is not None else output.parent/FILENAME
    details_updates=[]
    report=dict(downloaded=[],verified=[],pending=[],failed=[],deferred=[],backoff=None)
    current_slot=slot(clock)
    # Lexical AM/PM date sort also blocks clock rollback/repeated dispatch.
    if state["lastSlot"] is not None and state["lastSlot"]>=current_slot:
        report["deferred"].append("already-run-slot")
        return report
    if state["blockedUntilUtc"] is not None and utc(state["blockedUntilUtc"])>clock:
        report["backoff"]=state["blockedUntilUtc"]
        return report
    # Manual dispatch around noon/midnight must not bypass the broad
    # minimum spacing between upstream requests of adjacent slots.
    if state["lastRunUtc"] is not None and clock-utc(state["lastRunUtc"])<timedelta(hours=6):
        report["deferred"].append("minimum-run-spacing")
        return report
    state["lastSlot"]=current_slot
    state["lastRunUtc"]=observation(clock)
    dirty=False
    table_refresh=choose_table_refresh(previous,state,clock) if scheduled else None
    def observed():
        return clock if testing else datetime.now(timezone.utc).replace(microsecond=0)
    for cid,spec in SPECS.items():
        season=select_season(cid,clock)
        if season is None:
            report["deferred"].append(cid);continue
        old=result.get(cid)
        if old is not None and utc(old["fetchedAtUtc"])>=clock:
            report["deferred"].append(cid);continue
        ls=state["leagues"].get(cid)
        if ls is None or ls["season"]!=season:
            ls=dict(season=season,pollCount=0,pending=None)
            state["leagues"][cid]=ls
        pending=ls["pending"]
        new=old is None or old["season"]!=season
        if pending is not None and not new:
            prior_group=next((g for g in old["groupVerification"] if g["groupId"]==pending["groupId"]),None)
            if (prior_group is None or not prior_group["needsRefresh"] or
                    compare_change(pending["sourceChangeStamp"],prior_group["sourceChangeStamp"])!=1):
                # If state and snapshot were not committed together (or were
                # restored from different versions), require a new cheap poll
                # rather than permitting an unsupported full refresh.
                ls["pending"]=None;pending=None
        pause()  # jitter all requests, max one per league in this slot
        try:
            periodic_table=(cid==table_refresh and not new and pending is None)
            if new or pending is not None or periodic_table:
                if periodic_table:
                    # Consume the single selected rotation attempt even if its
                    # response fails. Only one request to this league per slot.
                    state[TABLE_REFRESH_FIELD]=next(x for x in TABLE_LEAGUES if x!=cid)
                    report["table_basis_attempt"]=cid
                raw=fetch(cid,season,None)
                actual=observed();checked=observation(actual)
                item=normalize_grouped(raw,spec,season,checked)
                if periodic_table:
                    validate_table_refresh(old,item,spec)
                if pending is not None and not new:
                    g=next((x for x in item["groupVerification"] if x["groupId"]==pending["groupId"]),None)
                    if g is None or compare_change(g["sourceChangeStamp"],pending["sourceChangeStamp"]) not in (0,1):
                        raise ValueError("full response does not contain observed group revision")
                proposed=dict(result);proposed[cid]=item
                bundle_grouped([proposed[key] for key in SPECS if key in proposed],actual)
                result=proposed;dirty=True;ls["pending"]=None
                report["downloaded"].append(cid)
                # Extract only after the core full response and revision pass
                # validation. Optional data must not delay or reject fixtures.
                try:
                    details_updates.append(normalize_details(raw,item))
                except Exception as error:
                    report.setdefault("details_failed",[]).append((cid,type(error).__name__))
            else:
                gid=choose_group(old,clock,ls["pollCount"])
                ls["pollCount"]=(ls["pollCount"]+1)%1_000_000
                marker=check_change(fetch(cid,season,gid),observed())
                group=next(g for g in old["groupVerification"] if g["groupId"]==gid)
                change=compare_change(marker,group["sourceChangeStamp"])
                if change is None or change<0:raise ValueError("incomparable or older marker")
                if change==0:
                    if group["needsRefresh"]:
                        raise ValueError("known changed group requires full validation")
                    # Only this group's verification is current. Do NOT
                    # advance the actual full download timestamp or any
                    # other group, and do not infer confirmed live status.
                    item=copy.deepcopy(old)
                    next(g for g in item["groupVerification"] if g["groupId"]==gid)["verifiedAtUtc"]=observation(observed())
                    proposed=dict(result);proposed[cid]=item
                    bundle_grouped([proposed[key] for key in SPECS if key in proposed],observed())
                    result=proposed;dirty=True;report["verified"].append((cid,gid))
                else:
                    # Known-changed data is immediately visibly invalidated,
                    # not merely kept looking fresh until the next run.
                    item=copy.deepcopy(old)
                    next(g for g in item["groupVerification"] if g["groupId"]==gid)["needsRefresh"]=True
                    proposed=dict(result);proposed[cid]=item
                    bundle_grouped([proposed[key] for key in SPECS if key in proposed],observed())
                    result=proposed;dirty=True
                    ls["pending"]=dict(groupId=gid,sourceChangeStamp=marker)
                    report["pending"].append((cid,gid))
        except UpstreamBackoff as error:
            # Provider overload applies to the shared server/IP. Do not
            # immediately retry this league or continue through others.
            stop_backoff(state,error,observed())
            report["failed"].append((cid,f"HTTP {error.status}"))
            report["backoff"]=state["blockedUntilUtc"]
            break
        except Exception as error:
            report["failed"].append((cid,type(error).__name__))
            # A bad changed-group fetch keeps the old verified data. Require
            # a new lightweight poll before another heavy retry; no loop.
            if pending is not None:ls["pending"]=None
    # A complete run without overload clears backoff. Do not reset the
    # exponential counter after just one success before another HTTP 429.
    if report["backoff"] is None:
        state["failures"]=0;state["blockedUntilUtc"]=None
    if dirty:
        order=[result[cid] for cid in SPECS if cid in result]
        raw=bundle_grouped(order,observed())
        load_grouped(raw,observed())
        atomic_write(output,raw)
    # Even failures/backoff/pending markers must persist across scheduled
    # runners, without rewriting the validated fixture file on failure.
    save_state(state_path,state)
    # The canonical snapshot is already durably written. Failed optional
    # extraction cannot change it; stale details fail the consumer join.
    if details_updates:
        try:
            report["details"]=update_details(details_path,details_updates,observed())
        except Exception as error:
            report.setdefault("details_failed",[]).append(("sidecar",type(error).__name__))
    report["competitions"]=len(result)
    report["fixtures"]=sum(len(c["matches"]) for c in result.values())
    return report

if __name__=="__main__":
    ordinary=(os.environ.get("GITHUB_EVENT_NAME")=="schedule"
              and os.environ.get("GITHUB_REPOSITORY")=="Malakinho/mkinho-sports-data"
              and os.environ.get("GITHUB_REF")=="refs/heads/main")
    report=update(scheduled=ordinary)
    for key,value in report.items():print(f"{key}: {value}")
    # State must be committed even on a failed first fetch so backoff and
    # run-slot protection survive. The job should separately report absence
    # of a v3 data snapshot without touching the independent v1 output.
