import copy
import json
import tempfile
import unittest
import urllib.error
from datetime import datetime,timedelta,timezone
from pathlib import Path

import standings as old
import standings_multi as multi
from cache_conditional import state_initial as group_initial, save_state as save_group, slot, update as refresh_groups, load_existing
from normalize_multi import SPECS
from normalize_v3 import normalize_grouped,bundle_grouped
from test_conditional import raw_fixture
from test_standings import fixture as bl1_fixture, source as bl1_source

NOW=datetime(2026,12,27,12,30,0,tzinfo=timezone.utc)


def group_fixture(league,now=NOW,changed=False):
    data=json.loads(raw_fixture(league))
    for i,r in enumerate(data[:multi.SPECS[league][0]//2]):
        r.update(matchDateTimeUTC=old.stamp(now-timedelta(days=1,minutes=i)),matchIsFinished=True,
                 matchResults=[dict(resultTypeID=2,pointsTeam1=3 if changed and i==0 else 2,pointsTeam2=1)])
    return normalize_grouped(old.encode(data),SPECS[league],2026,old.stamp(now-timedelta(seconds=25)))


def source(comp,now=NOW):
    _,_,names,totals=multi.score_facts(comp,now)
    # A deliberately different tie order; exact source sequence must survive.
    return sorted([dict(teamId=k,teamInfoId=9999,teamName=names[k],teamIconUrl="https://invalid/logo",
                        shortName="not retained",wikidataId="not retained",**dict(zip(old.STATS,totals[k])))
                   for k in reversed(sorted(names))],key=lambda r:-r["points"])


class TestSharedStandings(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.d=Path(self.temp.name);self.now=NOW;self.calls=[]
        self.setup_slot()

    def setup_slot(self,changed=None,blocked=None,old_group=False):
        self.start=self.now-timedelta(seconds=45)
        self.completed=self.now-timedelta(seconds=15)
        self.base=bl1_fixture(self.now,changed=="bl1")
        old.write(self.d/"bundesliga.json",self.base,MAX_CANONICAL)
        self.grouped={league:group_fixture(league,self.now,changed==league) for league in multi.SPECS}
        if old_group:
            for comp in self.grouped.values():
                prior=self.now-timedelta(hours=6)
                comp["fetchedAtUtc"]=old.stamp(prior)
                # Reuse actual old scores; all groups verified prior only.
                for g in comp["groupVerification"]:g["verifiedAtUtc"]=old.stamp(prior)
        self.write_groups(blocked)

    def write_groups(self,blocked=None):
        raw=bundle_grouped(list(self.grouped.values()),self.now)
        (self.d/"competitions-v3.json").write_bytes(raw)
        g=group_initial()
        g.update(lastSlot=slot(self.now),lastRunUtc=old.stamp(self.start+timedelta(seconds=5)),blockedUntilUtc=blocked,
                 leagues={league:dict(season=2026,pollCount=1,pending=None) for league in multi.SPECS})
        save_group(self.d/"competitions-v3-poll-state.json",g)

    def claim(self,run="1:1"):
        return multi.prepare(self.d,self.now,self.start,self.completed,run)

    def fetch(self,league,season):
        self.calls.append(league)
        self.assertEqual(season,2026)
        if league=="bl1":
            self.assertGreaterEqual(self.now- old.utc(self.base["fetchedAtUtc"]),timedelta(seconds=60))
            return old.encode(bl1_source(self.base,self.now))
        self.assertGreaterEqual(self.now-self.completed,timedelta(seconds=60))
        return old.encode(source(self.grouped[league],self.now))

    def execute(self,run="1:1",fetch=None):
        return multi.execute(self.d,lambda:self.now,self.start,self.completed,run,fetch or self.fetch,
                             delay=lambda n:setattr(self,"now",self.now+timedelta(seconds=n)))

    def advance_slot(self,changed=None,**kwargs):
        self.now+=timedelta(hours=12)
        self.setup_slot(changed,**kwargs)

    def test_exact_multi_output_no_names_or_icons(self):
        entries={}
        for league,comp in self.grouped.items():
            raw=source(comp,self.now)
            table=multi.normalize(old.encode(raw),comp,self.now)
            self.assertEqual([x["teamId"] for x in table["rows"]],[x["teamId"] for x in raw])
            self.assertEqual(len(table["rows"]),multi.SPECS[league][0])
            self.assertEqual(table["canonicalFetchedAtUtc"],comp["fetchedAtUtc"])
            for row in table["rows"]:
                self.assertEqual(set(row),multi.ROW_FIELDS)
            entries[league]=table
            self.assertTrue(multi.compatible(table,comp,self.now))
        normalized=multi.bundle(entries,self.now)
        self.assertNotIn("teamName",json.dumps(normalized))
        self.assertNotIn("invalid/logo",json.dumps(normalized))
        self.assertLess(len(old.encode(normalized)),32*1024)
        old.write(self.d/multi.MULTI_FILE,normalized,multi.MAX_OUTPUT)
        self.assertEqual(multi.read_multi(self.d/multi.MULTI_FILE,self.now),entries)

    def test_invalid_source_fails_closed(self):
        comp=self.grouped["bl3"]
        for mut in [lambda x:x.pop(),lambda x:x[0].pop("teamId"),lambda x:x[0].update(teamName="wrong"),
                    lambda x:x[0].update(teamId=x[1]["teamId"]),lambda x:x[0].update(points=100),
                    lambda x:x[0].update(matches=True),lambda x:x.reverse()]:
            data=source(comp,self.now);mut(data)
            with self.assertRaises((ValueError,KeyError)):multi.normalize(old.encode(data),comp,self.now)
        with self.assertRaises(ValueError):multi.normalize(b"x"*(multi.MAX_RAW+1),comp,self.now)
        with self.assertRaises(ValueError):multi.normalize(old.encode(source(comp,self.now)).replace(b'"teamId":',b'"teamId":1,"teamId":',1),comp,self.now)

    def test_pending_stale_past_scope_rejected(self):
        comp=self.grouped["bl2"]
        for mut in [lambda c:c["groupVerification"][-1].update(needsRefresh=True),
                    lambda c:c["matches"].pop(),
                    lambda c:c["matches"][0].update(finalScore=None),
                    lambda c:c["matches"][-1].update(kickoffUtc=old.stamp(self.now-timedelta(seconds=1)))]:
            bad=copy.deepcopy(comp);mut(bad)
            with self.assertRaises(ValueError):multi.score_facts(bad,self.now)
        with self.assertRaises(ValueError):multi.score_facts(comp,self.now+timedelta(days=3))
        self.assertEqual(multi.score_facts(comp,self.now+timedelta(days=3),fresh=False)[1],multi.score_facts(comp,self.now)[1])

    def test_last_known_only_digest_exact_no_pending(self):
        comp=self.grouped["bl2"]
        table=multi.normalize(old.encode(source(comp,self.now)),comp,self.now)
        self.assertEqual(multi.presentation(table,comp,self.now),"reported")
        self.assertEqual(multi.presentation(table,comp,self.now+timedelta(days=3)),"last-known")
        self.assertIsNone(multi.presentation(table,comp,self.now+timedelta(days=31)))
        bad=copy.deepcopy(comp);bad["groupVerification"][-1]["needsRefresh"]=True
        self.assertIsNone(multi.presentation(table,bad,self.now))
        future=group_fixture("bl2",self.now+timedelta(hours=12),True)
        self.assertIsNone(multi.presentation(table,future,self.now+timedelta(hours=12)))
        malformed=copy.deepcopy(table);malformed["rows"][0]["teamName"]="not permitted"
        self.assertIsNone(multi.presentation(malformed,comp,self.now))

    def test_fair_global_rotation_and_no_restatement(self):
        self.assertEqual(self.claim(),"claimed")
        self.assertEqual(multi.read_state(self.d)["league"],"bl1")
        self.assertEqual(self.claim("2:1"),"deferred-slot")
        self.assertEqual(self.execute("2:1"),"unclaimed")
        self.assertEqual(self.execute(),"success")
        bl1_before=(self.d/"standings-v1.json").read_bytes()
        self.assertEqual(old.bounded_read(self.d/"standings-v1.json",old.MAX_OUTPUT)["schema"],old.SCHEMA)
        self.advance_slot()
        self.assertEqual(self.claim("2:1"),"claimed")
        self.assertEqual(multi.read_state(self.d)["league"],"bl2")
        self.assertEqual(self.execute("2:1"),"success")
        bl2_before=multi.read_multi(self.d/multi.MULTI_FILE,self.now)["bl2"]
        self.advance_slot()
        self.assertEqual(self.claim("3:1"),"claimed")
        self.assertEqual(multi.read_state(self.d)["league"],"bl3")
        self.assertEqual(self.execute("3:1"),"success")
        self.assertEqual(self.calls,["bl1","bl2","bl3"])
        self.assertEqual(multi.read_multi(self.d/multi.MULTI_FILE,self.now)["bl2"],bl2_before)
        self.assertEqual((self.d/"standings-v1.json").read_bytes(),bl1_before)
        self.advance_slot()
        self.assertEqual(self.claim("4:1"),"no-due-eligible-table")
        self.assertEqual(self.execute("4:1"),"unclaimed")
        self.advance_slot(changed="bl2")
        self.assertEqual(self.claim("5:1"),"claimed")
        self.assertEqual(multi.read_state(self.d)["league"],"bl2")
        before3=multi.read_multi(self.d/multi.MULTI_FILE,self.now)["bl3"]
        self.assertEqual(self.execute("5:1"),"success")
        self.assertEqual(multi.read_multi(self.d/multi.MULTI_FILE,self.now)["bl3"],before3)
        self.assertEqual(self.calls,["bl1","bl2","bl3","bl2"])
        self.assertEqual(old.read_state(self.d/multi.LEGACY_STATE),multi.legacy_projection(multi.read_state(self.d)))

    def test_migrate_old_claim_and_global_backoff(self):
        # Original standalone claim is an ordinary slot already reserved.
        self.assertEqual(old.prepare(self.d,self.now,self.start,"legacy:1".replace("legacy","9")),"claimed")
        self.assertEqual(self.claim(),"deferred-slot")
        self.assertEqual(self.execute(),"unclaimed")
        self.advance_slot()
        self.assertEqual(self.claim("2:1"),"claimed")
        self.assertEqual(multi.read_state(self.d)["league"],"bl2")
        calls=[]
        def busy(league,season):
            calls.append(league)
            raise urllib.error.HTTPError("url",429,"busy",{"Retry-After":"86400"},None)
        self.assertEqual(self.execute("2:1",busy),"failed")
        self.assertEqual(calls,["bl2"])
        self.assertEqual(old.read_state(self.d/multi.LEGACY_STATE)["status"],"failed")
        self.advance_slot()
        self.assertEqual(self.claim("3:1"),"deferred-backoff")
        self.assertEqual(self.execute("3:1"),"unclaimed")
        self.assertFalse((self.d/multi.MULTI_FILE).exists())

    def test_refuse_inconsistent_guard_and_uncommitted_claim(self):
        self.assertEqual(self.claim(),"claimed")
        old.write(self.d/multi.LEGACY_STATE,old.state_initial(),multi.STATE_LIMIT)
        with self.assertRaises(ValueError):self.claim("2:1")
        with self.assertRaises(ValueError):self.execute()

    def test_budget_and_no_successful_ordinary_group_read(self):
        self.assertEqual(self.claim(),"claimed");self.assertEqual(self.execute(),"success")
        self.advance_slot(old_group=True)
        self.assertEqual(self.claim("2:1"),"no-due-eligible-table")
        self.setup_slot(blocked=old.stamp(self.now+timedelta(hours=12)))
        self.assertEqual(self.claim("2:1"),"deferred-v3")
        self.setup_slot()
        self.start=self.now-timedelta(seconds=125)
        self.completed=self.now-timedelta(seconds=1)
        self.write_groups()
        self.assertEqual(self.claim("2:1"),"no-due-eligible-table")
        self.assertEqual(self.calls,["bl1"])

    def test_reject_stale_claim_and_retain_other_tables(self):
        self.assertEqual(self.claim(),"claimed");self.assertEqual(self.execute(),"success")
        self.advance_slot();self.assertEqual(self.claim("2:1"),"claimed")
        self.assertEqual(self.execute("2:1"),"success")
        before=(self.d/multi.MULTI_FILE).read_bytes()
        self.advance_slot();self.assertEqual(self.claim("3:1"),"claimed")
        self.grouped["bl3"]=group_fixture("bl3",self.now,True);self.write_groups()
        self.assertEqual(self.execute("3:1"),"failed")
        self.assertEqual((self.d/multi.MULTI_FILE).read_bytes(),before)
        self.assertEqual(self.calls,["bl1","bl2"])

    def test_scheduled_stale_basis_correction_reaches_real_table_entrypoint(self):
        """Use the same producer and claim/execute flow as the scheduled workflow;
        injected sources only, including 34/38 groups and real score arithmetic.
        """
        # Seed the already-verified BL1 table so normal fair selection moves on.
        old.write(self.d/"standings-v1.json",old.normalize(old.encode(bl1_source(self.base,self.now)),self.base,self.now),old.MAX_OUTPUT)
        t=self.now-timedelta(hours=60)
        stale={league:group_fixture(league,t) for league in multi.SPECS}
        grouped_path=self.d/"competitions-v3.json"
        state_path=self.d/"competitions-v3-poll-state.json"
        grouped_path.write_bytes(bundle_grouped(list(stale.values()),self.now))
        g=group_initial()
        g.update(lastSlot=slot(t),lastRunUtc=old.stamp(t),
                 leagues={league:dict(season=2026,pollCount=4,pending=None) for league in multi.SPECS})
        save_group(state_path,g)
        r=self.now-timedelta(seconds=25)
        calls=[]
        def fixture_source(cid,season,group=None):
            calls.append((cid,group))
            comp=stale.get(cid)
            if comp is None:raise ValueError("unapproved synthetic fixture")
            marks={x["groupId"]:x["sourceChangeStamp"] for x in comp["groupVerification"]}
            if group is not None:return marks[group]
            return old.encode([dict(matchID=m["id"],leagueShortcut=cid,leagueSeason=season,
                matchDateTimeUTC=m["kickoffUtc"],group=dict(groupOrderID=m["groupId"]),
                matchIsFinished=m["status"]=="reported_finished",lastUpdateDateTime=marks[m["groupId"]],
                matchResults=[dict(resultTypeID=2,pointsTeam1=m["finalScore"][0],pointsTeam2=m["finalScore"][1])] if m["finalScore"] is not None else [],
                team1=dict(teamId=m["team1Id"],teamName=m["team1"]),team2=dict(teamId=m["team2Id"],teamName=m["team2"])) for m in comp["matches"]])
        report=refresh_groups(grouped_path,state_path,fixture_source,r,pause=lambda:None,scheduled=True)
        self.assertEqual(report["table_basis_attempt"],"bl3")
        self.assertEqual(report["downloaded"],["bl3"])
        self.assertEqual(len(calls),len({cid for cid,_ in calls}))
        self.grouped=load_existing(grouped_path,self.now)
        self.assertEqual(len(self.grouped["bl3"]["groupVerification"]),38)
        self.assertEqual(self.claim("99:1"),"claimed")
        self.assertEqual(self.execute("99:1"),"success")
        self.assertEqual(self.calls,["bl3"])
        entries=multi.read_multi(self.d/multi.MULTI_FILE,self.now)
        self.assertEqual(len(entries["bl3"]["rows"]),20)
        self.assertTrue(multi.compatible(entries["bl3"],self.grouped["bl3"],self.now))
        self.assertNotIn("bl2",entries)
        # Next ordinary slot can refresh BL2 rather than repeatedly fetching BL3.
        self.now+=timedelta(hours=12)
        self.start=self.now-timedelta(seconds=45)
        self.completed=self.now-timedelta(seconds=15)
        self.base=bl1_fixture(self.now)
        old.write(self.d/"bundesliga.json",self.base,MAX_CANONICAL)
        report=refresh_groups(grouped_path,state_path,fixture_source,self.now-timedelta(seconds=25),pause=lambda:None,scheduled=True)
        self.assertEqual(report["table_basis_attempt"],"bl2")
        self.grouped=load_existing(grouped_path,self.now)
        self.assertEqual(len(self.grouped["bl2"]["groupVerification"]),34)
        self.assertEqual(self.claim("100:1"),"claimed")
        self.assertEqual(self.execute("100:1"),"success")
        self.assertEqual(self.calls,["bl3","bl2"])
        entries2=multi.read_multi(self.d/multi.MULTI_FILE,self.now)
        self.assertEqual(entries2["bl3"],entries["bl3"])
        self.assertEqual(len(entries2["bl2"]["rows"]),18)
        self.assertTrue(multi.compatible(entries2["bl2"],self.grouped["bl2"],self.now))


MAX_CANONICAL=128*1024
if __name__=="__main__":unittest.main()
