import copy
import json
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from cache import normalize as canonical
from cache_conditional import state_initial as group_initial, save_state as save_group, slot
from standings import *
from test_cache import rows

NOW=datetime(2026,12,27,12,30,0,tzinfo=timezone.utc)
START=NOW-timedelta(seconds=35)


def fixture(now=NOW,changed=False):
    data=rows()
    for r in data:
        for k in ("team1","team2"):r[k]["teamName"]="QA Club "+str(r[k]["teamId"])
    for i,r in enumerate(data[:18]):
        r.update(matchDateTimeUTC="2026-12-24T18:00:00Z",matchIsFinished=True,
                 matchResults=[dict(resultTypeID=2,pointsTeam1=2 if i or not changed else 3,pointsTeam2=1)])
    return canonical(json.dumps(data).encode(),2026,stamp(now-timedelta(seconds=30)))


def source(base,now=NOW):
    _,_,names,totals=score_facts(base,now)
    # Reverse team IDs as deliberately source-determined tie order.
    return sorted([dict(teamId=k,teamInfoId=9999,teamName=names[k],teamIconUrl="https://invalid/logo",
                        **dict(zip(STATS,totals[k]))) for k in reversed(sorted(names))],
                  key=lambda r:-r["points"])


class TestStandings(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.d=Path(self.temp.name)
        self.base=fixture()
        self.raw=encode(source(self.base))
        self.now=NOW
        self.set_base(self.base)
        self.set_groups()

    def set_base(self,base):
        write(self.d/"bundesliga.json",base,MAX_RAW*2)

    def set_groups(self,blocked=None):
        state=group_initial()
        state.update(lastSlot=slot(self.now),lastRunUtc=stamp(self.now),blockedUntilUtc=blocked)
        save_group(self.d/"competitions-v3-poll-state.json",state)

    def claim(self,run="1:1"):
        return prepare(self.d,self.now,self.now-timedelta(seconds=35),run)

    def execute(self,fetch=None,run="1:1"):
        start=self.now-timedelta(seconds=35)
        def advance(s):
            self.now+=timedelta(seconds=s)
        return execute(self.d,lambda:self.now,start,run,fetch or (lambda season:self.raw),advance)

    def test_normalize_preserves_order_no_icons(self):
        table=normalize(self.raw,self.base,NOW)
        self.assertEqual([r["teamId"] for r in table["rows"]],[r["teamId"] for r in source(self.base)])
        self.assertNotIn("teamIconUrl",str(table))
        self.assertNotIn("invalid/logo",str(table))
        self.assertNotIn("teamInfoId",str(table))
        self.assertEqual(table["schema"],SCHEMA)
        self.assertEqual(table["license"],"ODbL-1.0")
        self.assertEqual(len(table["rows"]),18)

    def test_strict_data(self):
        for mut in (lambda x:x.pop(),lambda x:x[0].update(teamId=x[1]["teamId"]),
                    lambda x:x[0].update(teamId=999999),lambda x:x[0].pop("teamId"),
                    lambda x:x[0].update(teamName="wrong"),lambda x:x[0].update(points=0),
                    lambda x:x[0].update(matches=True),lambda x:x.reverse()):
            data=source(self.base);mut(data)
            with self.assertRaises((ValueError,KeyError)):normalize(encode(data),self.base,NOW)
        with self.assertRaises(ValueError):normalize(b"x"*(MAX_RAW+1),self.base,NOW)
        with self.assertRaises(ValueError):normalize(self.raw.replace(b'"teamId":',b'"teamId":1,"teamId":',1),self.base,NOW)

    def test_incomplete_canonical(self):
        bad=copy.deepcopy(self.base);bad["matches"][0]["finalScore"]=None
        with self.assertRaises(ValueError):score_facts(bad,NOW)
        bad=copy.deepcopy(self.base);bad["matches"][0].update(status="unknown",finalScore=None)
        with self.assertRaises(ValueError):score_facts(bad,NOW)
        with self.assertRaises(ValueError):score_facts(self.base,NOW+timedelta(days=3))

    def test_claim_once_wait_and_revalidation(self):
        self.assertEqual(self.claim(),"claimed")
        self.assertEqual(self.claim("2:1"),"deferred-slot")
        self.assertEqual(self.execute(run="2:1"),"unclaimed")
        def fetch(season):
            self.assertEqual(season,2026)
            self.assertGreaterEqual(self.now-utc(self.base["fetchedAtUtc"]),timedelta(seconds=60))
            return self.raw
        self.assertEqual(self.execute(fetch),"success")
        self.assertEqual(self.execute(fetch),"unclaimed")
        self.assertTrue((self.d/"standings-v1.json").is_file())
        table=bounded_read(self.d/"standings-v1.json",MAX_OUTPUT)
        self.assertEqual(table["fetchedAtUtc"],stamp(self.now))
        self.assertEqual(read_state(self.d/"standings-v1-poll-state.json")["failures"],0)
        self.now+=timedelta(hours=12)
        self.set_base(fixture(self.now));self.set_groups()
        self.assertEqual(self.claim("2:1"),"same-score-facts")
        # No restamping.
        self.assertEqual(bounded_read(self.d/"standings-v1.json",MAX_OUTPUT),table)
        base=fixture(self.now,changed=True);self.set_base(base)
        self.raw=encode(source(base,self.now))
        self.assertEqual(self.claim("2:1"),"claimed")
        self.assertEqual(self.execute(run="2:1"),"success")

    def test_failure_retains_last_good_and_backoff(self):
        self.assertEqual(self.claim(),"claimed")
        self.assertEqual(self.execute(),"success")
        prior=(self.d/"standings-v1.json").read_bytes()
        self.now+=timedelta(hours=12); self.set_base(fixture(self.now,changed=True));self.set_groups()
        self.assertEqual(self.claim("2:1"),"claimed")
        def fail(_):raise urllib.error.HTTPError("url",429,"busy",{"Retry-After":"86400"},None)
        self.assertEqual(self.execute(fail,run="2:1"),"failed")
        self.assertEqual((self.d/"standings-v1.json").read_bytes(),prior)
        self.now+=timedelta(hours=12);self.set_base(fixture(self.now,changed=True));self.set_groups()
        self.assertEqual(self.claim("3:1"),"deferred-backoff")

    def test_budget_and_overload(self):
        self.assertEqual(prepare(self.d,NOW,NOW-timedelta(seconds=151),"1:1"),"deferred-time")
        self.set_groups(stamp(NOW+timedelta(hours=12)))
        self.assertEqual(self.claim(),"deferred-v3")
        self.assertFalse((self.d/"standings-v1-poll-state.json").exists())

    def test_claim_fails_closed_after_digest_change(self):
        self.assertEqual(self.claim(),"claimed")
        self.set_base(fixture(changed=True))
        self.assertEqual(self.execute(lambda _:self.fail("must not request")),"failed")
        self.assertFalse((self.d/"standings-v1.json").exists())

if __name__=="__main__":unittest.main()
