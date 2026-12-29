import copy,json,tempfile,unittest
from datetime import datetime,timedelta,timezone
from pathlib import Path
from unittest.mock import patch
from cache_conditional import (
    update,load_state,load_existing,UpstreamBackoff,choose_group
)
from normalize_v3 import normalize_grouped,bundle_grouped,canonical_change,compare_change,observation
from normalize_multi import SPECS

NOW=datetime(2026,12,25,3,17,tzinfo=timezone.utc)
MARKER="2026-12-20T12:23:45.123"
NEW_MARKER="2026-12-25T13:15:00.001"

def raw_fixture(cid="bl2",season=2026,change=None):
    spec=SPECS[cid]
    assert spec.full_round_robin_multiplicity==1
    rows=[]
    for a in range(1,spec.teams+1):
        for b in range(1,spec.teams+1):
            if a==b:continue
            i=len(rows)+1
            g=(i-1)//(spec.teams//2)+1
            date=datetime(season+1,1,15,tzinfo=timezone.utc)+timedelta(days=g,minutes=i)
            rows.append(dict(matchID=i,leagueShortcut=cid,leagueSeason=season,
                matchDateTimeUTC=date.strftime("%Y-%m-%dT%H:%M:%SZ"),
                group=dict(groupOrderID=g),matchIsFinished=False,matchResults=[],
                lastUpdateDateTime=NEW_MARKER if g==change else MARKER,
                team1=dict(teamId=a,teamName=f"{cid} team {a}",teamIconUrl="never-copy"),
                team2=dict(teamId=b,teamName=f"{cid} team {b}",teamIconUrl="never-copy")))
    return json.dumps(rows,separators=(",",":")).encode()

class Conditional(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.output=self.root/"data.json";self.state=self.root/"state.json"
    def tearDown(self):self.temp.cleanup()
    def run_update(self,when,answers,scheduled=False):
        calls=[]
        def fetch(cid,season,group=None):
            calls.append((cid,season,group))
            answer=answers.get(cid,ValueError("not a supported synthetic fixture"))
            if isinstance(answer,Exception):raise answer
            if callable(answer):return answer(cid,season,group)
            return answer
        result=update(self.output,self.state,fetch,when,pause=lambda:None,scheduled=scheduled)
        self.assertEqual(len(calls),len({x[0] for x in calls}))
        return result,calls
    def initial(self):
        result,calls=self.run_update(NOW,{"bl2":raw_fixture()})
        self.assertEqual(result["downloaded"],["bl2"])
        self.assertIn(("bl2",2026,None),calls)
        return load_existing(self.output,NOW)["bl2"]
    def next(self,when,answers):return self.run_update(when,answers)

    def test_initial_fetch_is_only_once_per_league_and_bound_group_data(self):
        comp=self.initial()
        self.assertEqual(len(comp["matches"]),306)
        self.assertEqual(len(comp["groupVerification"]),34)
        self.assertEqual(comp["fetchedAtUtc"],observation(NOW))
        self.assertTrue(all(g["verifiedAtUtc"]==comp["fetchedAtUtc"] for g in comp["groupVerification"]))
        self.assertNotIn("teamIconUrl",self.output.read_text())
        self.assertNotIn('"live"',self.output.read_text())
        result,calls=self.run_update(NOW+timedelta(hours=1),{"bl2":raw_fixture()})
        self.assertEqual(calls,[]);self.assertEqual(result["deferred"],["already-run-slot"])

    def test_unchanged_marker_verifies_only_polled_group_not_whole_fetched_time(self):
        old=self.initial();later=NOW+timedelta(hours=12)
        result,calls=self.next(later,{"bl2":MARKER})
        self.assertEqual(len(result["verified"]),1)
        cid,gid=result["verified"][0]
        self.assertIn((cid,2026,gid),calls)
        self.assertEqual(result["downloaded"],[])
        new=load_existing(self.output,later)[cid]
        self.assertEqual(new["fetchedAtUtc"],old["fetchedAtUtc"])
        self.assertEqual(new["matches"],old["matches"])
        changed=[g for g in new["groupVerification"] if g["verifiedAtUtc"]!=old["fetchedAtUtc"]]
        self.assertEqual(len(changed),1)
        self.assertEqual(changed[0]["groupId"],gid)
        self.assertEqual(changed[0]["verifiedAtUtc"],observation(later))
        self.assertEqual(changed[0]["sourceChangeStamp"],canonical_change(MARKER))

    def test_changed_marker_defers_full_fetch_to_next_slot_and_checks_new_revision(self):
        old=self.initial();later=NOW+timedelta(hours=12)
        result,calls=self.next(later,{"bl2":NEW_MARKER})
        self.assertEqual(len(result["pending"]),1);self.assertEqual(result["downloaded"],[])
        cid,gid=result["pending"][0]
        self.assertIn((cid,2026,gid),calls)
        waiting=load_existing(self.output,later)[cid]
        self.assertEqual(waiting["matches"],old["matches"])
        self.assertEqual(waiting["fetchedAtUtc"],old["fetchedAtUtc"])
        pending_groups=[g for g in waiting["groupVerification"] if g["needsRefresh"]]
        self.assertEqual([g["groupId"] for g in pending_groups],[gid])
        self.assertEqual(pending_groups[0]["verifiedAtUtc"],old["fetchedAtUtc"])
        self.assertEqual(load_state(self.state)["leagues"][cid]["pending"]["groupId"],gid)
        newer=later+timedelta(hours=12)
        result,calls=self.next(newer,{"bl2":raw_fixture(change=gid)})
        self.assertIn(("bl2",2026,None),calls);self.assertEqual(result["downloaded"],["bl2"])
        comp=load_existing(self.output,newer)[cid]
        self.assertEqual(comp["fetchedAtUtc"],observation(newer))
        self.assertTrue(all(not g["needsRefresh"] for g in comp["groupVerification"]))
        self.assertIsNone(load_state(self.state)["leagues"][cid]["pending"])

    def test_malformed_older_or_incomparable_marker_never_advances_data(self):
        self.initial();original=self.output.read_bytes()
        for i,marker in enumerate(("not a date","2026-12-19T12:00:00",MARKER+"Z"),1):
            result,calls=self.next(NOW+timedelta(hours=12*i),{"bl2":marker})
            self.assertFalse(result["verified"]);self.assertFalse(result["pending"])
            self.assertEqual(self.output.read_bytes(),original)

    def test_stale_full_response_does_not_ack_pending_marker(self):
        self.initial()
        r,_=self.next(NOW+timedelta(hours=12),{"bl2":NEW_MARKER})
        self.assertTrue(r["pending"])
        orig=self.output.read_bytes()
        r,_=self.next(NOW+timedelta(hours=24),{"bl2":raw_fixture()})
        self.assertFalse(r["downloaded"]);self.assertEqual(self.output.read_bytes(),orig)
        self.assertIsNone(load_state(self.state)["leagues"]["bl2"]["pending"])
        r,calls=self.next(NOW+timedelta(hours=36),{"bl2":NEW_MARKER})
        self.assertTrue(r["pending"]);self.assertIsNotNone(calls[0][2])

    def test_429_5xx_backoff_is_persisted_exponential_and_stops_other_leagues(self):
        r,calls=self.next(NOW,{"bl2":UpstreamBackoff(429)})
        self.assertEqual(calls,[("bl2",2026,None)]);self.assertFalse(self.output.exists())
        self.assertEqual(r["backoff"],observation(NOW+timedelta(hours=12)))
        r,calls=self.next(NOW+timedelta(hours=12),{"bl2":UpstreamBackoff(503)})
        self.assertEqual(calls,[("bl2",2026,None)])
        self.assertEqual(r["backoff"],observation(NOW+timedelta(hours=36)))
        r,calls=self.next(NOW+timedelta(hours=24),{"bl2":raw_fixture()})
        self.assertEqual(calls,[]);self.assertEqual(r["backoff"],observation(NOW+timedelta(hours=36)))
        r,calls=self.next(NOW+timedelta(hours=36),{"bl2":raw_fixture()})
        self.assertTrue(r["downloaded"]);self.assertEqual(load_state(self.state)["failures"],0)

    def test_manual_slot_boundary_does_not_bypass_minimum_spacing(self):
        before=datetime(2026,12,25,11,59,tzinfo=timezone.utc)
        self.next(before,{"bl2":raw_fixture()})
        r,calls=self.next(before+timedelta(minutes=1),{"bl2":MARKER})
        self.assertEqual(calls,[]);self.assertEqual(r["deferred"],["minimum-run-spacing"])
    def test_retry_after_longer_than_exponential_is_respected(self):
        r,calls=self.next(NOW,{"bl2":UpstreamBackoff(429,"172800")})
        self.assertEqual(r["backoff"],observation(NOW+timedelta(days=2)))
        self.assertEqual(len(calls),1)
        r,calls=self.next(NOW+timedelta(hours=12),{"bl2":raw_fixture()})
        self.assertEqual(calls,[])

    def test_last_good_retained_on_all_errors_and_malformed_prior_blocks_requests(self):
        self.initial();orig=self.output.read_bytes()
        r,_=self.next(NOW+timedelta(hours=12),{})
        self.assertFalse(r["downloaded"]);self.assertFalse(r["verified"])
        self.assertEqual(orig,self.output.read_bytes())
        self.output.write_bytes(b'{"schema":"forged"}')
        with self.assertRaises(ValueError):self.next(NOW+timedelta(hours=24),{"bl2":raw_fixture()})
        self.assertEqual(self.output.read_bytes(),b'{"schema":"forged"}')

    def test_inconsistent_pending_state_cannot_trigger_heavy_fetch(self):
        old=self.initial()
        state=json.loads(self.state.read_text())
        state["leagues"]["bl2"]["pending"]={"groupId":1,"sourceChangeStamp":canonical_change(NEW_MARKER)}
        self.state.write_text(json.dumps(state))
        r,calls=self.next(NOW+timedelta(hours=12),{"bl2":MARKER})
        self.assertIn(("bl2",2026,1),calls)
        self.assertFalse(r["downloaded"])
        self.assertEqual(len(r["verified"]),1)
    def test_known_changed_group_cannot_be_reverified_by_rolled_back_marker(self):
        self.initial()
        r,_=self.next(NOW+timedelta(hours=12),{"bl2":NEW_MARKER})
        gid=r["pending"][0][1]
        r,_=self.next(NOW+timedelta(hours=24),{"bl2":raw_fixture()})
        before=self.output.read_bytes()
        r,_=self.next(NOW+timedelta(hours=36),{"bl2":MARKER})
        self.assertFalse(r["verified"])
        self.assertEqual(self.output.read_bytes(),before)
        comp=load_existing(self.output,NOW+timedelta(hours=36))["bl2"]
        self.assertTrue(next(g for g in comp["groupVerification"] if g["groupId"]==gid)["needsRefresh"])
    def test_no_future_naive_utc_confusion_and_rotating_poll(self):
        comp=self.initial()
        self.assertIsNone(compare_change(MARKER,MARKER+"Z"))
        self.assertEqual(compare_change(MARKER,MARKER+"0000"),0)
        self.assertEqual(compare_change("2026-12-20T12:00:00+01:00","2026-12-20T11:00:00Z"),0)
        self.assertEqual(choose_group(comp,NOW,3),1)
        # Later near first kickoff; nearest group is prioritized.
        later=datetime(2027,1,16,tzinfo=timezone.utc)
        self.assertIn(choose_group(comp,later,0),range(1,5))

    def test_stale_full_timestamp_never_restamped_even_after_multiple_unchanged_polls(self):
        initial=self.initial()
        for i in range(1,6):self.next(NOW+timedelta(hours=12*i),{"bl2":MARKER})
        later=NOW+timedelta(hours=60)
        current=load_existing(self.output,later)["bl2"]
        self.assertEqual(current["fetchedAtUtc"],initial["fetchedAtUtc"])
        self.assertEqual(current["matches"],initial["matches"])
        self.assertTrue(any(g["verifiedAtUtc"]==initial["fetchedAtUtc"] for g in current["groupVerification"]))
        self.assertTrue(any(g["verifiedAtUtc"]==observation(later) for g in current["groupVerification"]))

    def test_scheduled_table_basis_rotates_and_replaces_markers(self):
        """Reproduce the two stale full bases seen in the real scheduled run."""
        self.run_update(NOW,{"bl2":raw_fixture("bl2"),"bl3":raw_fixture("bl3")})
        old=load_existing(self.output,NOW)
        t=NOW+timedelta(hours=60)
        r,calls=self.run_update(t,{"bl2":MARKER,"bl3":raw_fixture("bl3")},scheduled=True)
        self.assertEqual(r["table_basis_attempt"],"bl3")
        self.assertEqual(r["downloaded"],["bl3"])
        self.assertEqual(len([c for c in calls if c[0] in ("bl2","bl3")]),2)
        self.assertIn(("bl3",2026,None),calls)
        self.assertTrue(any(cid=="bl2" and gid is not None for cid,_,gid in calls))
        first=load_existing(self.output,t)
        self.assertEqual(first["bl2"]["fetchedAtUtc"],old["bl2"]["fetchedAtUtc"])
        self.assertEqual(first["bl3"]["fetchedAtUtc"],observation(t))
        self.assertEqual(len(first["bl3"]["groupVerification"]),38)
        self.assertTrue(all(g["verifiedAtUtc"]==observation(t) for g in first["bl3"]["groupVerification"]))
        self.assertEqual(load_state(self.state)["tableRefreshNext"],"bl2")
        t+=timedelta(hours=12)
        r,calls=self.run_update(t,{"bl2":raw_fixture(),"bl3":MARKER},scheduled=True)
        self.assertEqual(r["table_basis_attempt"],"bl2")
        self.assertEqual(r["downloaded"],["bl2"])
        self.assertEqual(load_state(self.state)["tableRefreshNext"],"bl3")
        second=load_existing(self.output,t)
        self.assertEqual(len(second["bl2"]["groupVerification"]),34)
        self.assertEqual(second["bl3"]["fetchedAtUtc"],first["bl3"]["fetchedAtUtc"])
        r,calls=self.run_update(t+timedelta(hours=12),{"bl2":MARKER,"bl3":MARKER},scheduled=True)
        self.assertNotIn("table_basis_attempt",r)
        self.assertTrue(all(gid is not None for cid,_,gid in calls if cid in ("bl2","bl3")))

    def test_manual_dispatch_never_uses_periodic_full_fetch(self):
        self.initial()
        r,calls=self.run_update(NOW+timedelta(hours=60),{"bl2":MARKER},scheduled=False)
        self.assertNotIn("table_basis_attempt",r)
        self.assertTrue(any(cid=="bl2" and gid is not None for cid,_,gid in calls))
        self.assertEqual(load_existing(self.output,NOW+timedelta(hours=60))["bl2"]["fetchedAtUtc"],observation(NOW))

    def test_failed_table_basis_preserves_last_good_and_rotates(self):
        self.run_update(NOW,{"bl2":raw_fixture(),"bl3":raw_fixture("bl3")})
        t=NOW+timedelta(hours=60)
        before=load_existing(self.output,NOW)["bl3"]
        # Same valid round-robin but deliberately older source revisions.
        rolled=raw_fixture("bl3").replace(MARKER.encode(),b"2026-12-19T12:23:45.123")
        r,calls=self.run_update(t,{"bl2":MARKER,"bl3":rolled},scheduled=True)
        self.assertEqual(r["table_basis_attempt"],"bl3")
        self.assertIn(("bl3","ValueError"),r["failed"])
        self.assertEqual(load_existing(self.output,t)["bl3"],before)
        self.assertEqual(load_state(self.state)["tableRefreshNext"],"bl2")
        r,_=self.run_update(t+timedelta(hours=12),{"bl2":raw_fixture(),"bl3":MARKER},scheduled=True)
        self.assertEqual(r["table_basis_attempt"],"bl2")
        self.assertEqual(r["downloaded"],["bl2"])

    def test_table_basis_rejects_bad_group_shape_and_keeps_old_data(self):
        self.initial();t=NOW+timedelta(hours=60)
        rows=json.loads(raw_fixture())
        rows[0]["group"]["groupOrderID"]=2
        old=self.output.read_bytes()
        r,_=self.run_update(t,{"bl2":json.dumps(rows).encode()},scheduled=True)
        self.assertIn(("bl2","ValueError"),r["failed"])
        self.assertEqual(self.output.read_bytes(),old)

    def test_table_basis_overload_does_not_retry_or_bypass_backoff(self):
        self.run_update(NOW,{"bl2":raw_fixture(),"bl3":raw_fixture("bl3")})
        t=NOW+timedelta(hours=60)
        r,calls=self.run_update(t,{"bl2":MARKER,"bl3":UpstreamBackoff(429,"86400")},scheduled=True)
        self.assertEqual(r["table_basis_attempt"],"bl3")
        self.assertEqual(calls[-1],("bl3",2026,None))
        self.assertEqual(r["backoff"],observation(t+timedelta(days=1)))
        r,calls=self.run_update(t+timedelta(hours=12),{},scheduled=True)
        self.assertEqual(calls,[])
        self.assertEqual(r["backoff"],observation(t+timedelta(days=1)))

    def test_known_pending_group_uses_existing_revision_path(self):
        self.initial();t=NOW+timedelta(hours=60)
        r,_=self.run_update(t,{"bl2":NEW_MARKER},scheduled=False)
        gid=r["pending"][0][1]
        r,calls=self.run_update(t+timedelta(hours=12),{"bl2":raw_fixture(change=gid)},scheduled=True)
        self.assertNotIn("table_basis_attempt",r)
        self.assertEqual(r["downloaded"],["bl2"])
        self.assertIn(("bl2",2026,None),calls)


if __name__=="__main__":unittest.main()
