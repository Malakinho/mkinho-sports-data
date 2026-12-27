import copy,json,tempfile,unittest
from datetime import datetime,timedelta,timezone
from pathlib import Path

from cache import normalize as normalize_bl1,update as update_bl1
from cache_conditional import update,load_existing,UpstreamBackoff
from match_details import (FILENAME,MAX_BYTES,MAX_GOALS,MAX_PER_LEAGUE,ROOT,
                           normalize_details,load_details,serialize,update_details,read_half_time)
from test_cache import rows
from test_conditional import NOW,MARKER,NEW_MARKER,raw_fixture

CHECKED="2026-12-25T10:00:00Z"
CLOCK=datetime.fromisoformat(CHECKED.replace("Z","+00:00"))

def raw(rows):return json.dumps(rows,separators=(",",":"),ensure_ascii=False).encode()

def football_fixture():
    r=rows()
    r[0].update(matchDateTimeUTC="2026-12-24T18:00:00Z",matchIsFinished=True,
                matchResults=[dict(resultTypeID=2,pointsTeam1=1,pointsTeam2=1),
                              dict(resultTypeID=1,pointsTeam1=1,pointsTeam2=0)],
                location=dict(locationID=1,locationStadium="Test Stadium",locationCity="Test City",
                              imageUrl="https://example.invalid/art"),
                goals=[dict(goalID=2,matchMinute=90,goalGetterName="Test Second",scoreTeam1=1,scoreTeam2=1,
                            scoringTeamId=r[0]["team2"]["teamId"],isPenalty=False,isOwnGoal=True,isOvertime=False),
                       dict(goalID=1,matchMinute=45,goalGetterName="Test First",scoreTeam1=1,scoreTeam2=0,
                            isPenalty=True,isOwnGoal=False,isOvertime=False,comment="not retained")])
    r[1]["location"]=dict(locationStadium="Future Stadium",locationCity=None)
    return r

def normalized(r):
    b=raw(r)
    return normalize_details(b,normalize_bl1(b,2026,CHECKED))

class MatchDetails(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        self.file=self.root/FILENAME
    def tearDown(self):
        self.temp.cleanup()
    def test_exact_identity_complete_goals_order_half_time_venue_and_no_artwork(self):
        r=football_fixture(); comp=normalized(r)
        self.assertEqual(len(comp["matches"]),2)
        row=comp["matches"][0]
        self.assertEqual(row["id"],r[0]["matchID"])
        self.assertEqual(row["venue"],dict(stadium="Test Stadium",city="Test City"))
        self.assertEqual(row["halfTimeScore"],[1,0])
        self.assertEqual(row["reportedFinalScore"],[1,1])
        self.assertEqual([x["goalId"] for x in row["goals"]],[1,2])
        self.assertEqual([x["minute"] for x in row["goals"]],[45,90])
        self.assertEqual(row["goals"][1]["scoringTeamId"],row["team2Id"])
        self.assertTrue(row["goals"][1]["ownGoal"])
        self.assertTrue(row["goals"][0]["penalty"])
        serialized=serialize({"bl1":comp},CLOCK)
        self.assertNotIn(b"Icon",serialized);self.assertNotIn(b"example.invalid",serialized)
        self.assertNotIn(b"comment",serialized);self.assertNotIn(b'"live"',serialized)
        stats=update_details(self.file,[comp],CLOCK)
        self.assertEqual(stats["bl1"],dict(fixtures=2,venue=2,halfTime=1,scorerChain=1))
        self.assertEqual(load_details(self.file,CLOCK)["bl1"],comp)
    def test_half_time_explicit_kind_overrides_numeric_id(self):
        r=football_fixture()
        r[0]["matchResults"]=[
            dict(resultTypeID=2,resultTypeKind="After90Minutes",pointsTeam1=1,pointsTeam2=1),
            dict(resultTypeID=1,resultTypeKind="AfterExtraTime",pointsTeam1=0,pointsTeam2=0),
            dict(resultTypeID=9,resultTypeKind="HalfTime",pointsTeam1=1,pointsTeam2=0)]
        b=raw(r)
        canonical=normalize_bl1(b,2026,CHECKED)
        self.assertEqual(canonical["matches"][0]["finalScore"],[1,1])
        row=normalize_details(b,canonical)["matches"][0]
        self.assertEqual(row["halfTimeScore"],[1,0])
        self.assertEqual(read_half_time([dict(resultTypeID=2,resultTypeKind="HalfTime",
                                             pointsTeam1=0,pointsTeam2=0)],"dfb"),[0,0])

    def test_half_time_unknown_mixed_and_conflicting_kinds_fail_closed(self):
        def result(id,value,kind=None,put_kind=True):
            r=dict(resultTypeID=id,pointsTeam1=value[0],pointsTeam2=value[1])
            if put_kind:r["resultTypeKind"]=kind
            return r
        for rows_ in (
            [result(1,[1,0],"Unknown")],
            [result(1,[1,0],None)],
            [result(1,[1,0],"After90Minutes")],
            [result(1,[1,0],"halftime")],
            [result(1,[1,0],put_kind=False),result(2,[1,1],"After90Minutes")],
            [result(1,[1,0],"HalfTime"),result(8,[0,0],"HalfTime")],
            [result(1,[1,0],"HalfTime"),result(8,[True,0],"HalfTime")],
            [result(1,[1,0],"HalfTime"),None],
        ):
            self.assertIsNone(read_half_time(rows_,"bl1"))
        r=football_fixture()
        r[0]["matchResults"][1]["resultTypeKind"]="Unknown"
        row=normalized(r)["matches"][0]
        self.assertNotIn("halfTimeScore",row)
        self.assertIn("goals",row) # independent optional evidence remains

    def test_legacy_half_time_allowlist_and_exact_kind_for_cup(self):
        old=[dict(resultTypeID=1,pointsTeam1=0,pointsTeam2=0),
             dict(resultTypeID=2,pointsTeam1=1,pointsTeam2=0)]
        for cid in ("bl1","bl2","bl3","pl"):
            self.assertEqual(read_half_time(old,cid),[0,0])
        for cid in ("dfb","ucl","uel2026","uecl2026","del","CHL","PDCDWM"):
            self.assertIsNone(read_half_time(old,cid))
        known=[dict(resultTypeID=99,resultTypeKind="HalfTime",pointsTeam1=0,pointsTeam2=1)]
        for cid in ("dfb","ucl","uel2026","uecl2026"):
            self.assertEqual(read_half_time(known,cid),[0,1])
        for cid in ("del","CHL","PDCDWM"):
            self.assertIsNone(read_half_time(known,cid))

    def test_bad_optional_fields_dont_break_valid_fixtures_or_each_other(self):
        for mut in (
                lambda r:r[0]["goals"].pop(),
                lambda r:r[0]["goals"][0].update(scoreTeam1=4),
                lambda r:r[0]["goals"][0].update(scoringTeamId=999),
                lambda r:r[0]["goals"][0].update(goalGetterName="https://example.invalid"),
                lambda r:r[0]["goals"][0].update(matchMinute=None),
                lambda r:r[0]["goals"][0].update(goalID=1),
                lambda r:r[0]["goals"][0].update(isOwnGoal="false")):
            r=football_fixture();mut(r);result=normalized(r)
            row=result["matches"][0];self.assertNotIn("goals",row)
            self.assertEqual(row["halfTimeScore"],[1,0])
            self.assertIn("venue",row)
        r=football_fixture()
        r[0]["matchResults"].append(dict(resultTypeID=1,pointsTeam1=2,pointsTeam2=1))
        r[0]["location"]=dict(locationStadium="https://example.invalid",locationCity="<script>")
        row=normalized(r)["matches"][0]
        self.assertNotIn("halfTimeScore",row);self.assertNotIn("venue",row)
        self.assertIn("goals",row)
    def test_unfinished_and_future_never_expose_goals_or_score(self):
        r=football_fixture();r[0]["matchIsFinished"]=False
        row=normalized(r)["matches"][0]
        self.assertEqual(set(row),{"id","kickoffUtc","team1Id","team2Id","venue"})
        r=football_fixture();r[0]["matchDateTimeUTC"]="2027-01-08T19:30:00Z"
        row=normalized(r)["matches"][0]
        self.assertNotIn("goals",row);self.assertNotIn("halfTimeScore",row)
    def test_wrong_canonical_join_rejected_and_complete_empty_observation_replaces(self):
        r=football_fixture();b=raw(r);canonical=normalize_bl1(b,2026,CHECKED)
        canonical["matches"][0]["team1Id"]=999
        with self.assertRaises(ValueError):normalize_details(b,canonical)
        self.assertTrue(normalized(r)["matches"])
        update_details(self.file,[normalized(r)],CLOCK)
        only_schedule=normalized(rows())
        self.assertFalse(only_schedule["matches"])
        update_details(self.file,[only_schedule],CLOCK)
        self.assertEqual(load_details(self.file,CLOCK)["bl1"]["matches"],[])
    def test_invalid_prior_and_rollback_preserve_previous_bytes(self):
        comp=normalized(football_fixture())
        update_details(self.file,[comp],CLOCK)
        original=self.file.read_bytes()
        bad=copy.deepcopy(comp);bad["fetchedAtUtc"]="2026-12-25T09:00:00Z"
        with self.assertRaises(ValueError):update_details(self.file,[bad],CLOCK)
        self.assertEqual(original,self.file.read_bytes())
        self.file.write_bytes(b'{"schema":"forged"}')
        with self.assertRaises(ValueError):update_details(self.file,[comp],CLOCK)
        self.assertEqual(self.file.read_bytes(),b'{"schema":"forged"}')
    def test_bl1_entrypoint_single_full_fetch_details_failure_not_core_failure(self):
        calls=[]
        output=self.root/"bl1.json"
        def fetch(cid,season):
            calls.append((cid,season))
            return raw(football_fixture())
        update_bl1(output,self.file,fetch,CLOCK)
        self.assertEqual(calls,[("bl1",2026)])
        self.assertIn("goals",load_details(self.file,CLOCK)["bl1"]["matches"][0])
        self.assertNotIn("goals",output.read_text())
        self.file.write_bytes(b'{"schema":"forged"}')
        update_bl1(output,self.file,fetch,CLOCK+timedelta(hours=1))
        self.assertEqual(len(calls),2)
        self.assertEqual(json.loads(output.read_text())["fetchedAtUtc"],"2026-12-25T11:00:00Z")
        self.assertEqual(self.file.read_bytes(),b'{"schema":"forged"}')
    def test_v3_entrypoint_no_added_requests_marker_no_restamp_pending_and_valid_refresh(self):
        out=self.root/"data.json"; state=self.root/"poll-state.json";calls=[]
        def fixture(changed=None):
            r=json.loads(raw_fixture(change=changed));r[0]["location"]=dict(locationStadium="Test Ground")
            return raw(r)
        def run(when,value):
            before=len(calls)
            def fetch(cid,season,group=None):
                calls.append((cid,season,group))
                if cid!="bl2":raise ValueError("only one synthetic league supported")
                if isinstance(value,Exception):raise value
                return value() if callable(value) else value
            report=update(out,state,fetch,when,pause=lambda:None,details_path=self.file)
            recent=calls[before:]
            self.assertEqual(len(recent),len({x[0] for x in recent}))
            return report
        r=run(NOW,fixture)
        self.assertEqual(r["downloaded"],["bl2"])
        original=self.file.read_bytes()
        self.assertEqual(load_details(self.file,NOW)["bl2"]["matches"][0]["venue"],{"stadium":"Test Ground"})
        r=run(NOW+timedelta(hours=12),NEW_MARKER)
        self.assertTrue(r["pending"])
        self.assertEqual(self.file.read_bytes(),original)
        comp=load_existing(out,NOW+timedelta(hours=12))["bl2"]
        gid=r["pending"][0][1]
        self.assertTrue(next(g for g in comp["groupVerification"] if g["groupId"]==gid)["needsRefresh"])
        r=run(NOW+timedelta(hours=24),lambda:fixture(gid))
        self.assertEqual(r["downloaded"],["bl2"])
        self.assertNotEqual(self.file.read_bytes(),original)
        next_bytes=self.file.read_bytes()
        r=run(NOW+timedelta(hours=36),UpstreamBackoff(429))
        self.assertTrue(r["backoff"]);self.assertEqual(self.file.read_bytes(),next_bytes)
    def test_v3_malformed_sidecar_does_not_block_core(self):
        out=self.root/"data.json";state=self.root/"poll.json"
        self.file.write_bytes(b'{"schema":"forged"}')
        def fetch(cid,season,group):
            if cid!="bl2":raise ValueError("synthetic")
            return raw_fixture()
        r=update(out,state,fetch,NOW,pause=lambda:None,details_path=self.file)
        self.assertEqual(r["downloaded"],["bl2"])
        self.assertEqual(r["details_failed"],[("sidecar","ValueError")])
        self.assertTrue(out.exists())
        self.assertEqual(self.file.read_bytes(),b'{"schema":"forged"}')
    def test_bundle_caps_with_worst_case_valid_rows(self):
        # 6 football leagues x 96 rows x 24 complete goal records; enforce
        # bundle limit while preserving all source identity metadata.
        comps={}
        for cid in ("bl1","bl2","bl3","pl","ucl","dfb"):
            c=dict(league=cid,season=2026,fetchedAtUtc=CHECKED,matches=[])
            for j in range(MAX_PER_LEAGUE):
                row=dict(id=j+1,team1Id=1,team2Id=2,kickoffUtc="2026-12-24T18:00:00Z",
                         reportedFinalScore=[MAX_GOALS,0],
                         goals=[dict(goalId=i,minute=i,scorer="A"*100,
                                     scoringTeamId=1,score=[i,0],penalty=False,ownGoal=False,overtime=False)
                                for i in range(1,MAX_GOALS+1)])
                c["matches"].append(row)
            comps[cid]=c
        payload=serialize(comps,CLOCK)
        self.assertLessEqual(len(payload),MAX_BYTES)
        self.file.write_bytes(payload)
        validated=load_details(self.file,CLOCK)
        self.assertEqual(set(validated),set(comps))
        self.assertLess(sum(len(c["matches"]) for c in validated.values()),6*MAX_PER_LEAGUE)

if __name__=="__main__":unittest.main()
