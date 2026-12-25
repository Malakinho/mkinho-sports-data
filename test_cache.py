import json
import unittest
from cache import normalize

CHECKED="2026-12-25T10:00:00Z"


def rows():
    return [dict(matchID=i*18+j+1,leagueShortcut="bl1",leagueSeason=2026,
             matchDateTimeUTC="2027-01-08T19:30:00Z",matchIsFinished=False,
             team1={"teamId":i+1,"teamName":f"Team {i}","teamIconUrl":"https://example.invalid/logo"},
             team2={"teamId":j+1,"teamName":f"Team {j}"},
             matchResults=[]) for i in range(18) for j in range(18) if i!=j]


def parse(r):
    return normalize(json.dumps(r).encode(),2026,CHECKED)


class TestCache(unittest.TestCase):
    def test_schedule(self):
        d=parse(rows())
        self.assertEqual(len(d["matches"]),306)
        self.assertEqual(d["license"],"ODbL-1.0")
        self.assertNotIn("example.invalid",json.dumps(d))
        self.assertEqual(d["matches"][0]["status"],"scheduled")

    def test_past_unfinished_not_live(self):
        r=rows()
        r[0]["matchDateTimeUTC"]="2026-12-24T18:00:00Z"
        r[0]["matchResults"]=[dict(resultTypeID=2,pointsTeam1=3,pointsTeam2=1)]
        m=parse(r)["matches"][0]
        self.assertEqual(m["status"],"unknown")
        self.assertIsNone(m["finalScore"])

    def test_reported_final(self):
        r=rows()
        r[0].update(matchDateTimeUTC="2026-12-24T18:00:00Z",matchIsFinished=True,
            matchResults=[dict(resultTypeID=2,pointsTeam1=3,pointsTeam2=1),
                          dict(resultTypeID=1,pointsTeam1=2,pointsTeam2=0)])
        self.assertEqual(parse(r)["matches"][0]["finalScore"],[3,1])
        r[0]["matchResults"].append(dict(resultTypeID=2,pointsTeam1=4,pointsTeam2=1))
        self.assertIsNone(parse(r)["matches"][0]["finalScore"])

    def test_fail_closed(self):
        for mut in (lambda r:r.pop(),lambda r:r.__setitem__(1,r[0]),
                    lambda r:r[0].update(leagueShortcut="other"),
                    lambda r:r[0].update(matchDateTimeUTC="invalid"),
                    lambda r:r[0].update(team1={"teamId":2,"teamName":"Team 1"})):
            r=rows()
            mut(r)
            with self.assertRaises((ValueError, KeyError, TypeError)):
                parse(r)


if __name__=="__main__":
    unittest.main()
