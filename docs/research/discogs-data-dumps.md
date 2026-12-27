# Discogs data dumps: local search instead of the API

Research date: 2026-11-28. All "accessed" dates below are 2026-11-28 unless noted.

Each section separates **Verified** (read from a primary source, linked) from **Estimate** (my arithmetic, with the inputs shown). Where a primary source could not be read, the section says so.

## TL;DR

- Discogs publishes a monthly dump dated the 1st of each month. The latest is `discogs_20261101_*`, uploaded 2026-11-01. It is gzipped XML in four files plus a checksum: releases 10.6 GB, masters 605.0 MB, artists 477.6 MB, labels 87.5 MB ([data.discogs.com](https://data.discogs.com/?prefix=data/2026/)).
- The dumps are CC0 ([data.discogs.com](https://data.discogs.com/)) and **contain no images or image URLs**. I checked a 30 MB sample of each file and found no `<image>` elements. Cover art still has to come from the API, which classes images as "Restricted Data".
- Our search uses `type=master`, so masters plus artists covers it. That import is an estimated 2-4 GB in Postgres, including pg_trgm GIN indexes. The search columns of all releases come to an estimated 10-15 GB. A full normalized releases import is an estimated 40-70 GB.
- Hosting cost is small for scenario (a). Supabase Pro is $25/mo and covers it with its 8 GB included disk, though Small compute (about $30/mo total) is the safer size. Cloud SQL db-g1-small plus 10 GiB SSD is about $27/mo. Scenario (b) is about $32-77/mo on Supabase and $53/mo or more on Cloud SQL. Supabase Free (500 MB) cannot hold either. BigQuery is a poor fit for interactive type-ahead search.
- The import has to run on a VM or locally, not on Vercel. The releases file is about 66 GB of XML once uncompressed (estimate). discogs-xml2db, which is maintained, reports 50 min (C#) to 3 h 12 min (Python) for the releases file.

## 1. Cadence and staleness

**Verified** ([data.discogs.com 2026 listing](https://data.discogs.com/?prefix=data/2026/), [2025 listing](https://data.discogs.com/?prefix=data/2025/), accessed 2026-11-28):

- The landing page says "Here you will find monthly dumps of Discogs Release, Artist, Label, and Master Release data" ([data.discogs.com](https://data.discogs.com/)).
- Files are named `discogs_YYYYMM01_<type>.xml.gz`, so every dump is dated the 1st of the month.
- Upload times for 2026. Most files land on the 1st: labels around 08:40-09:00, masters around 10:30-11:30, artists around 13:00-16:30, and releases plus the CHECKSUM around 17:00-19:50 (listing timestamps, timezone not stated). There are two exceptions. The `20260101` set was uploaded 2026-01-15. The `20260801` artists file and CHECKSUM are stamped 2026-08-02.
- Every 2025 file has a last-modified date of 2026-01-15, so the bucket was rewritten on that day and older timestamps do not show the original publish dates. The `20251001` folder has a CHECKSUM but **no releases file**, so a month can be missing.
- Most recent dumps (CHECKSUM upload time, releases size):

  | Dump | Uploaded | releases.xml.gz |
  |---|---|---|
  | 20261101 | 2026-11-01 16:59 | 10.6 GB |
  | 20261001 | 2026-10-01 19:36 | 10.5 GB |
  | 20260901 | 2026-09-01 19:31 | 10.5 GB |
  | 20260801 | 2026-08-02 16:03 | 10.4 GB |
  | 20260701 | 2026-07-01 19:17 | 10.4 GB |
  | 20260601 | 2026-06-01 19:48 | 10.3 GB |

**Not verifiable from a primary source:** the exact snapshot time. Discogs does not document when the export query runs. Because the files are uploaded on the dated day, the snapshot is probably taken on or just before the 1st.

**Estimate:** the local copy is 0-31 days stale, plus however long we take to download and import it, typically 1-2 days. Releases grow about 0.1 GB compressed per month (20260601 to 20261101: 10.3 to 10.6 GB). At the release density measured in section 2, that is roughly 150k-200k new or changed releases per month that the dump will not have yet.

## 2. File sizes, record counts, format, schema

**Verified: compressed sizes of `20261101`** ([listing](https://data.discogs.com/?prefix=data/2026/)):

| File | Size (listing) | Bytes |
|---|---|---|
| discogs_20261101_releases.xml.gz | 10.6 GB | ≈ 11.4 × 10⁹ (converted) |
| discogs_20261101_masters.xml.gz | 605.0 MB | ≈ 634 × 10⁶ (converted) |
| discogs_20261101_artists.xml.gz | 477.6 MB | ≈ 501 × 10⁶ (converted) |
| discogs_20261101_labels.xml.gz | 87.5 MB | 91,699,369 (measured) |
| discogs_20261101_CHECKSUM.txt | 388 B | SHA-256 per file |

The listing's "MB" and "GB" are binary units. The labels file streamed to 91,699,369 bytes, which is 87.45 MiB, and the listing shows "87.5 MB". The other byte figures are converted on that basis.

The CHECKSUM file has SHA-256 hashes, for example `1d9781c7...d6f01f  discogs_20261101_releases.xml.gz`. discogs-xml2db documents checking them with `sha256sum -c discogs_*_CHECKSUM.txt` ([README](https://github.com/philipmat/discogs-xml2db)).

**Verified: format.** The landing page says "The data is in XML format and formatted according to the API spec" ([data.discogs.com](https://data.discogs.com/)). The files are gzip-compressed XML with a single root (`<releases>`, `<masters>`, `<artists>`, `<labels>`), roughly one record per line, and ordered by id. A streaming parser such as `iterparse` can read them straight from the gzip stream. Observed by downloading the files.

**Uncompressed size and record counts.** Discogs does not publish either figure for the dumps. I streamed each file through `gzip -dc | grep -o '<tag' | wc -l`. The download from data.discogs.com ran at about 80 KB/s per stream, so only the labels file finished. The rest are extrapolated from the prefix that did download.

| File | Uncompressed XML | Records | Basis |
|---|---|---|---|
| labels | 449,602,270 B (4.9x) | 2,436,770 | **Measured**, whole file |
| releases | **≈ 66 GB** (5.83x) | **≈ 19.5 M** | Estimate: the first 215,040,000 compressed bytes held 1,253,441,536 B of XML and 320,755 releases. Scaling by bytes gives about 17 M, a lower bound because early records are denser. The API live total is 19.65 M |
| masters | **≈ 3.4 GB** (5.4x) | **≈ 2.2-2.6 M** | Estimate: a partial stream produced 2,018,967,552 B of XML with 1,394,697 masters, about 59% of the estimated 3.4 GB. The 5.4x ratio comes from a 30 MB prefix. For comparison, discogs-xml2db's README (not a Discogs source) reports 2,589,349 masters for the 20200901 dump |
| artists | **≈ 1.8 GB** (3.5x) | **≈ 10.3 M** | The ratio comes from a 30 MB prefix (208,806 artists). The count is the API live total |

The API root reports live totals today of `"releases":19648509,"artists":10357726,"labels":2460325`, with no masters figure ([api.discogs.com](https://api.discogs.com/)). The dump's 2,436,770 labels are 23,555 fewer than the live 2,460,325, roughly four weeks of growth. That is a direct measure of how stale the dump is. Download speed varied a lot. One early single stream ran at more than 2 MB/s, which would bring the 11.4 GB releases file down in about 1.5 h. Four parallel streams fell to about 80 KB/s each. Plan the ingest host's bandwidth and time accordingly.

**Verified: schema elements relevant to search** (read from the sampled records):

- `<master id>`: `main_release`, `artists/artist/{id,name,anv,join}`, `genres/genre`, `styles/style`, `year`, `title`, `data_quality`, `videos`. There is **no format element**, so "album only" filtering needs the main release's `formats`.
- `<release id status>`: `artists/artist/{id,name,anv,join}`, `title`, `labels/label@{name,catno,id}`, `extraartists`, `formats/format@{name,qty}/descriptions/description` (for example `Album`, `LP`), `genres`, `styles`, `country`, `released` (date string, may be partial such as `1999-03-00`), `notes`, `data_quality`, `master_id@is_main_release`, `tracklist/track/{position,title,duration}`, `identifiers` (barcode and matrix), `videos`, `companies`.
- `<artist>`: `id`, `name`, `realname`, `profile`, `data_quality`, `urls`, `namevariations/name`, `aliases/name@id`, `members/name@id`, `groups`.
- `<label>`: `id`, `name`, `contactinfo`, `profile`, `urls`, `sublabels`, `parentLabel`.

**Estimate: average field lengths** (30 MB samples, early ids, which may not represent the whole file): release title 17 bytes, first release artist name 11 bytes, master title 18 bytes, artist name 11 bytes. In the releases sample, text is 35% of the bytes and markup is 65%.

## 3. Images

**Verified:**

- The dumps contain no image data. Across samples of 46,777 releases, 66,556 masters and 208,806 artists there are zero `<image` elements. The handful of `i.discogs.com` strings appear inside free-text notes. Observed from the `20261101` files.
- The API does return image URLs. `GET https://api.discogs.com/releases/1` (unauthenticated) returned an `images[]` array whose entries carry `type` (`primary`/`secondary`), `uri`, `uri150`, `width` and `height`, plus a `thumb` URL, all on `i.discogs.com`. The response had the header `x-discogs-ratelimit: 25` ([api.discogs.com/releases/1](https://api.discogs.com/releases/1)). This is what our `music/services.py` reads into `cover_image`.

**Could not read directly:** [discogs.com/developers](https://www.discogs.com/developers) and the [API Terms of Use](https://support.discogs.com/hc/en-us/articles/360009334593-API-Terms-of-Use) both returned HTTP 403 to automated fetches. The points below come from the search engine's index of those two pages, not from a direct read, so confirm them in a browser before relying on them:

- Developer docs: requests are throttled by source IP to 60/min authenticated and 25/min unauthenticated, measured as a moving average over a 60-second window. Image requests require authentication and are rate limited. Unauthenticated requests do not receive image URLs. The `x-discogs-ratelimit: 25` header above matches the unauthenticated figure.
- API Terms: user-posted images are "Restricted Data". The Restricted Data license is limited, personal, non-transferable and revocable. It prohibits commercial use and transfer to third parties.
- No primary source gives a numeric rate limit for `i.discogs.com` image fetches. Forum posts suggest 20-30/min, but those are not primary sources.

## 4. License, combining data, caching

**Verified:** the dumps are "made available under the CC0 No Rights Reserved license" ([data.discogs.com](https://data.discogs.com/)). CC0 places no restrictions on storing, combining or displaying the data.

**From the indexed text of the [API Terms of Use](https://support.discogs.com/hc/en-us/articles/360009334593-API-Terms-of-Use)** (page returned 403; confirm in a browser):

- API content is split into "CC0 Data" (release titles, notes, dates, formats, track listings, identifiers, credits, artist and label data) and "Restricted Data" (user data, marketplace data such as prices, and user images).
- Display and caching: "You may not display in any format or to any audience the Content if it is more than six (6) hours older than the information on Our online properties", and "You may not cache or store the Content longer than is necessary to provide a service to Your application's users."
- Commercial use of the API "is generally permitted, but may not be permitted, if, in Our sole discretion we determine the commercial use is prohibited."

**Open question (no primary answer):** the terms do not say whether the 6-hour rule applies to CC0 Data that we also get from the dump. My reading is that metadata from the dump is governed by CC0 alone. Anything we fetch from the API, and especially image URLs, falls under the API terms. Storing `cover_url` permanently on `Album` rows, as we do today, is the part most exposed to the 6-hour and "no longer than necessary" clauses.

## 5. Hosting cost

### 5.1 Postgres size (all estimates)

Inputs: the record counts in section 2, the API totals, and the average field lengths from the samples. Assumptions: a Postgres heap tuple costs about 28 bytes of overhead (23-byte header plus line pointer), a btree entry on an int costs about 20 bytes, and a pg_trgm GIN index costs about 3-4 bytes per trigram occurrence (one string of length L has about L+2 trigrams).

**(a) masters + artists, search columns only.** Tables are `master(id, main_release_id, title, year, genres[], styles[], artist_display, format_album bool)` and `artist(id, name)`, plus `master_artist(master_id, artist_id)`.

- masters: M ≈ 2.4 M rows × about 160 B ≈ 0.38 GB
- master_artist: about 1.2 × M = 2.9 M rows × 40 B ≈ 0.12 GB
- artists: 10.4 M × about 55 B (28 overhead + 4 id + 12 name + padding) ≈ 0.57 GB
- btree PKs and FKs: about (2.4 M + 10.4 M + 2.9 M) × 20 B ≈ 0.31 GB
- trgm GIN on `master.title || ' ' || artist_display` (about 30 chars, so 32 trigrams): 2.4 M × 32 × 3.5 B ≈ 0.27 GB
- trgm GIN on `artist.name` (11 chars, so 13 trigrams): 10.4 M × 13 × 3.5 B ≈ 0.47 GB
- **Total ≈ 2.1 GB. Plan for 2-4 GB with bloat and fillfactor.** If the artist table is dropped and only `artist_display` on masters is searched, the total is about 1 GB.

**(b) all releases, search columns only.** The table is `release(id, master_id, title, artist_display, year, country, formats[], genres[], styles[], label, catno)` at about 220 B per row.

- heap: 19.6 M × 220 B ≈ 4.3 GB
- release_artist: 19.6 M × 1.3 × 40 B ≈ 1.0 GB
- btree indexes (PK, master_id, year, release_artist): about 19.6 M × 4 × 20 B ≈ 1.6 GB
- trgm GIN on title plus artist (about 30 chars): 19.6 M × 32 × 3.5 B ≈ 2.2 GB
- (a) on top: about 2.5 GB
- **Total ≈ 11.6 GB. Plan for 10-15 GB.**

**(b') full normalized releases** (every element: tracklists, credits, identifiers, companies, videos), which is the discogs-xml2db PostgreSQL schema. Text content of the releases XML ≈ 35% × 66 GB ≈ 23 GB. Normalized rows add tuple overhead and the FK and other indexes add more, so expect about 1.7-3x the text: **roughly 40-70 GB**. A product search does not need this.

Re-imports need headroom. Loading into a new table and swapping it in temporarily doubles the footprint.

### 5.2 Supabase

**Verified** ([supabase.com/pricing](https://supabase.com/pricing), [compute and disk](https://supabase.com/docs/guides/platform/compute-and-disk), [database size](https://supabase.com/docs/guides/platform/database-size), accessed 2026-11-28):

| Plan | Price | Included DB | Disk overage | Egress | Notes |
|---|---|---|---|---|---|
| Free | $0 | 500 MB database size per project | n/a | 5 GB | Paused after 1 week of inactivity, 2 active projects. Fixed 2 GB disk, read-only at 95% disk usage |
| Pro | from $25/mo | 8 GB disk per project | $0.125/GB (gp3) | 250 GB, then $0.09/GB | $10/mo compute credits, which cover one Micro |
| Team | from $599/mo | 8 GB disk per project | $0.125/GB | 250 GB, then $0.09/GB | $10/mo compute credits |
| Enterprise | custom | custom | custom | custom | |

Compute (the hourly rate is what is billed):

| Size | $/hr | ~$/mo | CPU | RAM | Max DB size (recommended) |
|---|---|---|---|---|---|
| Micro | 0.01344 | 10 | shared | 1 GB | 10 GB |
| Small | 0.0206 | 15 | shared | 2 GB | 50 GB |
| Medium | 0.0822 | 60 | shared | 4 GB | 100 GB |
| Large | 0.1517 | 110 | 2 dedicated | 8 GB | 200 GB |
| XL | 0.2877 | 210 | 4 dedicated | 16 GB | 500 GB |

Disk on Pro autoscales when usage reaches 90%. It grows 50% at a time, capped at 200 GB per step, at most once every 4 hours and at most 4 times per 24 hours. If usage hits 95% when no expansion is available, the project goes read-only. Disk can grow but cannot shrink. io2 disk costs $0.195/GB.

**Estimate: monthly cost.** Compute credits ($10) are subtracted. Disk is assumed to be provisioned at about 1.5x the data size.

| Scenario | Fits Free? | Pro setup | Cost |
|---|---|---|---|
| (a) 2-4 GB | No (500 MB) | Pro + Micro, disk within 8 GB | **$25/mo** |
| (a), recommended | | Pro + Small (2 GB RAM keeps more of the GIN indexes in cache) | **$30/mo** |
| (b) 10-15 GB, about 20 GB disk | No | Pro + Small, (20-8) × $0.125 = $1.50 | **~$32/mo** |
| (b), recommended | | Pro + Medium (4 GB RAM) | **~$77/mo** |
| (b') 40-70 GB, about 100 GB disk | No | Pro + Large, (100-8) × $0.125 = $11.50 | **~$137/mo** |

Search responses are a few KB each, so the 250 GB of included egress is unlikely to be the limit (estimate). For the initial bulk load, grow the disk by hand first. Otherwise the 4-hour autoscale cooldown can put the project into read-only mode in the middle of the import.

### 5.3 Google Cloud

**Verified: Cloud SQL for PostgreSQL** ([cloud.google.com/sql/pricing](https://cloud.google.com/sql/pricing), accessed 2026-11-28). These are prices for the first region in the page's selector, Iowa (us-central1), Enterprise edition, on-demand:

- Shared-core: db-f1-micro (shared vCPU, 0.6 GiB) costs $0.0105/hr and db-g1-small (1.7 GiB) costs $0.035/hr. "Shared CPU machine types ... are not covered by the Cloud SQL SLA."
- Dedicated: $0.0413 per vCPU-hour and $0.007 per GiB-hour of memory. A 1-year CUD brings these to $0.030975 and $0.00525. HA instances cost double.
- Storage: SSD $0.000232877 per GiB-hour, HDD $0.000123288 per GiB-hour, backups $0.000109589 per GiB-hour.

**Estimate: monthly cost** (730 hours per month):

- SSD: $0.000232877 × 730 = **$0.170/GiB-month**
- db-f1-micro = $7.67/mo. 0.6 GiB of RAM is too small for trigram search over 10 M artists.
- db-g1-small = $25.55/mo
- 1 vCPU / 3.75 GiB dedicated = (0.0413 + 3.75 × 0.007) × 730 = **$49.31/mo**
- 2 vCPU / 7.5 GiB dedicated = (0.0826 + 7.5 × 0.007) × 730 = $98.62/mo

| Scenario | Instance | Storage | Total |
|---|---|---|---|
| (a) | db-g1-small | 10 GiB SSD = $1.70 | **~$27/mo** (no SLA) |
| (b) | 1 vCPU / 3.75 GiB | 25 GiB SSD = $4.25 | **~$54/mo** |
| (b') | 2 vCPU / 7.5 GiB | 100 GiB SSD = $17.00 | **~$116/mo** |

Backups are extra, at about $0.08/GiB-month (estimate: $0.000109589 × 730). I did not check AlloyDB pricing. Its smallest configuration targets larger workloads than this, and I have not verified that from its pricing page.

**Verified: BigQuery** ([cloud.google.com/bigquery/pricing](https://cloud.google.com/bigquery/pricing)): active logical storage is $0.000031507 per GiB-hour (about $0.023/GiB-month), with the first 10 GiB free each month. On-demand queries cost $6.25/TiB, the first 1 TiB per month is free, and there is a minimum of "10 MB data processed per table referenced by the query". You are "charged according to the data processed in the columns you select, even if you set an explicit LIMIT."

**Estimate: why BigQuery doesn't suit type-ahead.** A `LIKE '%query%'` over the title and artist columns of 19.6 M releases scans about 0.6-1 GB per query. That makes the free TiB worth roughly 1,000-1,700 searches a month, after which each search costs about $0.004-0.006. Queries also take seconds rather than milliseconds, and there is no trigram index. BigQuery is fine for analytics over the dump but not as the search backend.

**Verified: Cloud Storage** ([cloud.google.com/storage/pricing](https://cloud.google.com/storage/pricing)): Standard storage in us-central1 is $0.000027397 per GiB-hour, about $0.020/GiB-month. Keeping one month of compressed dumps (about 11.8 GB) costs about $0.24/mo (estimate).

### 5.4 One-off ingest compute

- **Verified:** discogs-xml2db reports parse times of 3:11:42 (Python) and 50:04 (C#) for the 19.4 M-record releases file, and 9:12 and 2:04 for masters ([README](https://github.com/philipmat/discogs-xml2db)).
- **Estimate:** a releases import means downloading 10.6 GB, decompressing to about 66 GB as a stream, then bulk `COPY` and index builds. That takes hours and needs tens of GB of scratch disk if CSV intermediates are written. A masters-and-artists-only import (about 1.1 GB compressed) takes minutes.
- This repo deploys the API to Vercel (`vercel.json`, `@vercel/python`). I did not check Vercel's own documentation because it was outside the allowed source list. Whatever its exact limits, a multi-hour, tens-of-GB job does not fit a request-scoped serverless function. Run the import as a Django management command on a laptop, a small VM, or a container job such as Render (`render.yaml` is already in the repo), pointed at the production database URL.

## 6. Open-source importers

- **[philipmat/discogs-xml2db](https://github.com/philipmat/discogs-xml2db)** (Apache-2.0, 258 stars, not archived). It converts dumps to CSV, then imports into **PostgreSQL, MySQL and SQLite**, with untested MongoDB instructions. It ships `CreateTables.sql`, `CreatePrimaryKeys.sql`, `CreateFKConstraints.sql` and `CreateIndexes.sql` for Postgres. An experimental C# exporter is about 4x faster. **Maintained**: the last push was 2026-09-29 (CI moved to Ubuntu 26.04 and ruff), and the README benchmark table cites the `20260901` artists dump. Accessed through the GitHub API on 2026-11-28.
- Other GitHub repos are small and inactive: [mjb2010/Discogs-dump-parser](https://github.com/mjb2010/Discogs-dump-parser) (last push 2020-04), [tomislijepcevic/discogs-dump2db](https://github.com/tomislijepcevic/discogs-dump2db) (last push 2020-01), [ilyalatt/Discogs.Dump](https://github.com/ilyalatt/Discogs.Dump) (last push 2019-10).
- For our narrow schema, a roughly 100-line `iterparse` management command that streams `masters.xml.gz` and `artists.xml.gz` straight into `COPY` is probably simpler than adopting xml2db's full schema (judgement, not a sourced fact).

## Implications for our design

- **Import `masters` and `artists` only.** Our search already uses `type=master` (`music/views.py`, `music/services.py`). Masters supply title, year, genres, styles, artists and `main_release`. Skip labels. Stream `releases` only if we need "album only" filtering, keeping just `formats` for releases where `is_main_release="true"`, because masters have no format.
- **Storage plan:** scenario (a) is about 2-4 GB (estimate). It fits Supabase Pro at $25-30/mo or Cloud SQL db-g1-small at about $27/mo. If we are already on Supabase, stay there and use Small compute. Don't plan for Free (500 MB). Load each month into a new table, then rename it into place, so allow about 2x headroom.
- **Images still come from the API.** The dump has none. Fetch the cover lazily, for example when an album is opened or rated. Treat it as Restricted Data and confirm in a browser whether the API Terms let us keep storing `cover_url` indefinitely.
- **Releases newer than the dump still come from the API.** That is up to about 31 days of new or changed data. Fall back to `database/search` when the local query returns too few hits, and keep the existing 429 handling.
- **Ingest runs off Vercel,** as a management command on a machine with about 2 GB of scratch space for scenario (a). Verify the SHA-256 against `CHECKSUM.txt`, and fail cleanly if a month's file is missing (as `20251001` releases was).
- **Confirm before shipping:** read the developer docs and the API Terms in a browser. Automated fetches got a 403, so the rate-limit, image and 6-hour-cache points above come from indexed text only.
