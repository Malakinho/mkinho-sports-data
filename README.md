# MKinho Sports Data

A bounded public open-data cache of the German Bundesliga (men's first division) and additional verified competitions, independent of the MKinho Player application. Snapshots are maintained centrally twice per day from OpenLigaDB. This community-sourced data is not a real-time scores service. A finished score is a reported result; an unfinished past match is unknown, never automatically live.

## Data

`data/bundesliga.json` contains the complete currently validated Bundesliga season, at most 306 fixtures, UTC kickoff times, team names and IDs, source, license and timestamp. The last successful snapshot is retained if refresh or validation fails. Consumers should check `fetchedAtUtc` and independently limit their displayed date range. No IPTV data, application code, credentials, logos or personal data are included.

**Additional competitions:** `data/competitions-v3.json` contains bounded validated fixtures from ten separately audited OpenLigaDB competition identities (2. Bundesliga, 3. Liga, UEFA Champions League, DEL, Champions Hockey League, Premier League, DFB-Pokal, Europa League, Conference League, PDC World Darts Championship). It is not a comprehensive global schedule or live score feed. The protocol is group-aware: `fetchedAtUtc` records the last validated full retrieval, and each `groupVerification` timestamp independently records an actual successful observation. `needsRefresh` flags a known change awaiting verification. A group poll never restamps unrelated groups. Consumers should not treat stale/changed results or fixture status as current. Last-known future schedules may be shown with an explicit unconfirmed label. The initial data were validated from actual source reads on 25 December 2026; per-league timestamps record acquisition, not publication time. The polling state prevents duplicate requests in the same slot. A source may be incomplete or unavailable at season change. No additional polling schedule or live service is created.

## Attribution and licensing

Data source: [OpenLigaDB](https://www.openligadb.de/) ([API terms](https://openligadb.de/nutzungsbedingungen), [data license](https://openligadb.de/lizenz)). The derived database is available under the [Open Data Commons Open Database License (ODbL) v1.0](https://opendatacommons.org/licenses/odbl/1-0/). See [LICENSE-DATA.md](LICENSE-DATA.md). Names are factual identifiers; no trademark or logo rights are granted. No affiliation or endorsement is implied.

Please use the cached file responsibly with local caching, backoff and low request rates. Do not have individual clients poll OpenLigaDB.

