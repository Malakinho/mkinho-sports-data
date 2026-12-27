"""Optional ODbL BL1 table. Source order only, not official standings.

No automatic requests except a preclaimed ordinary GitHub scheduled slot.
Core fixtures are published first. Persist claim before making the request.
"""
import hashlib
import json
import os
import re
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cache_common import NoRedirect, wall_timeout, atomic_write
from normalize_multi import strict_json, num, utc, name, LICENSE
from cache_conditional import slot, retry_after, load_state as load_group_state

DATA = Path(__file__).parent / "data"
URL_BASE = "https://api.openligadb.de/getbltable/bl1/"
UA = "MKinho-Sports-Data (+https://github.com/Malakinho/mkinho-sports-data/issues)"
MAX_RAW = 64 * 1024
MAX_OUTPUT = 16 * 1024
STATE_SCHEMA = "mkinho-sports-standings-poll/v1"
SCHEMA = "mkinho-sports-odbl/standings-v1"
STATS = ("matches", "won", "draw", "lost", "goals", "opponentGoals", "goalDiff", "points")


def stamp(now):
    return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def bounded_read(path, limit):
    with path.open("rb") as f:
        raw = f.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("oversized local input")
    return strict_json(raw)


def encode(value):
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n").encode()


def write(path, value, limit):
    raw = encode(value)
    if len(raw) > limit:
        raise ValueError("oversized output")
    atomic_write(path, raw)


def score_facts(base, now):
    if (base["schema"] != "mkinho-sports-odbl/v1" or base["league"] != "bl1"
            or base["source"] != "OpenLigaDB" or base["sourceUrl"] != "https://www.openligadb.de/"
            or base["license"] != "ODbL-1.0" or base["licenseUrl"] != LICENSE):
        raise ValueError("unexpected canonical identity")
    season = num(base["season"], 2000, 2100)
    if season != (now.year if now.month >= 7 else now.year - 1):
        raise ValueError("not current season")
    checked = utc(base["fetchedAtUtc"])
    if not now - timedelta(hours=48) <= checked <= now:
        raise ValueError("not current canonical observation")
    rows = base["matches"]
    if not isinstance(rows, list) or len(rows) != 306:
        raise ValueError("incomplete schedule")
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
            totals.setdefault(team, [0] * len(STATS))
        if row["status"] == "reported_finished":
            if kick > checked or not isinstance(row["finalScore"], list) or len(row["finalScore"]) != 2:
                raise ValueError("incomplete score facts")
            x, y = [num(v, 0, 99) for v in row["finalScore"]]
            scored.append([mid, a, b, x, y])
            for team, g, o in ((a, x, y), (b, y, x)):
                increments = (1, g > o, g == o, g < o, g, o, g - o, 3 * (g > o) + (g == o))
                totals[team] = [s + n for s, n in zip(totals[team], increments)]
        elif row["status"] != "scheduled" or kick <= checked or row["finalScore"] is not None:
            # Unknown or past unfinished fixtures cannot prove a complete table.
            raise ValueError("incomplete score facts")
    if len(names) != 18 or len(set(names.values())) != 18 or not scored:
        raise ValueError("incomplete team set or no reported scores")
    # UTF-8 compact ASCII JSON array, no trailing newline, sorted integer arrays.
    # Stable across timestamp/irrelevant schedule/label updates.
    identity = [season, sorted(names), sorted(scored)]
    digest = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode("ascii")).hexdigest()
    return season, digest, names, totals


def normalize(raw, base, now):
    if not 0 < len(raw) <= MAX_RAW:
        raise ValueError("invalid upstream body length")
    season, digest, names, totals = score_facts(base, now)
    data = strict_json(raw)
    if not isinstance(data, list) or len(data) != 18:
        raise ValueError("invalid standings row count")
    rows = []
    seen = set()
    for source in data:
        if not isinstance(source, dict):
            raise ValueError("invalid table row")
        team = num(source["teamId"], 1, 2**31 - 1)
        if team not in names or team in seen or name(source["teamName"]) != names[team]:
            raise ValueError("table identity mismatch")
        seen.add(team)
        stats = [num(source[k], -3366 if k == "goalDiff" else 0,
                     34 if k in STATS[:4] else 102 if k == "points" else 3366) for k in STATS]
        if stats != totals[team]:
            raise ValueError("table inconsistent with canonical score facts")
        if rows and rows[-1]["points"] < stats[-1]:
            raise ValueError("unordered source points")
        rows.append(dict(teamId=team, teamName=names[team], **dict(zip(STATS, stats))))
    # Order is exactly the provider response; do not infer official tiebreakers.
    return dict(schema=SCHEMA, source="OpenLigaDB", sourceUrl="https://openligadb.de/",
                license="ODbL-1.0", licenseUrl=LICENSE, league="bl1", season=season,
                scoreFactsSha256=digest, fetchedAtUtc=stamp(now), rows=rows)


def state_initial():
    return dict(schema=STATE_SCHEMA, lastSlot=None, attemptUtc=None, run=None,
                digest=None, retryNotBeforeUtc=None, failures=0, status="idle")


def validate_state(state):
    if not isinstance(state, dict) or set(state) != set(state_initial()) or state["schema"] != STATE_SCHEMA:
        raise ValueError("invalid standalone table state")
    num(state["failures"], 0, 4)
    if state["status"] == "idle":
        if state != state_initial():
            raise ValueError("invalid idle state")
        return state
    if state["status"] not in ("claimed", "success", "failed"):
        raise ValueError("invalid state status")
    if slot(utc(state["attemptUtc"])) != state["lastSlot"] or not re.fullmatch(r"[0-9]+:[0-9]+", state["run"]):
        raise ValueError("invalid slot/run")
    if not re.fullmatch(r"[a-f0-9]{64}", state["digest"]):
        raise ValueError("invalid digest")
    if state["status"] == "success":
        if state["failures"] != 0 or state["retryNotBeforeUtc"] is not None:
            raise ValueError("invalid success")
    elif not state["failures"] or utc(state["retryNotBeforeUtc"]) < utc(state["attemptUtc"]):
        raise ValueError("invalid backoff")
    return state


def read_state(path):
    return validate_state(bounded_read(path, 4096)) if path.exists() else state_initial()


def existing_matches(path, base, now, digest):
    if not path.exists():
        return False
    try:
        table = bounded_read(path, MAX_OUTPUT)
        observed = utc(table["fetchedAtUtc"])
        if table["scoreFactsSha256"] != digest or observed > now:
            return False
        # Independently validate cached field set, identities, arithmetic and order.
        expected = normalize(encode(table["rows"]), base, now)
        expected["fetchedAtUtc"] = table["fetchedAtUtc"]
        return table == expected
    except Exception:
        return False


def prepare(directory, now, start, run):
    """Claim locally, then workflow MUST commit claim before network."""
    directory = Path(directory)
    base = bounded_read(directory / "bundesliga.json", MAX_RAW * 2)
    season, digest, _, _ = score_facts(base, now)
    checked = utc(base["fetchedAtUtc"])
    if checked < start or now - start > timedelta(seconds=150):
        return "deferred-time"
    # Independent existing v3 refresh must have run this slot and no overload.
    groups = load_group_state(directory / "competitions-v3-poll-state.json")
    if groups["lastSlot"] != slot(now) or groups["blockedUntilUtc"] is not None:
        return "deferred-v3"
    state_path = directory / "standings-v1-poll-state.json"
    state = read_state(state_path)
    if state["lastSlot"] is not None and state["lastSlot"] >= slot(now):
        return "deferred-slot"
    if state["retryNotBeforeUtc"] and utc(state["retryNotBeforeUtc"]) > now:
        return "deferred-backoff"
    if existing_matches(directory / "standings-v1.json", base, now, digest):
        return "same-score-facts"
    # Preserve enough space in the existing four-minute runner. No wait unless
    # needed to achieve 60 s since the already completed same-league fetch.
    wait = max(0, 60 - (now - checked).total_seconds())
    if (now - start).total_seconds() + wait > 150:
        return "deferred-time"
    failures = min(state["failures"] + 1, 4)
    claim = dict(schema=STATE_SCHEMA, lastSlot=slot(now), attemptUtc=stamp(now), run=run,
                 digest=digest, retryNotBeforeUtc=stamp(now + timedelta(hours=12 * 2**(failures - 1))),
                 failures=failures, status="claimed")
    write(state_path, validate_state(claim), 4096)
    return "claimed"


def request(season):
    url = URL_BASE + str(num(season, 2000, 2100))
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with wall_timeout(12):
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=12) as reply:
            if reply.status != 200 or reply.geturl() != url or reply.headers.get_content_type() not in ("application/json", "text/json"):
                raise ValueError("unexpected table transport")
            length = reply.headers.get("Content-Length")
            if length is not None and (not length.isdecimal() or int(length) > MAX_RAW):
                raise ValueError("oversized declared body")
            raw = reply.read(MAX_RAW + 1)
            if not 0 < len(raw) <= MAX_RAW:
                raise ValueError("invalid body length")
            return raw


def execute(directory, clock, start, run, fetch=request, delay=time.sleep):
    directory = Path(directory)
    state_path = directory / "standings-v1-poll-state.json"
    state = read_state(state_path)
    now = clock()
    if state["status"] != "claimed" or state["run"] != run or state["lastSlot"] != slot(now):
        return "unclaimed"
    try:
        base = bounded_read(directory / "bundesliga.json", MAX_RAW * 2)
        season, digest, _, _ = score_facts(base, now)
        checked = utc(base["fetchedAtUtc"])
        wait = max(0, 60 - (now - checked).total_seconds())
        if digest != state["digest"] or checked < start or (now - start).total_seconds() + wait > 150:
            raise ValueError("claim no longer valid")
        # Mark consumed locally before request. Persisted remote claim prevents
        # same-slot retries on workflow cancellation or failure to push.
        state["status"] = "failed"
        write(state_path, validate_state(state), 4096)
        if wait:
            delay(wait)
        actual = clock()
        if actual < checked + timedelta(seconds=60) or actual - start > timedelta(seconds=150) or slot(actual) != state["lastSlot"]:
            raise ValueError("request cadence not met")
        raw = fetch(season)
        table = normalize(raw, base, clock())
        write(directory / "standings-v1.json", table, MAX_OUTPUT)
        state.update(status="success", failures=0, retryNotBeforeUtc=None)
    except Exception as error:
        state["status"] = "failed"
        if isinstance(error, urllib.error.HTTPError) and (error.code == 429 or 500 <= error.code <= 599):
            state["retryNotBeforeUtc"] = stamp(max(utc(state["retryNotBeforeUtc"]), retry_after(error.headers.get("Retry-After"), clock())))
        print("table_failed:", type(error).__name__)
    write(state_path, validate_state(state), 4096)
    return state["status"]


if __name__ == "__main__":
    if os.environ.get("GITHUB_EVENT_NAME") != "schedule" or os.environ.get("GITHUB_REPOSITORY") != "Malakinho/mkinho-sports-data" or os.environ.get("GITHUB_REF") != "refs/heads/main":
        print("table_deferred: not ordinary main schedule")
        sys.exit(0)
    clock = lambda: datetime.now(timezone.utc)
    start = datetime.fromtimestamp(int(os.environ["TABLE_JOB_START"]), timezone.utc)
    run = os.environ["GITHUB_RUN_ID"] + ":" + os.environ["GITHUB_RUN_ATTEMPT"]
    if sys.argv[1:] == ["prepare"]:
        result = prepare(DATA, clock(), start, run)
        print("table:", result)
        with open(os.environ["GITHUB_OUTPUT"], "a") as out:
            out.write("claimed=" + ("true" if result == "claimed" else "false") + "\n")
    elif sys.argv[1:] == ["execute"]:
        print("table:", execute(DATA, clock, start, run))
    else:
        sys.exit("invalid operation")
