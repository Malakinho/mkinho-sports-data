"""Group-aware extension of the audited v2 normalized cache.
No raw upstream response or artwork is retained. Source-change timestamps are
opaque local/offset revision markers, never advertised as UTC observation times.
"""
from datetime import datetime,timezone,timedelta
import json,re
from normalize_multi import (SPECS,MAX_BUNDLE,MAX_MATCHES,SOURCE,LICENSE,
    strict_json,normalize,validate_cached,utc,num,ROOT_FIELDS,COMP_FIELDS,ROW_FIELDS)

SCHEMA="mkinho-sports-odbl/multi-v3"
COMP_V3=COMP_FIELDS|{"groupVerification"}
ROW_V3=ROW_FIELDS|{"groupId"}
GROUP_FIELDS={"groupId","sourceChangeStamp","verifiedAtUtc","needsRefresh"}
STAMP=re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,7})?(?:Z|[+-][0-9]{2}:[0-9]{2})?")

def canonical_change(value):
    """Preserve naive source calendar and distinguish it from offset-aware.
    Normalize fraction differences without inventing UTC for naive stamps.
    Keep seventh fractional digit if present (DB DateTime precision)."""
    if not isinstance(value,str) or not STAMP.fullmatch(value):raise ValueError("invalid source change timestamp")
    base=value[:19]
    tail=value[19:]
    fraction=""
    if tail.startswith("."):
        m=re.match(r"\.([0-9]{1,7})",tail)
        fraction=m.group(1);tail=tail[len(m.group(0)):]
    parsed=datetime.fromisoformat(base+(tail.replace("Z","+00:00") if tail else ""))
    if not 2000<=parsed.year<=2100:raise ValueError("unreasonable source timestamp")
    if parsed.tzinfo is not None:
        parsed=parsed.astimezone(timezone.utc)
        suffix="Z"
    else:suffix=""
    return parsed.strftime("%Y-%m-%dT%H:%M:%S")+"."+fraction.ljust(7,"0")+suffix

def compare_change(left,right):
    a=canonical_change(left);b=canonical_change(right)
    if a.endswith("Z")!=b.endswith("Z"):return None
    return (a>b)-(a<b)

def observation(now):return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def check_change(value,now):
    c=canonical_change(value)
    # Naive source dates may be local time; do not make a UTC freshness
    # inference. Reject clearly implausible future values (>24 hours).
    if datetime.fromisoformat(c[:19])>(now+timedelta(days=1)).replace(tzinfo=None):
        raise ValueError("future source marker")
    return c

def normalize_grouped(raw,spec,season,checked_at):
    base=normalize(raw,spec,season,checked_at)
    now=utc(checked_at)
    data=strict_json(raw)
    groups={};fixture_groups={}
    for m in data:
        gid=num(m["group"]["groupOrderID"],1,500)
        marker=check_change(m["lastUpdateDateTime"],now)
        if gid in groups:
            difference=compare_change(marker,groups[gid])
            if difference is None:raise ValueError("incomparable source timestamp")
            if difference>0:groups[gid]=marker
        else:groups[gid]=marker
        fixture_groups[m["matchID"]]=gid
    if not 1<=len(groups)<=100:raise ValueError("unexpected group count")
    base["groupVerification"]=[dict(groupId=gid,sourceChangeStamp=groups[gid],verifiedAtUtc=checked_at,needsRefresh=False) for gid in sorted(groups)]
    for row in base["matches"]:row["groupId"]=fixture_groups[row["id"]]
    return validate_grouped(base,now)

def validate_grouped(c,now):
    if not isinstance(c,dict) or set(c)!=COMP_V3:raise ValueError("invalid grouped competition")
    groups=c["groupVerification"]
    if not isinstance(groups,list) or not 1<=len(groups)<=100:raise ValueError("invalid group metadata")
    fetched=utc(c["fetchedAtUtc"]);group_ids=set()
    for g in groups:
        if not isinstance(g,dict) or set(g)!=GROUP_FIELDS:raise ValueError("invalid group record")
        gid=num(g["groupId"],1,500)
        if gid in group_ids:raise ValueError("duplicate group")
        group_ids.add(gid)
        marker=check_change(g["sourceChangeStamp"],now)
        if marker!=g["sourceChangeStamp"]:raise ValueError("noncanonical source stamp")
        if type(g["needsRefresh"]) is not bool:raise ValueError("invalid group freshness flag")
        verified=utc(g["verifiedAtUtc"])
        if verified<fetched or verified>now+timedelta(minutes=10):raise ValueError("invalid group observation")
    projection={k:v for k,v in c.items() if k!="groupVerification"}
    rows=[]
    used=set()
    for m in c["matches"]:
        if not isinstance(m,dict) or set(m)!=ROW_V3:raise ValueError("invalid grouped fixture")
        gid=num(m["groupId"],1,500)
        if gid not in group_ids:raise ValueError("unknown fixture group")
        used.add(gid);rows.append({k:v for k,v in m.items() if k!="groupId"})
    if used!=group_ids:raise ValueError("unused group verification")
    projection["matches"]=rows
    validate_cached(projection,now)
    return c

def bundle_grouped(competitions,now):
    if not 1<=len(competitions)<=len(SPECS) or len({c["league"] for c in competitions})!=len(competitions):
        raise ValueError("invalid competition selection")
    if sum(len(c["matches"]) for c in competitions)>MAX_MATCHES:raise ValueError("aggregate row limit")
    for comp in competitions:validate_grouped(comp,now)
    root=dict(schema=SCHEMA,source="OpenLigaDB",sourceUrl=SOURCE,license="ODbL-1.0",licenseUrl=LICENSE,competitions=competitions)
    raw=(json.dumps(root,separators=(",",":"),ensure_ascii=False)+"\n").encode()
    if len(raw)>MAX_BUNDLE:raise ValueError("aggregate byte limit")
    return raw

def load_grouped(raw,now):
    if len(raw)>MAX_BUNDLE:raise ValueError("oversized prior grouped bundle")
    root=strict_json(raw)
    if not isinstance(root,dict) or set(root)!=ROOT_FIELDS or root["schema"]!=SCHEMA or root["source"]!="OpenLigaDB" or root["sourceUrl"]!=SOURCE or root["license"]!="ODbL-1.0" or root["licenseUrl"]!=LICENSE:
        raise ValueError("unexpected grouped bundle identity")
    rows=root["competitions"]
    if not isinstance(rows,list):raise ValueError("invalid prior competitions")
    bundle_grouped(rows,now)
    return {c["league"]:c for c in rows}
