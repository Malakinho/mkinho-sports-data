"""Validated v2 data-only OpenLigaDB normalizer. No network or app code."""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import re
import unicodedata

MAX_RAW=2*1024*1024
MAX_BUNDLE=512*1024
MAX_MATCHES=3000
SOURCE="https://openligadb.de/"
LICENSE="https://opendatacommons.org/licenses/odbl/1-0/"

@dataclass(frozen=True)
class Competition:
    shortcut:str
    name:str
    sport:str
    teams:int
    base_count:int
    max_count:int
    full_round_robin_multiplicity:int=0
    phase_days:int=0
    matches_per_day:int=0
    season_offset:int=0 # world darts championship uses concluding year
    expected_groups:tuple=()

# Explicit independent source identities. Knockout additions require actual
# participants/valid time; no TBD names or guessed rounds. Core phase
# completeness is checked instead of treating a source listing as proof.
SPECS={
    "bl2":Competition("bl2","2. Bundesliga","FOOTBALL",18,306,306,1),
    "bl3":Competition("bl3","3. Liga","FOOTBALL",20,380,380,1),
    "ucl":Competition("ucl","Champions League","FOOTBALL",36,144,189,0,8,18),
    "del":Competition("del","DEL","ICE_HOCKEY",14,364,420,2),
    "CHL":Competition("CHL","Champions Hockey League","ICE_HOCKEY",24,72,110,0,6,12),
    "pl":Competition("pl","Premier League","FOOTBALL",20,380,380,1),
    "dfb":Competition("dfb","DFB-Pokal","FOOTBALL",64,60,63,expected_groups=(32,16,8,4)),
    "uel2026":Competition("uel2026","Europa League","FOOTBALL",36,144,189,0,8,18),
    "uecl2026":Competition("uecl2026","Conference League","FOOTBALL",36,108,153,0,6,18),
    "PDCDWM":Competition("PDCDWM","PDC Darts WM","OTHER",128,96,127,season_offset=1,expected_groups=(64,32)),

}

def utc(s):
    if not isinstance(s,str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z",s):raise ValueError("invalid UTC")
    return datetime.strptime(s,"%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)

def num(x,lo,hi):
    if type(x)!=int or not lo<=x<=hi:raise ValueError("invalid number")
    return x

def name(x):
    if not isinstance(x,str) or not 1<=len(x.strip())<=100 or any(ord(c)<32 or ord(c)==127 for c in x):
        raise ValueError("invalid display label")
    n=x.strip()
    if n.casefold() in {"tbd","unknown","team 1","team 2","?","n. n.","nn","n.n."}:raise ValueError("unresolved participant")
    return n

def strict_json(raw):
    def object_pairs(pairs):
        result={}
        for key,value in pairs:
            if key in result:raise ValueError("duplicate JSON object member")
            result[key]=value
        return result
    def invalid_constant(value):raise ValueError("nonfinite JSON value")
    return json.loads(raw.decode("utf-8",errors="strict"),object_pairs_hook=object_pairs,parse_constant=invalid_constant)


def name_key(label):
    return " ".join("".join(c for c in unicodedata.normalize("NFD",label.lower())
                           if not unicodedata.category(c).startswith("M")).split())


def normalize(raw, spec, season, checked_at):
    if len(raw)>MAX_RAW:raise ValueError("oversized source")
    checked=utc(checked_at)
    data=strict_json(raw)
    if not isinstance(data,list) or not spec.base_count<=len(data)<=spec.max_count:
        raise ValueError("incomplete or oversized competition")
    rows={}; teams={}; name_ids={}; dated_pairs=set(); pair_counts=Counter(); group_counts=Counter()
    for m in data:
        if not isinstance(m,dict) or m["leagueShortcut"]!=spec.shortcut or str(m["leagueSeason"])!=str(season):raise ValueError("unexpected source identity")
        mid=num(m["matchID"],1,2**31-1); kickoff=utc(m["matchDateTimeUTC"])
        if kickoff.year not in (season-spec.season_offset,season+1-spec.season_offset):raise ValueError("incorrect season")
        group=num(m["group"]["groupOrderID"],1,500)
        team1,team2=m["team1"],m["team2"]
        a,b=num(team1["teamId"],1,2**31-1),num(team2["teamId"],1,2**31-1)
        home,away=name(team1["teamName"]),name(team2["teamName"])
        if mid in rows or a==b or (a,b,kickoff) in dated_pairs:raise ValueError("duplicate or self fixture")
        dated_pairs.add((a,b,kickoff))
        for id_,n in [(a,home),(b,away)]:
            if id_ in teams and teams[id_]!=n:raise ValueError("inconsistent name per participant")
            key=name_key(n)
            if key in name_ids and name_ids[key]!=id_:raise ValueError("conflicting participant IDs")
            teams[id_]=n;name_ids[key]=id_
        group_counts[group]+=1;pair_counts[a,b]+=1
        done=m["matchIsFinished"]
        if type(done)!=bool:raise ValueError("invalid finish state")
        results=m["matchResults"]
        if not isinstance(results,list):raise ValueError("invalid results")
        scores=[[num(r["pointsTeam1"],0,99),num(r["pointsTeam2"],0,99)] for r in results if isinstance(r,dict) and r.get("resultTypeID")==2]
        status="reported_finished" if done and kickoff<=checked else "scheduled" if kickoff>checked and not done else "unknown"
        score=scores[0] if status=="reported_finished" and scores and all(v==scores[0] for v in scores) else None
        rows[mid]={"id":mid,"kickoffUtc":m["matchDateTimeUTC"],"team1Id":a,"team2Id":b,
                   "team1":home,"team2":away,"status":status,"finalScore":score}
    if len(teams)!=spec.teams:raise ValueError("wrong participant count")
    if spec.phase_days and any(group_counts[g]!=spec.matches_per_day for g in range(1,spec.phase_days+1)):
        raise ValueError("incomplete known league phase")
    if spec.expected_groups and any(group_counts[i]!=n for i,n in enumerate(spec.expected_groups,1)):
        raise ValueError("incomplete verified knockout rounds")
    if spec.full_round_robin_multiplicity:
        # Restrict the verified regular-season structure; extra playoffs must be
        # handled explicitly as a separate phase rather than accepting duplicates.
        if len(rows)!=spec.base_count or len(pair_counts)!=spec.teams*(spec.teams-1) or any(v!=spec.full_round_robin_multiplicity for v in pair_counts.values()):
            raise ValueError("invalid regular-season pair counts")
    # Refuse feed that is no longer meaningfully maintained when an actual
    # competition is expected to be in progress. Do not equate 'not finished'
    # with live. Validate freshness of past *coverage*, not estimated scores.
    past=[r for r in rows.values() if utc(r["kickoffUtc"])<checked-timedelta(hours=36)]
    if past and sum(r["status"]=="reported_finished" and r["finalScore"] is not None for r in past)/len(past)<.95:
        raise ValueError("past results incomplete")
    return {"league":spec.shortcut,"label":spec.name,"sport":spec.sport,"season":season,
            "fetchedAtUtc":checked_at,"matches":sorted(rows.values(),key=lambda x:(x["kickoffUtc"],x["id"]))}

def bundle(competitions):
    rows=sum(len(c["matches"]) for c in competitions)
    if len({c["league"] for c in competitions})!=len(competitions) or rows>MAX_MATCHES:
        raise ValueError("duplicate competition or aggregate exceeds bound")
    payload={"schema":"mkinho-sports-odbl/multi-v2","source":"OpenLigaDB","sourceUrl":SOURCE,
             "license":"ODbL-1.0","licenseUrl":LICENSE,"competitions":competitions}
    raw=(json.dumps(payload,separators=(",",":"),ensure_ascii=False)+"\n").encode()
    if len(raw)>MAX_BUNDLE:raise ValueError("bundle too large")
    return raw

ROOT_FIELDS={"schema","source","sourceUrl","license","licenseUrl","competitions"}
COMP_FIELDS={"league","label","sport","season","fetchedAtUtc","matches"}
ROW_FIELDS={"id","kickoffUtc","team1Id","team2Id","team1","team2","status","finalScore"}

def validate_cached(comp, now):
    """Validate prior canonical v2 data without restamping it or rejecting age.
    Stale-but-valid last good data is retained; consumers must check freshness.
    Invalid prior data fails the update rather than being silently overwritten."""
    if not isinstance(comp,dict) or set(comp)!=COMP_FIELDS:raise ValueError("invalid stored competition")
    spec=SPECS.get(comp["league"])
    if spec is None or comp["label"]!=spec.name or comp["sport"]!=spec.sport:raise ValueError("bad stored identity")
    season=num(comp["season"],2000,2100)
    checked=utc(comp["fetchedAtUtc"])
    if checked>now+timedelta(minutes=10) or season-spec.season_offset not in (checked.year-1,checked.year):
        raise ValueError("invalid stored season/timestamp")
    if spec.shortcut in ("uel2026","uecl2026") and season!=2026:raise ValueError("unapproved season ID")
    matches=comp["matches"]
    if not isinstance(matches,list) or not spec.base_count<=len(matches)<=spec.max_count:
        raise ValueError("invalid stored fixture count")
    ids=set();names={};name_ids={};dated=set();pairs=Counter();past=good=0
    for row in matches:
        if not isinstance(row,dict) or set(row)!=ROW_FIELDS:raise ValueError("invalid stored fixture")
        mid=num(row["id"],1,2**31-1);a=num(row["team1Id"],1,2**31-1);b=num(row["team2Id"],1,2**31-1)
        kick=utc(row["kickoffUtc"])
        if kick.year not in (season-spec.season_offset,season+1-spec.season_offset):
            raise ValueError("invalid stored kickoff year")
        if mid in ids or a==b or (a,b,kick) in dated:raise ValueError("duplicate or self fixture")
        ids.add(mid);dated.add((a,b,kick));pairs[a,b]+=1
        for team,label in ((a,row["team1"]),(b,row["team2"])):
            if name(label)!=label:raise ValueError("noncanonical stored participant")
            key=name_key(label)
            if (team in names and names[team]!=label) or (key in name_ids and name_ids[key]!=team):
                raise ValueError("conflicting stored participant")
            names[team]=label;name_ids[key]=team
        status=row["status"];score=row["finalScore"]
        if status not in ("scheduled","reported_finished","unknown"):raise ValueError("invalid stored status")
        if (status=="reported_finished" and kick>checked) or (status=="scheduled" and kick<=checked):
            raise ValueError("invalid stored status time")
        if score is not None:
            if status!="reported_finished" or not isinstance(score,list) or len(score)!=2:raise ValueError("invalid stored score")
            for n in score:num(n,0,99)
        if kick<checked-timedelta(hours=36):
            past+=1
            if status=="reported_finished" and score is not None:good+=1
    if len(names)!=spec.teams:raise ValueError("invalid stored participant count")
    if spec.full_round_robin_multiplicity and (len(matches)!=spec.base_count or
            len(pairs)!=spec.teams*(spec.teams-1) or any(v!=spec.full_round_robin_multiplicity for v in pairs.values())):
        raise ValueError("invalid stored round robin")
    if past and good*100<past*95:raise ValueError("incomplete stored results")
    if matches!=sorted(matches,key=lambda r:(r["kickoffUtc"],r["id"])):raise ValueError("noncanonical stored order")
    return comp

def read_previous(raw,now):
    if len(raw)>MAX_BUNDLE:raise ValueError("oversized prior bundle")
    root=strict_json(raw)
    if not isinstance(root,dict) or set(root)!=ROOT_FIELDS or root["schema"]!="mkinho-sports-odbl/multi-v2" or root["source"]!="OpenLigaDB" or root["sourceUrl"]!=SOURCE or root["license"]!="ODbL-1.0" or root["licenseUrl"]!=LICENSE:
        raise ValueError("invalid prior bundle attribution/schema")
    rows=root["competitions"]
    if not isinstance(rows,list) or not 1<=len(rows)<=len(SPECS):raise ValueError("invalid prior competitions")
    previous={}
    for comp in rows:
        valid=validate_cached(comp,now)
        cid=valid["league"]
        if cid in previous:raise ValueError("duplicate prior competition")
        previous[cid]=valid
    if sum(len(comp["matches"]) for comp in previous.values())>MAX_MATCHES:
        raise ValueError("invalid prior collection size")
    return previous
