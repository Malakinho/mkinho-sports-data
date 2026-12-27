"""Optional ODbL match details derived only from already-validated full reads.

The independent sidecar cannot alter scores, schedule, match status or IPTV
routing. No networking, logos, URLs, comments, standings or guessed live state.
See README for the required consumer join and freshness checks.
"""
from datetime import timedelta
from pathlib import Path
import copy
import json
import unicodedata

from normalize_multi import SPECS, SOURCE, LICENSE, MAX_RAW, strict_json, utc, num
from cache_common import atomic_write

SCHEMA = "mkinho-sports-odbl/match-details-v1"
FILENAME = "match-details-v1.json"
MAX_BYTES = 512 * 1024
MAX_PER_LEAGUE = 96
MAX_GOALS = 24
LEAGUES = {"bl1", *SPECS}
FOOTBALL = {"bl1", *(k for k,v in SPECS.items() if v.sport == "FOOTBALL")}
PAST = timedelta(days=14)
FUTURE = timedelta(days=30)
ROOT = dict(schema=SCHEMA, source="OpenLigaDB", sourceUrl=SOURCE,
            license="ODbL-1.0", licenseUrl=LICENSE)
COMP_FIELDS = {"league","season","fetchedAtUtc","matches"}
IDENTITY_FIELDS = {"id","kickoffUtc","team1Id","team2Id"}
ROW_FIELDS = IDENTITY_FIELDS | {"venue","reportedFinalScore","halfTimeScore","goals"}
GOAL_FIELDS = {"goalId","minute","scorer","scoringTeamId","score","penalty","ownGoal","overtime"}
PLACEHOLDERS = {"-","?","unknown","tbd","n/a","unbekannt","n.n.","nn","null","none"}


def clean_text(value):
    """Plain bounded factual display labels only; never links or rich text."""
    if not isinstance(value, str):return None
    s=value.strip()
    if (not 1<=len(s)<=100 or s.casefold() in PLACEHOLDERS
        or any(unicodedata.category(c).startswith("C") for c in s)
        or any(c in s for c in "<>") or any(token in s.casefold()
            for token in ("http:", "https:", "www.", "javascript:", "data:", "ftp:", "://"))):
        return None
    return s


def score(value):
    if not isinstance(value,list) or len(value)!=2:raise ValueError("invalid score")
    return [num(v,0,99) for v in value]


# The legacy numeric convention is allowed only for the already audited
# regular round-robin football competitions, never knockout/multi-phase cups.
LEGACY_HALF_TIME={"bl1","bl2","bl3","pl"}


def read_half_time(raw,league):
    """Prefer the provider's exact semantic kind over legacy numeric IDs.

    OpenLigaDB's August 2026 announcement explicitly allows numeric IDs and
    resultTypeKind to differ. A partly kind-annotated response must not mix in
    numeric guesses; legacy ID 1 applies only if the entire list has no kind
    field and the competition is on the narrow vetted football allowlist.
    """
    if league not in FOOTBALL or not isinstance(raw,list) or any(not isinstance(r,dict) for r in raw):
        return None
    typed=any("resultTypeKind" in r for r in raw)
    if not typed and league not in LEGACY_HALF_TIME:return None
    candidates=[]
    try:
        for r in raw:
            selected=(r.get("resultTypeKind")=="HalfTime") if typed else (
                type(r.get("resultTypeID")) is int and r["resultTypeID"]==1)
            if selected:candidates.append(score([r.get("pointsTeam1"),r.get("pointsTeam2")]))
    except (ValueError,TypeError):
        return None
    return candidates[0] if candidates and all(x==candidates[0] for x in candidates) else None


def verified_goal_chain(goals, row, final):
    """Only complete, consistent football sequences ending at canonical score."""
    if not isinstance(goals,list) or not 1<=len(goals)<=MAX_GOALS:
        raise ValueError("goals absent or oversized")
    goal_ids=set(); prior=[0,0]; previous_minute=0
    for g in goals:
        if not isinstance(g,dict) or set(g)!=GOAL_FIELDS:raise ValueError("invalid goal")
        gid=num(g["goalId"],1,2**31-1);minute=num(g["minute"],1,160)
        s=score(g["score"])
        if gid in goal_ids or minute<previous_minute or clean_text(g["scorer"])!=g["scorer"]:
            raise ValueError("duplicate or inconsistent goal")
        if not isinstance(g["scorer"],str):raise ValueError("missing scorer")
        diff=[s[i]-prior[i] for i in (0,1)]
        credited=row["team1Id"] if diff==[1,0] else row["team2Id"] if diff==[0,1] else None
        if credited is None or type(g["scoringTeamId"]) is not int or g["scoringTeamId"]!=credited:
            raise ValueError("inconsistent cumulative score or team")
        for key in ("penalty","ownGoal","overtime"):
            if g[key] is not None and type(g[key]) is not bool:raise ValueError("invalid goal flag")
        goal_ids.add(gid);prior=s;previous_minute=minute
    if prior!=final:raise ValueError("incomplete goal chain")
    return goals


def read_goals(raw,row,final):
    if not isinstance(raw,list) or not 1<=len(raw)<=MAX_GOALS:return None
    try:
        goals=[]
        for g in raw:
            if not isinstance(g,dict):raise ValueError("invalid goal")
            scorer=clean_text(g.get("goalGetterName"))
            if not scorer:raise ValueError("missing scorer")
            goal=dict(goalId=num(g.get("goalID"),1,2**31-1),
                      minute=num(g.get("matchMinute"),1,160),scorer=scorer,
                      score=score([g.get("scoreTeam1"),g.get("scoreTeam2")]),
                      scoringTeamId=g.get("scoringTeamId"),
                      penalty=g.get("isPenalty"),ownGoal=g.get("isOwnGoal"),
                      overtime=g.get("isOvertime"))
            goals.append(goal)
        # Input order isn't promised. Cumulative total uniquely orders goals.
        goals.sort(key=lambda g:sum(g["score"]))
        prior=[0,0]
        for g in goals:
            diff=[g["score"][i]-prior[i] for i in (0,1)]
            earned=row["team1Id"] if diff==[1,0] else row["team2Id"] if diff==[0,1] else None
            if earned is None:raise ValueError("non-monotonic score")
            if g["scoringTeamId"] is not None and (
                type(g["scoringTeamId"]) is not int or g["scoringTeamId"]!=earned):
                raise ValueError("wrong credited team")
            g["scoringTeamId"]=earned
            prior=g["score"]
        return verified_goal_chain(goals,row,final)
    except (ValueError,TypeError,KeyError):
        return None


def normalize_details(raw, canonical):
    """The caller must validate the exact complete fixture payload first."""
    if len(raw)>MAX_RAW:raise ValueError("source exceeds bound")
    checked=utc(canonical["fetchedAtUtc"])
    league=canonical["league"];season=canonical["season"]
    if league not in LEAGUES:raise ValueError("unapproved competition")
    payload=strict_json(raw)
    if not isinstance(payload,list) or len(payload)!=len(canonical["matches"]):
        raise ValueError("source and canonical count differ")
    originals={}
    for m in payload:
        key=num(m["matchID"],1,2**31-1)
        if key in originals:raise ValueError("duplicate source identity")
        originals[key]=m
    out=[]
    for base in canonical["matches"]:
        m=originals[base["id"]]
        identity=dict(id=m["matchID"],kickoffUtc=m["matchDateTimeUTC"],
                      team1Id=m["team1"]["teamId"],team2Id=m["team2"]["teamId"])
        if (identity!={key:base[key] for key in IDENTITY_FIELDS}
            or m["leagueShortcut"]!=league or str(m["leagueSeason"])!=str(season)):
            raise ValueError("details detached from canonical fixture")
        kick=utc(base["kickoffUtc"])
        if not checked-PAST<=kick<=checked+FUTURE:continue
        row=dict(identity)
        loc=m.get("location")
        if isinstance(loc,dict):
            venue={k:v for k,v in (("stadium",clean_text(loc.get("locationStadium"))),
                                    ("city",clean_text(loc.get("locationCity")))) if v}
            if venue:row["venue"]=venue
        # The result types and cumulative goals have defined meanings for
        # football; don't infer hockey/darts half-time or scorers. Do not expose
        # any score-like detail from a scheduled/unfinished game.
        if league in FOOTBALL and base.get("status")=="reported_finished" and base.get("finalScore") is not None:
            final=score(base["finalScore"])
            ht=read_half_time(m.get("matchResults",[]),league)
            if ht is not None and all(ht[i]<=final[i] for i in (0,1)):
                row["halfTimeScore"]=ht
            goals=read_goals(m.get("goals"),row,final)
            if goals is not None:row["goals"]=goals
            if "goals" in row or "halfTimeScore" in row:row["reportedFinalScore"]=final
        if set(row)!=IDENTITY_FIELDS:out.append(row)
    # Nearer fixtures have priority if the date window is unusually crowded.
    out.sort(key=lambda r:(abs((utc(r["kickoffUtc"])-checked).total_seconds()),r["id"]))
    out=sorted(out[:MAX_PER_LEAGUE],key=lambda r:(r["kickoffUtc"],r["id"]))
    return validate_comp(dict(league=league,season=season,fetchedAtUtc=canonical["fetchedAtUtc"],matches=out),checked)


def validate_comp(comp,now):
    if (not isinstance(comp,dict) or set(comp)!=COMP_FIELDS
        or comp["league"] not in LEAGUES):raise ValueError("invalid competition")
    season=num(comp["season"],2000,2100)
    checked=utc(comp["fetchedAtUtc"])
    if checked>now+timedelta(minutes=10):raise ValueError("future observation")
    offset=SPECS[comp["league"]].season_offset if comp["league"] in SPECS else 0
    if season-offset not in (checked.year-1,checked.year):raise ValueError("invalid season")
    matches=comp["matches"]
    if not isinstance(matches,list) or len(matches)>MAX_PER_LEAGUE:raise ValueError("invalid details count")
    ids=set()
    for r in matches:
        if not isinstance(r,dict) or not IDENTITY_FIELDS<set(r)<=ROW_FIELDS:
            raise ValueError("invalid match details")
        mid=num(r["id"],1,2**31-1);a=num(r["team1Id"],1,2**31-1);b=num(r["team2Id"],1,2**31-1)
        if mid in ids or a==b:raise ValueError("duplicate or self fixture")
        ids.add(mid)
        kick=utc(r["kickoffUtc"])
        if kick.year not in (season-offset,season+1-offset) or not checked-PAST<=kick<=checked+FUTURE:
            raise ValueError("out-of-window details")
        if "venue" in r:
            v=r["venue"]
            if not isinstance(v,dict) or not set(v) or not set(v)<={"stadium","city"} or any(
                not isinstance(s,str) or clean_text(s)!=s for s in v.values()):
                raise ValueError("invalid venue")
        scoring=("halfTimeScore" in r or "goals" in r)
        if scoring!=("reportedFinalScore" in r):raise ValueError("missing canonical score join")
        if scoring:
            if comp["league"] not in FOOTBALL or kick>checked:raise ValueError("invalid sport/time for score")
            final=score(r["reportedFinalScore"])
            if "halfTimeScore" in r and any(x>y for x,y in zip(score(r["halfTimeScore"]),final)):
                raise ValueError("invalid half-time score")
            if "goals" in r:verified_goal_chain(r["goals"],r,final)
    if matches!=sorted(matches,key=lambda r:(r["kickoffUtc"],r["id"])):
        raise ValueError("noncanonical detail ordering")
    return comp


def load_details(path,now):
    if not path.exists():return {}
    with path.open("rb") as f:raw=f.read(MAX_BYTES+1)
    if len(raw)>MAX_BYTES:raise ValueError("oversized details")
    data=strict_json(raw)
    if not isinstance(data,dict) or set(data)!=set(ROOT)|{"competitions"} or any(data[k]!=v for k,v in ROOT.items()):
        raise ValueError("incorrect sidecar attribution/schema")
    comps=data["competitions"]
    if not isinstance(comps,list) or len(comps)>len(LEAGUES):raise ValueError("invalid details competitions")
    result={}
    for comp in comps:
        validate_comp(comp,now)
        cid=comp["league"]
        if cid in result:raise ValueError("duplicate detail competition")
        result[cid]=comp
    return result


def serialize(comps,now):
    """Bounded independently of the v1/v3 snapshot limits."""
    comps=copy.deepcopy(comps)
    for comp in comps.values():validate_comp(comp,now)
    def encode():
        root=dict(ROOT,competitions=[comps[c] for c in sorted(comps)])
        return (json.dumps(root,separators=(",",":"),ensure_ascii=False)+"\n").encode()
    raw=encode()
    if len(raw)<=MAX_BYTES:return raw
    # Compute conservative byte savings once per removed row; don't repeatedly
    # encode a worst-case multi-megabyte bundle while trimming each row.
    candidates=sorted((abs((utc(r["kickoffUtc"])-now).total_seconds()),cid,r["id"],r)
                        for cid,c in comps.items() for r in c["matches"])
    size=len(raw)
    while size>MAX_BYTES and candidates:
        _,cid,_,row=candidates.pop()
        size-=len(json.dumps(row,separators=(",",":"),ensure_ascii=False).encode())
        comps[cid]["matches"].remove(row)
    raw=encode()
    if len(raw)>MAX_BYTES:raise ValueError("sidecar metadata exceeds bound")
    return raw


def update_details(path,updates,now):
    """Merge full-read observations; on error leave previous bytes unchanged."""
    path=Path(path)
    existing=load_details(path,now)
    merged={cid:c for cid,c in existing.items()
            if now-utc(c["fetchedAtUtc"])<=FUTURE}
    for comp in updates:
        validate_comp(comp,now)
        old=merged.get(comp["league"])
        if old is not None and utc(old["fetchedAtUtc"])>utc(comp["fetchedAtUtc"]):
            raise ValueError("details observation rollback")
        merged[comp["league"]]=comp
    raw=serialize(merged,now)
    atomic_write(path,raw)
    return {cid:dict(fixtures=len(c["matches"]),venue=sum("venue" in r for r in c["matches"]),
                     halfTime=sum("halfTimeScore" in r for r in c["matches"]),
                     scorerChain=sum("goals" in r for r in c["matches"]))
            for cid,c in merged.items()}
