# MKinho Sports Data

A small public open-data cache of the German Bundesliga (men's first division), independent of the MKinho Player application. The snapshot is generated centrally twice per day from OpenLigaDB. This community-sourced data is not a real-time scores service. A finished score is a reported result; an unfinished past match is unknown, never automatically live.

## Data

`data/bundesliga.json` contains the complete currently validated Bundesliga season, at most 306 fixtures, UTC kickoff times, team names and IDs, source, license and timestamp. The last successful snapshot is retained if refresh or validation fails. Consumers should check `fetchedAtUtc` and independently limit their displayed date range. No IPTV data, application code, credentials, logos or personal data are included.

## Attribution and licensing

Data source: [OpenLigaDB](https://www.openligadb.de/) ([API terms](https://openligadb.de/nutzungsbedingungen), [data license](https://openligadb.de/lizenz)). The derived database is available under the [Open Data Commons Open Database License (ODbL) v1.0](https://opendatacommons.org/licenses/odbl/1-0/). See [LICENSE-DATA.md](LICENSE-DATA.md). Names are factual identifiers; no trademark or logo rights are granted. No affiliation or endorsement is implied.

Please use the cached file responsibly with local caching, backoff and low request rates. Do not have individual clients poll OpenLigaDB.
