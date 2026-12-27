"""One global optional table slot; BL1 compatibility and BL2/BL3 only.

The existing canonical fixture producers and their ordinary schedule are
unchanged. No network request occurs on import, manual dispatch, or tests.
"""
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
import hashlib
import json
import os
import re
import sys
import time
import urllib.request
import urllib.error

import standings as bl1
from cache_common import NoRedirect, wall_timeout
from cache_conditional import load_state as load_group_state, slot, retry_after
from normalize_multi import MAX_BUNDLE, LICENSE, SOURCE, strict_json, num, name, utc
from normalize_v3 import load_grouped, validate_grouped

LEAGUES = ("bl1", "bl2", "bl3")
SPECS = {"bl2": (18, 306, 34), "bl3": (20, 380, 38)}
MULTI_SCHEMA = "mkinho-sports-odbl/standings-multi-v1"
MULTI_FILE = "standings-multi-v1.json"
STATE_FILE = "standings-v2-poll-state.json"
LEGACY_STATE = "standings-v1-poll-state.json"
MAX_OUTPUT = 32 * 1024
STATE_LIMIT = 4096
MAX_RAW = 64 * 1024
ROW_FIELDS = {"teamId", *bl1.STATS}
COMP_FIELDS = {"league", "season", "fetchedAtUtc", "canonicalFetchedAtUtc", "scoreFactsSha256", "rows"}
STATE_SCHEMA = "mkinho-sports-standings-poll/v2"
ROOT_FIELDS = {"schema", "source", "sourceUrl", "license", "licenseUrl", "competitions"}
HEX = re.compile(r"[a-f0-9]{64}")


def score_facts(comp, now, fresh=True):
    """Derive validation facts, never publish locally inferred rank/stat rows."""
    league = comp["league"]
    if league not in SPECS:
        raise ValueError("unapproved table league")
    validate_grouped(comp, now)
    teams, expected, groups_expected = SPECS[league]
    checked = utc(comp["fetchedAtUtc"])
    season = num(comp["season"], 2000, 2100)
    if season != (now.year if now.month >= 7 else now.year - 1):
        raise ValueError("not current season")
    if not now - timedelta(hours=48 if fresh else 30 * 24) <= checked <= now:
        raise ValueError("canonical observation too old")
    groups = comp["groupVerification"]
    if len(groups) != groups_expected or {g["groupId"] for g in groups} != set(range(1, groups_expected + 1)):
        raise ValueError("incomplete group set")
    if any(g["needsRefresh"] or utc(g["verifiedAtUtc"]) > now or
           fresh and utc(g["verifiedAtUtc"]) < now - timedelta(hours=48) for g in groups):
        raise ValueError("pending or stale canonical groups")
    rows = comp["matches"]
    if len(rows) != expected or Counter(r["groupId"] for r in rows) != Counter({g: teams // 2 for g in range(1, groups_expected + 1)}):
        raise ValueError("incomplete fixture groups")
    names, ids, pairs, scored, totals = {}, set(), set(), [], {}
    for row in rows:
        a, b = [num(row[k], 1, 2**31 - 1) for k in ("team1Id", "team2Id")]
        mid = num(row["id"], 1, 2**31 - 1)
        kick = utc(row["kickoffUtc"])
        if a == b or (a, b) in pairs or mid in ids or kick.year not in (season, season + 1):
            raise ValueError("duplicate or invalid canonical identity")
        ids.add(mid)
        pairs.add((a, b))
        for team, label in ((a, row["team1"]), (b, row["team2"])):
            label = name(label)
            if team in names and names[team] != label:
                raise ValueError("conflicting team name")
            names[team] = label
            totals.setdefault(team, [0] * len(bl1.STATS))
        if row["status"] == "reported_finished":
            if kick > checked or not isinstance(row["finalScore"], list) or len(row["finalScore"]) != 2:
                raise ValueError("incomplete score facts")
            x, y = [num(v, 0, 99) for v in row["finalScore"]]
            scored.append([mid, a, b, x, y])
            for team, g, o in ((a, x, y), (b, y, x)):
                increments = (1, g > o, g == o, g < o, g, o, g - o, 3 * (g > o) + (g == o))
                totals[team] = [s + n for s, n in zip(totals[team], increments)]
        elif row["status"] != "scheduled" or kick <= (now if fresh else checked) or row["finalScore"] is not None:
            # Never initiate a request with an unresolved past/current match.
            raise ValueError("unknown or past-unscored match")
    if len(names) != teams or len(set(names.values())) != teams or not scored:
        raise ValueError("incomplete team set or no reported scores")
    if pairs != {(a, b) for a in names for b in names if a != b}:
        raise ValueError("incomplete ordered round robin")
    identity = [season, sorted(names), sorted(scored)]
    digest = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode("ascii")).hexdigest()
    return season, digest, names, totals


def stats_list(row, max_games):
    return [num(row[k], -99 * max_games if k == "goalDiff" else 0,
                max_games if k in bl1.STATS[:4] else max_games * 3 if k == "points" else 99 * max_games)
            for k in bl1.STATS]


def normalize(raw, comp, now):
    if not 0 < len(raw) <= MAX_RAW:
        raise ValueError("invalid upstream body length")
    league = comp["league"]
    season, digest, names, totals = score_facts(comp, now)
    data = strict_json(raw)
    if not isinstance(data, list) or len(data) != SPECS[league][0]:
        raise ValueError("incorrect table row count")
    rows = []
    seen = set()
    for source in data:
        if not isinstance(source, dict):
            raise ValueError("invalid table row")
        team = num(source["teamId"], 1, 2**31 - 1)
        if team not in names or team in seen or name(source["teamName"]) != names[team]:
            raise ValueError("table identity mismatch")
        seen.add(team)
        stats = stats_list(source, SPECS[league][2])
        if stats != totals[team] or rows and rows[-1]["points"] < stats[-1]:
            raise ValueError("source table inconsistent with score facts/order")
        # No duplicate names, URLs, logos, short names or external IDs. The
        # consumer resolves display name only from exact canonical teamId.
        rows.append(dict(teamId=team, **dict(zip(bl1.STATS, stats))))
    return dict(league=league, season=season, fetchedAtUtc=bl1.stamp(now),
                canonicalFetchedAtUtc=comp["fetchedAtUtc"], scoreFactsSha256=digest, rows=rows)


def validate_entry(entry, now):
    if not isinstance(entry, dict) or set(entry) != COMP_FIELDS or entry["league"] not in SPECS:
        raise ValueError("invalid table entry")
    team_count, _, max_games = SPECS[entry["league"]]
    season = num(entry["season"], 2000, 2100)
    fetched, canonical = utc(entry["fetchedAtUtc"]), utc(entry["canonicalFetchedAtUtc"])
    if not canonical <= fetched <= now or fetched - canonical > timedelta(hours=48):
        raise ValueError("invalid actual observation")
    if season != (fetched.year if fetched.month >= 7 else fetched.year - 1):
        raise ValueError("incorrect observed season")
    if not isinstance(entry["scoreFactsSha256"], str) or not HEX.fullmatch(entry["scoreFactsSha256"]):
        raise ValueError("invalid score digest")
    rows = entry["rows"]
    if not isinstance(rows, list) or len(rows) != team_count:
        raise ValueError("invalid table count")
    seen, previous, aggregate = set(), 1000, [0] * len(bl1.STATS)
    for row in rows:
        if not isinstance(row, dict) or set(row) != ROW_FIELDS:
            raise ValueError("invalid row fields")
        team = num(row["teamId"], 1, 2**31 - 1)
        if team in seen or row["points"] > previous:
            raise ValueError("duplicate team or unordered points")
        seen.add(team)
        stats = stats_list(row, max_games)
        m, w, d, l, g, o, gd, p = stats
        if m != w+d+l or gd != g-o or p != 3*w+d:
            raise ValueError("incoherent table statistics")
        aggregate = [a+b for a,b in zip(aggregate, stats)]
        previous = p
    if aggregate[0] % 2 or aggregate[1] != aggregate[3] or aggregate[2] % 2 or aggregate[4] != aggregate[5] or aggregate[6] != 0:
        raise ValueError("incoherent aggregate table")
    return entry


def bundle(entries, now):
    if not isinstance(entries, dict) or not 1 <= len(entries) <= 2 or not set(entries) <= set(SPECS):
        raise ValueError("invalid table scope")
    for league, entry in entries.items():
        if validate_entry(entry, now)["league"] != league:
            raise ValueError("invalid league identity")
    value = dict(schema=MULTI_SCHEMA, source="OpenLigaDB", sourceUrl=SOURCE,
                 license="ODbL-1.0", licenseUrl=LICENSE,
                 competitions=[entries[x] for x in SPECS if x in entries])
    if len(bl1.encode(value)) > MAX_OUTPUT:
        raise ValueError("oversized table bundle")
    return value


def read_multi(path, now):
    if not path.exists():
        return {}
    root = bl1.bounded_read(path, MAX_OUTPUT)
    if (not isinstance(root, dict) or set(root) != ROOT_FIELDS or root["schema"] != MULTI_SCHEMA or
        root["source"] != "OpenLigaDB" or root["sourceUrl"] != SOURCE or root["license"] != "ODbL-1.0" or root["licenseUrl"] != LICENSE):
        raise ValueError("unexpected multi-table source")
    rows = root["competitions"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 2:
        raise ValueError("invalid table scope")
    entries = {}
    for entry in rows:
        league = validate_entry(entry, now)["league"]
        if league in entries:
            raise ValueError("duplicate league")
        entries[league] = entry
    bundle(entries, now)
    return entries


def compatible(entry, comp, now, fresh=True):
    """For generation use fresh=True. Consumer last-known contract is
    explicitly independent: <=30 days, same complete score digest, no pending
    group; no assertion of fresh fixture groups or official live ranking."""
    if entry is None:
        return False
    try:
        validate_entry(entry, now)
        season, digest, names, totals = score_facts(comp, now, fresh=fresh)
        if entry["league"] != comp["league"] or entry["season"] != season or entry["scoreFactsSha256"] != digest:
            return False
        if utc(entry["canonicalFetchedAtUtc"]) > utc(comp["fetchedAtUtc"]):
            return False
        if set(r["teamId"] for r in entry["rows"]) != set(names):
            return False
        if any(stats_list(r, SPECS[entry["league"]][2]) != totals[r["teamId"]] for r in entry["rows"]):
            return False
        return True
    except Exception:
        return False


def presentation(entry, comp, now):
    """Not used to generate or restamp data; documents/testable consumer rule."""
    if entry is None:
        return None
    try:
        age = now-utc(entry["fetchedAtUtc"])
        if age <= timedelta(hours=48) and compatible(entry,comp,now,True):
            return "reported"
        if age <= timedelta(days=30) and compatible(entry,comp,now,False):
            return "last-known"
        return None
    except Exception:
        return None


def state_initial():
    return dict(schema=STATE_SCHEMA, lastSlot=None, attemptUtc=None, run=None, digest=None,
                retryNotBeforeUtc=None, failures=0, status="idle", league=None, nextLeague="bl1",
                ordinaryCompletedUtc=None, canonicalFetchedAtUtc=None)


def legacy_projection(state):
    result={k:state[k] for k in bl1.state_initial() if k != "schema"}
    result["schema"] = bl1.STATE_SCHEMA
    return result


def validate_state(state):
    if not isinstance(state,dict) or set(state) != set(state_initial()) or state["schema"] != STATE_SCHEMA:
        raise ValueError("invalid global table state")
    bl1.validate_state(legacy_projection(state))
    if state["status"] == "idle":
        if state != state_initial():
            raise ValueError("invalid idle state")
        return state
    if state["league"] not in LEAGUES or state["nextLeague"] not in LEAGUES:
        raise ValueError("invalid table rotation")
    # Migrated historic v1 states have null canonical/ordinary timestamps;
    # they enforce slot/backoff but cannot execute a new v2 claim.
    a,b=state["ordinaryCompletedUtc"],state["canonicalFetchedAtUtc"]
    if (a is None) != (b is None):
        raise ValueError("inconsistent observation binding")
    if a is not None and not utc(b) <= utc(a) <= utc(state["attemptUtc"]):
        raise ValueError("invalid claim timestamps")
    return state


def read_state(directory):
    legacy = bl1.read_state(directory / LEGACY_STATE)
    path = directory / STATE_FILE
    if path.exists():
        state = validate_state(bl1.bounded_read(path, STATE_LIMIT))
        if legacy_projection(state) != legacy:
            # Both guards are committed together before any request. A manual
            # rollback/corruption must not resurrect a second ordinary slot.
            raise ValueError("global and backward guard disagree")
        return state
    if legacy["status"] == "idle":
        return state_initial()
    migrated = state_initial()
    migrated.update({k:v for k,v in legacy.items() if k != "schema"})
    migrated.update(league="bl1",nextLeague="bl2")
    return validate_state(migrated)


def save_state(directory, state):
    validate_state(state)
    bl1.write(directory / STATE_FILE, state, STATE_LIMIT)
    # Mirror the shared claim into the original schema. Rollback to the old
    # workflow still sees this slot/backoff, regardless of selected league.
    bl1.write(directory / LEGACY_STATE, legacy_projection(state), STATE_LIMIT)


def load_canonical(directory, now):
    path=directory/"competitions-v3.json"
    if not path.exists():
        return {}
    with path.open("rb") as f:
        return load_grouped(f.read(MAX_BUNDLE+1),now)


def group_scope(directory, now, start, ordinary_completed):
    state = load_group_state(directory / "competitions-v3-poll-state.json")
    if (state["lastSlot"] != slot(now) or state["blockedUntilUtc"] is not None
            or not start <= utc(state["lastRunUtc"]) <= ordinary_completed <= now):
        raise ValueError("ordinary grouped refresh unavailable")
    return state


def candidate(directory, league, now, start, ordinary_completed, group_state, grouped=None, existing=None):
    if league == "bl1":
        base=bl1.bounded_read(directory/"bundesliga.json",MAX_RAW*2)
        season,digest,_,_=bl1.score_facts(base,now)
        checked=utc(base["fetchedAtUtc"])
        if checked < start or checked > ordinary_completed:
            raise ValueError("no current ordinary BL1 read")
        if any(r["status"]=="scheduled" and utc(r["kickoffUtc"])<=now for r in base["matches"]):
            raise ValueError("past-unscored BL1 match")
        due=not bl1.existing_matches(directory/"standings-v1.json",base,now,digest)
        return base, season,digest,checked,due,checked+timedelta(seconds=60)
    if grouped is None:
        grouped=load_canonical(directory,now)
    if existing is None:
        existing=read_multi(directory/MULTI_FILE,now)
    comp=grouped[league]
    season,digest,_,_=score_facts(comp,now)
    checked=utc(comp["fetchedAtUtc"])
    scope=group_state["leagues"].get(league)
    latest=max(utc(g["verifiedAtUtc"]) for g in comp["groupVerification"])
    if scope is None or scope["season"]!=season or scope["pending"] is not None or not start <= latest <= ordinary_completed:
        raise ValueError("no current successful ordinary league observation")
    due=not compatible(existing.get(league),comp,now,True)
    # Wait from end of the successful ordinary v3 step. Every same-league
    # request is completed before this timestamp, even if it was a marker.
    return comp,season,digest,checked,due,ordinary_completed+timedelta(seconds=60)


def prepare(directory, now, start, ordinary_completed, run):
    directory=Path(directory)
    if not start <= ordinary_completed <= now or now-start > timedelta(seconds=150):
        return "deferred-time"
    try:
        groups=group_scope(directory,now,start,ordinary_completed)
    except ValueError:
        return "deferred-v3"
    state=read_state(directory)
    if state["lastSlot"] is not None and state["lastSlot"] >= slot(now):
        return "deferred-slot"
    if state["retryNotBeforeUtc"] and utc(state["retryNotBeforeUtc"]) > now:
        return "deferred-backoff"
    # Optional grouped sidecar corruption cannot block independent BL1.
    try:
        grouped=load_canonical(directory,now)
        existing=read_multi(directory/MULTI_FILE,now)
    except Exception as error:
        print("multi_table_deferred:",type(error).__name__)
        grouped={};existing={}
    begin=LEAGUES.index(state["nextLeague"])
    for league in LEAGUES[begin:]+LEAGUES[:begin]:
        try:
            base,season,digest,checked,due,not_before=candidate(directory,league,now,start,ordinary_completed,groups,grouped,existing)
        except Exception as error:
            print("table_scope_deferred:",league,type(error).__name__)
            continue
        if not due or max(not_before,now)-start>timedelta(seconds=150):
            continue
        failures=min(state["failures"]+1,4)
        claim=dict(schema=STATE_SCHEMA,lastSlot=slot(now),attemptUtc=bl1.stamp(now),run=run,
                   digest=digest,retryNotBeforeUtc=bl1.stamp(now+timedelta(hours=12*2**(failures-1))),
                   failures=failures,status="claimed",league=league,nextLeague=LEAGUES[(LEAGUES.index(league)+1)%len(LEAGUES)],
                   canonicalFetchedAtUtc=bl1.stamp(checked),ordinaryCompletedUtc=bl1.stamp(ordinary_completed))
        save_state(directory,claim)
        return "claimed"
    return "no-due-eligible-table"


def request(league,season):
    if league not in LEAGUES:
        raise ValueError("unapproved table league")
    url=f"https://api.openligadb.de/getbltable/{league}/{num(season,2000,2100)}"
    req=urllib.request.Request(url,headers={"User-Agent":bl1.UA,"Accept":"application/json"})
    with wall_timeout(12):
        with urllib.request.build_opener(NoRedirect()).open(req,timeout=12) as reply:
            if reply.status!=200 or reply.geturl()!=url or reply.headers.get_content_type() not in ("application/json","text/json"):
                raise ValueError("unexpected table transport")
            length=reply.headers.get("Content-Length")
            if length is not None and (not length.isdecimal() or int(length)>MAX_RAW):
                raise ValueError("oversized declared body")
            raw=reply.read(MAX_RAW+1)
            if not 0<len(raw)<=MAX_RAW:
                raise ValueError("invalid body length")
            return raw


def execute(directory, clock, start, ordinary_completed, run, fetch=request, delay=time.sleep):
    directory=Path(directory)
    if not (directory/STATE_FILE).exists():
        return "unclaimed"
    state=read_state(directory);now=clock()
    if state["status"]!="claimed" or state["run"]!=run or state["lastSlot"]!=slot(now) or state["ordinaryCompletedUtc"]!=bl1.stamp(ordinary_completed):
        return "unclaimed"
    try:
        groups=group_scope(directory,now,start,ordinary_completed)
        league=state["league"]
        base,season,digest,checked,due,not_before=candidate(directory,league,now,start,ordinary_completed,groups)
        if not due or digest!=state["digest"] or bl1.stamp(checked)!=state["canonicalFetchedAtUtc"] or max(not_before,now)-start>timedelta(seconds=150):
            raise ValueError("claim no longer valid")
        state["status"]="failed";save_state(directory,state)
        wait=max(0,(not_before-now).total_seconds())
        if wait:delay(wait)
        actual=clock()
        if not_before>actual or actual-start>timedelta(seconds=150) or slot(actual)!=state["lastSlot"]:
            raise ValueError("request cadence not met")
        # Revalidate canonical facts at the actual request time, including a
        # game that was scheduled but kicked off during the bounded wait.
        base,season,digest,checked,due,_=candidate(directory,league,actual,start,ordinary_completed,groups)
        if not due or digest!=state["digest"] or bl1.stamp(checked)!=state["canonicalFetchedAtUtc"]:
            raise ValueError("claim changed before request")
        raw=fetch(league,season)
        observed=clock()
        if league=="bl1":
            if any(r["status"]=="scheduled" and utc(r["kickoffUtc"])<=observed for r in base["matches"]):
                raise ValueError("match started during table request")
            table=bl1.normalize(raw,base,observed)
            bl1.write(directory/"standings-v1.json",table,bl1.MAX_OUTPUT)
        else:
            table=normalize(raw,base,observed)
            entries=read_multi(directory/MULTI_FILE,observed)
            entries[league]=table
            bl1.write(directory/MULTI_FILE,bundle(entries,observed),MAX_OUTPUT)
        state.update(status="success",failures=0,retryNotBeforeUtc=None)
    except Exception as error:
        state["status"]="failed"
        if isinstance(error,urllib.error.HTTPError) and (error.code==429 or 500<=error.code<=599):
            state["retryNotBeforeUtc"]=bl1.stamp(max(utc(state["retryNotBeforeUtc"]),retry_after((error.headers or {}).get("Retry-After"),clock())))
        print("table_failed:",state["league"],type(error).__name__)
    save_state(directory,state)
    return state["status"]


def main():
    if os.environ.get("GITHUB_EVENT_NAME")!="schedule" or os.environ.get("GITHUB_REPOSITORY")!="Malakinho/mkinho-sports-data" or os.environ.get("GITHUB_REF")!="refs/heads/main":
        print("table_deferred: not ordinary main schedule")
        return
    clock=lambda:datetime.now(timezone.utc)
    start=datetime.fromtimestamp(int(os.environ["TABLE_JOB_START"]),timezone.utc)
    completed=datetime.fromtimestamp(int(os.environ["TABLE_ORDINARY_COMPLETED"]),timezone.utc)
    run=os.environ["GITHUB_RUN_ID"]+":"+os.environ["GITHUB_RUN_ATTEMPT"]
    if sys.argv[1:]==["prepare"]:
        result=prepare(bl1.DATA,clock(),start,completed,run)
        print("table:",result)
        with open(os.environ["GITHUB_OUTPUT"],"a") as out:
            out.write("claimed="+("true" if result=="claimed" else "false")+"\n")
    elif sys.argv[1:]==["execute"]:
        print("table:",execute(bl1.DATA,clock,start,completed,run))
    else:
        sys.exit("invalid operation")


if __name__=="__main__":
    main()
