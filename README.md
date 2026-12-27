# MKinho Sports Data

A bounded public open-data cache of the German Bundesliga (men's first division) and additional verified competitions, independent of the MKinho Player application. Snapshots are maintained centrally twice per day from OpenLigaDB. This community-sourced data is not a real-time scores service. A finished score is a reported result; an unfinished past match is unknown, never automatically live.

## Data

`data/bundesliga.json` contains the complete currently validated Bundesliga season, at most 306 fixtures, UTC kickoff times, team names and IDs, source, license and timestamp. The last successful snapshot is retained if refresh or validation fails. Consumers should check `fetchedAtUtc` and independently limit their displayed date range. No IPTV data, application code, credentials, logos or personal data are included.

**Additional competitions:** `data/competitions-v3.json` contains bounded validated fixtures from ten separately audited OpenLigaDB competition identities (2. Bundesliga, 3. Liga, UEFA Champions League, DEL, Champions Hockey League, Premier League, DFB-Pokal, Europa League, Conference League, PDC World Darts Championship). It is not a comprehensive global schedule or live score feed. The protocol is group-aware: `fetchedAtUtc` records the last validated full retrieval, and each `groupVerification` timestamp independently records an actual successful observation. `needsRefresh` flags a known change awaiting verification. A group poll never restamps unrelated groups. Consumers should not treat stale/changed results or fixture status as current. Last-known future schedules may be shown with an explicit unconfirmed label. The initial data were validated from actual source reads on 25 December 2026; per-league timestamps record acquisition, not publication time. The polling state prevents duplicate requests in the same slot. A source may be incomplete or unavailable at season change. No additional polling schedule or live service is created.

## Attribution and licensing

Data source: [OpenLigaDB](https://www.openligadb.de/) ([API terms](https://openligadb.de/nutzungsbedingungen), [data license](https://openligadb.de/lizenz)). The derived database is available under the [Open Data Commons Open Database License (ODbL) v1.0](https://opendatacommons.org/licenses/odbl/1-0/). See [LICENSE-DATA.md](LICENSE-DATA.md). Names are factual identifiers; no trademark or logo rights are granted. No affiliation or endorsement is implied.

Please use the cached file responsibly with local caching, backoff and low request rates. Do not have individual clients poll OpenLigaDB.


### Optional match details (independent sidecar)

`data/match-details-v1.json` is an optional bounded ODbL supplement generated only from **already validated full league responses** on the existing schedule. It does not cause any extra upstream API requests, doesn't change v1/v3 schemas and is not required for normal fixture display. It may be absent until the first ordinary valid full response, and some competitions may lack details until their next legitimate full refresh. Actual optional-field coverage is measured in each ordinary workflow run; the source's schema is not proof of data completeness.

The producer includes only nonempty, plain-text stadium/city information directly reported for a fixture; football half-time results with a unique consistent exact `resultTypeKind: HalfTime` (legacy numeric type 1 only when every result lacks a kind, and only for the audited regular round-robin leagues bl1, bl2, bl3 and pl), and complete football goal sequences that reach the canonical reported score with unambiguous cumulative one-goal increments and scorer names/minutes. Optional invalid/missing fields are omitted independently. No unfinished game receives score-like details. Ice hockey and darts do not inherit football half-time or goal semantics. Names and minutes are reported by the community, not an independently verified real-time result. No participant image URLs, artwork, free-form comments, inferred venues, live status, standings, or extra network queries are included. A separate league table/goalgetters endpoint is not queried by this producer.

**Consumer contract:**

- The root keys are `schema: "mkinho-sports-odbl/match-details-v1"`, `source: "OpenLigaDB"`, `sourceUrl: "https://openligadb.de/"`, `license: "ODbL-1.0"`, `licenseUrl: "https://opendatacommons.org/licenses/odbl/1-0/"` and `competitions`. The latter contains at most eleven entries with exact keys `league`, `season`, `fetchedAtUtc` and `matches`.
- At most 96 rows per competition, total UTF-8 bytes at most 512 KiB. Rows come from 14 days before through 30 days after the actual full observation; nearer fixtures take priority if the bound is reached. The producer removes very old observations on subsequent updates. Unknown/synthetic examples are never committed as production data.
- Row identity keys are `id`, `kickoffUtc`, `team1Id`, `team2Id`. Optional keys are `venue` (nonempty object with `stadium` and/or `city`), `reportedFinalScore`, `halfTimeScore`, `goals`. The reported final score exists **only when at least one score detail exists**, to bind those details to the canonical fixture score; it is not an authoritative new score.
- Goal objects have exactly `goalId`, `minute` (integer 1–160), `scorer`, `scoringTeamId` (team credited by cumulative score), `score` (2 nonnegative integers), `penalty`, `ownGoal`, `overtime` (each boolean or null if not reported). At most 24 goals per row. An incomplete, unsupported or conflicting sequence is omitted in its entirety, not guessed. Own goals are credited to the team whose score increased, not assumed to be the scorer's club.
- Independently validate the bounded JSON/schema/attribution, then join by exact league/season and canonical full `fetchedAtUtc`, and exact fixture ID, kickoff and ordered team IDs. Score details additionally require canonical `status == "reported_finished"` and exact equality to canonical `finalScore`. For v3 require the matching canonical group to exist, have no `needsRefresh` flag and have a fresh actual `verifiedAtUtc` (e.g. at most 48 h); for v1 apply the normal full snapshot freshness bound. Reject future observation timestamps except the existing ten-minute clock-skew allowance. Do not copy/advance sidecar `fetchedAtUtc` from later group-only checks. A failed sidecar fetch/write, stale or mismatched sidecar, pending group, or absent row never impairs normal fixtures, EPG-only events or playback.
- Label optional data as reported information with actual observation time, never as a confirmed live result. No score details or sidecar venue can independently establish that an EPG broadcast is live; do not infer playback channels from the sidecar. Prefer loading only when Sports is in use, and never during playback.

Illustrative synthetic row (not an actual fixture or production data):

```json
{"id":123,"kickoffUtc":"2026-12-24T18:00:00Z","team1Id":1,"team2Id":2,"venue":{"stadium":"Test Ground","city":"Test City"},"reportedFinalScore":[1,0],"halfTimeScore":[1,0],"goals":[{"goalId":456,"minute":42,"scorer":"Test Player","scoringTeamId":1,"score":[1,0],"penalty":false,"ownGoal":false,"overtime":false}]}
```

Source reference: [OpenLigaDB API schema](https://api.openligadb.de/swagger/v1/swagger.json) and [Samples documentation](https://github.com/OpenLigaDB/OpenLigaDB-Samples). OpenLigaDB's API terms permit sparing central conditional requests; their data license explicitly excludes externally hosted graphics and trademarks. No theme/logo change or extra provider access is needed for these optional factual fields.

The [August 2026 provider announcement](https://github.com/OpenLigaDB/OpenLigaDB-Samples/discussions/136) documents that numeric result IDs may have different meanings than their new semantic kind. Optional half-time extraction follows the explicit kind and declines ambiguous/Unknown-only or conflicting candidates. Canonical v1/v3 fixture/score rules and the refresh schedule are unchanged.
