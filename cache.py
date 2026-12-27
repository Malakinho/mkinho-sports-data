"""Generate a bounded, public OpenLigaDB Bundesliga data snapshot.
No user data, stream information, logos or secrets are read or written.
"""
import json
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import os

from match_details import FILENAME,normalize_details,update_details

MAX_BYTES = 2 * 1024 * 1024
EXPECTED = 306
LEAGUE = "bl1"
SOURCE = "https://www.openligadb.de/"
LICENSE_URL = "https://opendatacommons.org/licenses/odbl/1-0/"
OUTPUT = Path(__file__).parent / "data" / "bundesliga.json"


def utc(s):
    if not isinstance(s, str) or len(s) != 20 or not s.endswith("Z"):
        raise ValueError("invalid UTC timestamp")
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def number(x, low, high):
    if type(x) is not int or not low <= x <= high:
        raise ValueError("invalid number")
    return x


def name(x):
    if not isinstance(x, str) or not 1 <= len(x.strip()) <= 100 or any(ord(c) < 32 or ord(c) == 127 for c in x):
        raise ValueError("invalid name")
    return x.strip()


def normalize(raw, season, checked_at):
    if not 2000 <= season <= 2100 or len(raw) > MAX_BYTES:
        raise ValueError("invalid input bounds")
    checked = utc(checked_at)
    payload = json.loads(raw)
    if not isinstance(payload, list) or len(payload) != EXPECTED:
        raise ValueError("incomplete Bundesliga schedule; previous cache retained")
    rows, teams = {}, {}
    for match in payload:
        if not isinstance(match, dict) or match.get("leagueShortcut") != LEAGUE or str(match.get("leagueSeason")) != str(season):
            raise ValueError("unexpected league/season")
        mid = number(match.get("matchID"), 1, 2**31-1)
        kick = utc(match.get("matchDateTimeUTC"))
        if kick.year not in (season, season+1):
            raise ValueError("unexpected kickoff year")
        done = match.get("matchIsFinished")
        if type(done) is not bool:
            raise ValueError("invalid result status")
        t = [match["team1"], match["team2"]]
        ids = [number(x["teamId"], 1, 2**31-1) for x in t]
        names = [name(x["teamName"]) for x in t]
        if ids[0] == ids[1] or mid in rows:
            raise ValueError("duplicate or self fixture")
        for i, n in zip(ids,names):
            if i in teams and teams[i] != n:
                raise ValueError("conflicting team names")
            teams[i]=n
        scores=[]
        results=match.get("matchResults")
        if not isinstance(results,list):
            raise ValueError("unexpected results")
        for item in results:
            if isinstance(item,dict) and item.get("resultTypeID") == 2:
                scores.append([number(item.get("pointsTeam1"),0,99),number(item.get("pointsTeam2"),0,99)])
        status="reported_finished" if done and kick <= checked else ("scheduled" if kick > checked and not done else "unknown")
        score=scores[0] if status=="reported_finished" and scores and all(x==scores[0] for x in scores) else None
        rows[mid]=dict(id=mid,kickoffUtc=match["matchDateTimeUTC"],team1Id=ids[0],team2Id=ids[1],
                       team1=names[0],team2=names[1],status=status,finalScore=score)
    if len(teams) != 18:
        raise ValueError("incomplete or unexpected team set")
    # Require the full ordered round robin, not merely a plausible count.
    pairs={(r["team1Id"],r["team2Id"]) for r in rows.values()}
    if len(pairs) != EXPECTED:
        raise ValueError("duplicate team pairing")
    return dict(schema="mkinho-sports-odbl/v1",source="OpenLigaDB",sourceUrl=SOURCE,
                license="ODbL-1.0",licenseUrl=LICENSE_URL,league=LEAGUE,season=season,
                fetchedAtUtc=checked_at,matches=sorted(rows.values(),key=lambda m:(m["kickoffUtc"],m["id"])))


def update(output=OUTPUT,details_path=None,fetch=None,now=None):
    now=now or datetime.now(timezone.utc)
    output=Path(output)
    details_path=Path(details_path) if details_path is not None else output.parent/FILENAME
    season=now.year if now.month >= 7 else now.year-1
    url=f"https://api.openligadb.de/getmatchdata/{LEAGUE}/{season}"
    request=urllib.request.Request(url,headers={"User-Agent":"MKinho-Sports-Data (https://github.com/Malakinho/mkinho-sports-data)","Accept":"application/json"})
    if fetch is None:
        with urllib.request.urlopen(request,timeout=30) as reply:
            if reply.geturl()!=url:
                raise ValueError("unexpected redirect")
            raw=reply.read(MAX_BYTES+1)
    else:
        raw=fetch(LEAGUE,season)
    result=normalize(raw,season,now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    output.parent.mkdir(parents=True,exist_ok=True)
    # Only replace after complete validation; failed jobs never erase last good data.
    fd,tmp=tempfile.mkstemp(dir=output.parent,prefix=".snapshot-",suffix=".tmp")
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as file:
            json.dump(result,file,ensure_ascii=False,separators=(",",":"))
            file.write("\n")
        os.replace(tmp,output)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)
    # Optional detail data is independent from successful fixture publication.
    try:
        comp=normalize_details(raw,result)
        print("details:",update_details(details_path,[comp],now))
    except Exception as error:
        print("details_failed:",type(error).__name__)


if __name__=="__main__":
    update()
