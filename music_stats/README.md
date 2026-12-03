# music_stats

Collects Spotify listening history into Postgres every 20 minutes and exposes it through a small read-only API for the music stats page.

## What it does

- `ingest.py` – fetches the max 50 recently played tracks (Spotify's hard limit), upserts `songs_played_data`, inserts `played_data` (deduped on `song_id + played_at`), then fills genres.
- Genres come from two sources, stored in `songs_played_data.genres_by_source` and one row per genre in `music_genres`:
  - `spotify` – genres of every credited artist
  - `musicbrainz` – top genres of the recording's artist (matched by ISRC, else exact artist name); free, throttled to 1 request/second
  - `deezer` – album genres matched by ISRC; coarse (Pop, Rock, Dance...)
  - `lastfm` – off by default. Last.fm's API now requires the key owner to have Pro (error 33), so it is unusable without a subscription.
  - Every genre a source returns is saved (lowercased, de-duplicated). Nothing is capped; Spotify unions all credited artists, MusicBrainz/Deezer use the primary artist / album.
  - Songs with no genres are retried every `MUSIC_GENRE_EMPTY_RECHECK_HOURS` (default 6); songs with genres are refreshed after 30 days. If a source errors, the song stays unchecked and is retried on the next sync.
  - Each song is logged: what each source fetched, what was saved to the db, and a warning if no genres were found.
- `spotify_auth.py` – reads the refresh token from `music_spotify_auth` and writes it back if Spotify rotates it.
- `api.py` – read-only JSON API (the frontend never touches the database directly):
  `/api/music/{health,summary,recent,top-songs,top-artists,top-genres,plays-by-day,plays-by-hour}`.
  Query params: `days` (number or `all`), `limit`, `offset`, `source` (genres), `tz` (e.g. `America/New_York`).
  All timestamps are UTC ISO strings.
- `lb.py` / `maintenance.py` – ListenBrainz mirror, weekly check and retention (below).
- `server.py` – runs the API and the 20-minute sync loop in one process.

Spotify only returns the last 50 plays, so the sync has to keep running; a gap longer than ~2-3 hours of heavy listening loses plays.

## Failure alerts (SelfPing SMS)

Any failed sync (Spotify token rejected, Spotify/network down, Postgres unreachable, missing config) texts you the cause and what to do (re-authorize, redeploy, ...). The same failure is not re-sent for `MUSIC_ALERT_COOLDOWN_HOURS` (default 6), and you get a "recovered" text when it works again. Runs are recorded in a small `music_sync_runs` table (created automatically) so this works across cron invocations. Needs `SELFPING_API_KEY` and `MY_PHONE_NUMBER`. Test with `python -m music_stats.alerts --test`.

A crash or failed deploy of the Railway service itself cannot text from inside the service; turn on Railway deploy-failure notifications for that.

## ListenBrainz mirror and retention (both OFF by default)

By default Postgres keeps every play forever and nothing is sent to ListenBrainz. Two independent switches:

| Variable | Default | Effect |
|---|---|---|
| `MUSIC_LISTENBRAINZ_SYNC` | `false` | `true` (plus `LISTENBRAINZ_TOKEN` from https://listenbrainz.org/settings/) turns on the mirror, the weekly check and the API fallback |
| `MUSIC_RETENTION_DAYS` | `0` (keep all) | e.g. `90` deletes older plays from Postgres, only after they are confirmed in ListenBrainz (needs the switch above) |

When sync is on:
- **Mirror:** each sync submits newly stored plays to ListenBrainz (`listen_type: import`, tagged `submission_client: music_stats`). If a push fails the sync still succeeds and the weekly check repairs the gap.
- **Weekly check** (after a sync once 7 days have passed; retried every 6h after a failure; manual: `python -m music_stats.maintenance [--dry-run]`):
  1. Submits plays that exist in Postgres but not in ListenBrainz.
  2. Removes listens from ListenBrainz that this app submitted but are no longer in Postgres. Listens from other apps are never touched. If more than `MUSIC_LB_MAX_DELETES` (100) would be removed, nothing is deleted and you get a text.
  3. Only if retention is on: deletes plays older than the window from Postgres, **only plays just seen in ListenBrainz**, then removes songs/genres left without plays.
- **API:** with retention on, `days` beyond the window (or `all`) is answered by ListenBrainz for `top-artists`, `top-songs`, `plays-by-hour` and `summary` (`"source": "listenbrainz"`, coarse `range`: `half_yearly`, `year` or `all_time`, cached 10 min, hours in UTC). `top-genres` and `plays-by-day` are clamped to the retained window (`"clamped_to_days"`).
- **Don't** also connect Spotify inside ListenBrainz: it timestamps listens differently, so plays would be counted twice. Old history belongs in ListenBrainz via its own import page, not Postgres.

## Backfilling

- `python -m music_stats.backfill_genres` – looks up genres for every song that has none, right now.
- Older listening history: import Spotify's "Extended streaming history" export through ListenBrainz's own import page (it is not stored in Postgres, which only keeps recent plays).

## One-time setup: authorize `user-read-recently-played`

The existing release radar token does **not** have this scope. With `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET`, `BASE_URL` and a database URL in the environment (`source load_env.sh`):

```
python -m music_stats.auth_setup
```

Open the printed URL, approve, paste the redirected URL. The token is saved to `music_spotify_auth`.

## Environment variables

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | Postgres (Railway private URL when deployed). Falls back to `DATABASE_PUBLIC_URL` for local runs. `MUSIC_DATABASE_URL` overrides both. |
| `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` / `BASE_URL` | Same as release radar |
| `MUSIC_GENRE_SOURCES` | Comma separated, default `spotify,musicbrainz,deezer` |
| `MUSIC_MUSICBRAINZ_USER_AGENT` | Optional; defaults to one built from `BASE_URL` |
| `LASTFM_API_KEY` | Only needed if `lastfm` is in `MUSIC_GENRE_SOURCES` |
| `MUSIC_LISTENBRAINZ_SYNC` / `LISTENBRAINZ_TOKEN` | See the ListenBrainz section (off by default) |
| `LISTENBRAINZ_USERNAME` | Optional; looked up from the token |
| `MUSIC_MAINTENANCE_INTERVAL_DAYS` / `MUSIC_MAINTENANCE_RETRY_HOURS` / `MUSIC_LB_MAX_DELETES` | Defaults 7 / 6 / 100 |
| `SELFPING_API_KEY` / `MY_PHONE_NUMBER` | Same as release radar; used for failure alerts |
| `MUSIC_ALERT_COOLDOWN_HOURS` | Default 6 |
| `MUSIC_GENRE_EMPTY_RECHECK_HOURS` | Default 6 |
| `MUSIC_LOG_LEVEL` | Default INFO |
| `MUSIC_CORS_ORIGINS` | Comma separated allowed origins, default `*` – set to your site |
| `MUSIC_SYNC_INTERVAL_SECONDS` | Default 1200 |
| `PORT` | Set by Railway |

## Deploying on Railway

Create a **new service** from this repo (the existing service keeps running `script.py`). Start command:

```
gunicorn music_stats.server:app --workers 1 --threads 4 --bind 0.0.0.0:$PORT
```

Alternatively, run the sync only as a cron service with schedule `*/20 * * * *` and start command `python -m music_stats.ingest`, and serve the API separately. An advisory lock prevents overlapping syncs.

## Local

```
source load_env.sh            # plus DATABASE_PUBLIC_URL
python -m music_stats.ingest  # one sync
python -m music_stats.server  # API on :5001 + sync loop
```

`schema.sql` is a reference copy of the tables (all `IF NOT EXISTS`).
