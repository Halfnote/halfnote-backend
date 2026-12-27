# RFC: Add new albums every day

Status: draft
Date: 2026-12-25

## Summary

Add a nightly Render cron job that asks Discogs for the newest albums from this year and saves the ones our catalog doesn't have. It takes about 2 minutes and about 75 API calls a night. The monthly dump import stays.

## Problem

The catalog only gains albums in bulk once a month, so a new album can be missing for about 5 weeks. The app asks Discogs only when our own search finds nothing:

| User does this | Result today |
|---|---|
| Searches the exact title of a new album | Discogs is asked, so the album can appear |
| Searches the artist's name | We find older albums, so Discogs isn't asked. The new album is missing |
| Opens the artist page | Same: the new album is missing |

## Goals

- An album from this year appears in our catalog within about a day of getting a Discogs master.
- A failed or missed night fixes itself.
- Users keep most of the shared Discogs call limit.

## Not included

- Albums without a master. A master groups two or more releases and is created by hand, so most albums with a single version don't have one. **This is the biggest gap that remains.**
- Release-day coverage. Volunteers add albums to Discogs, often after release day.
- Older albums that just got a master. The monthly dump adds them.
- Corrections to albums we already saved.

## Design

```proschi
title "New albums: nightly job and monthly dump"
layout ordered

group discogs "Discogs" {
  direction right
  api  "Discogs API"  [Third Party API] "Search, masters and releases"
  dump "Monthly dump" [Object Storage]  "Full snapshot, gzipped XML"
}

group render "Render cron jobs" [Service Group] {
  direction right
  daily   "add_new_albums" [Python] "New. Every night at 06:00 UTC, about 2 minutes"
  monthly "sync_discogs"   [Python] "Exists. 08:00 UTC on days 1-14, stops once the month is done"
}

group supabase "Supabase Postgres" [Service Group] {
  direction right
  catalog "Album catalog"    [PostgreSQL] "Albums and songs in the discogs schema"
  budget  "API call counter" [PostgreSQL] "Shared by the web app and both jobs"
}

daily   -> api     : newest albums, details
monthly -> api     : cover links
monthly -> dump    : download
daily   -> catalog : add missing albums
monthly -> catalog : add missing albums
render  -> budget  : count calls

usecase "Add new albums" {
  daily  -> api     : x3 GET /database/search
  api   --> daily   : 200 {"results": []}
  daily  -> catalog : SELECT saved album IDs
  alt "New albums found" {
    daily  -> api     : x35 GET /masters/{id}
    api   --> daily   : 200 {"main_release": 1}
    daily  -> api     : x35 GET /releases/{id}
    api   --> daily   : 200 {"tracklist": []}
    daily  -> catalog : x35 INSERT album and songs
  } alt "Nothing new" when "every album is already saved" {
    daily -> catalog : SELECT nothing left to add
  }
}
```

### Steps

1. Read the 3 newest pages of this year's albums, 100 per page:
   `GET /database/search?type=master&format=Album&year=2026&sort=date_added&sort_order=desc&per_page=100&page=1..3`
2. Drop singles, maxi-singles and compilations, using the formats in the search result.
3. Drop albums that are already in the catalog.
4. For each one left, call the existing `album_details(id)`. It calls `/masters/{id}` and `/releases/{main_release_id}`, then saves the album and its songs.

In January, also run the search for last year, because late December albums still get masters then.

### Why 3 pages and no saved position

Three pages cover about 8 days. Reading the same pages every night and skipping saved albums means the job stores no state, and up to a week of missed nights recovers without help. It costs 2 extra calls a night.

### Failures

| Failure | What happens |
|---|---|
| The search fails | The job exits with an error. The next night covers it |
| One album fails | Print its ID and the error to the cron job's Render logs, then continue. Exit with an error at the end, so Render shows the run as failed. The next night tries it again |
| `album_details` returns nothing | Treat it as a failed album. It returns `None` for a missing album and for some errors, so ignoring it would hide failures |
| The job stops while saving | Each album and its songs are saved in one transaction. `save_album` doesn't do this today, so an interrupted save could leave an album without songs that later runs skip |

Failures are not stored in a table. An album that isn't saved stays missing from the catalog, so the next run finds it again for about 8 days. After that, the monthly dump covers it.

The log lines look like this:

```
album 4452665 failed: Discogs timed out
new albums: 34 saved, 1 failed
```

### Call limit

Discogs allows 60 calls a minute and the app stops at 55. The two jobs can't exceed that together, for two reasons:

1. **Their schedules don't overlap.** The nightly job starts at 06:00 UTC and takes about 2 minutes. The dump job starts at 08:00 UTC, and Render stops any run after 12 hours, so it ends by 20:00 UTC. This holds only on the normal dump schedule, `0 8 1-14 * *`, not the temporary hourly one.
2. **They share one limit.** If someone starts a job by hand and they do overlap, both wait with the existing `wait_for_discogs_budget(calls, limit=JOB_CALLS_PER_MINUTE)`. It counts calls from the web app and both jobs, and holds the jobs to about 40 a minute in total.

The nightly job therefore doesn't skip dump days. A skip rule would add code, and an import that got stuck would silently stop new albums from arriving.

## Expected load

| | Per night |
|---|---|
| Search calls | 3 |
| New albums | about 35 |
| Calls for details | about 70 |
| Time at 40 calls a minute | about 2 minutes |

These come from one test search on 2026-12-25. The newest 100 albums from 2026 covered about 3,000 master IDs, and Discogs adds about 1,100 IDs a day. Expect busier and quieter days.

## Keep the monthly dump

The nightly job is for freshness and the dump is for completeness. The dump also adds:

- older albums that just got a master, about 130 a day
- LPs and EPs that don't have the "Album" tag
- anything the nightly job missed

PR #43 makes the dump save only missing albums, so merge it first.

## Evidence that this works

- **The date sort works for masters.** Two test searches on 2026-12-25 returned 200 results, newest first. Every ID was above the highest in our December catalog.
- **It is documented.** The [API docs](https://web.archive.org/web/20261211115320/https://www.discogs.com/developers/) list `date_added` as a sort option.
- **It doesn't depend on master ID order.** That order is close but not strict: 56,982 of 56,991 new masters in four pairs of monthly dumps had an ID above the previous highest.

## Alternatives

| Option | Why not |
|---|---|
| Walk master IDs upwards | More than 1,000 calls a night, mostly for unused IDs |
| Check every followed artist | Calls grow with users, and artists nobody follows are missed |
| Add new albums from any year | About 10 minutes a night, mostly for older records the dump adds anyway |
| Ask Discogs on every search | All users share 55 calls a minute |
| Background service | Runs all day for 2 minutes of work |
| Replace the monthly dump | Loses older albums and the safety net |

## Rollout

1. Merge PR #43 and let the January import finish.
2. Build the command and its test in a separate PR.
3. Run it once by hand and check about 10 of the new albums in the app.
4. Check that `discogs_dump` is back on `0 8 1-14 * *`, then create the Render cron job with schedule `0 6 * * *`.

To undo it, suspend the cron job. The albums it added are ordinary catalog rows and can stay.

## Test

One test with a fake Discogs. It checks that a new album is saved with its songs, a saved album and a compilation are skipped without extra calls, and one failing album doesn't stop the others.

## Open questions

1. **Is it acceptable to miss new albums that have no master?** Recommendation: yes for now. Supporting them means storing releases without a master, which is a separate RFC.
2. **Can an album's Discogs ID change meaning?** Three examples were found where an ID later showed a different album. Neither job would notice. Recommendation: accept it, and fix cases by hand if users report them.
