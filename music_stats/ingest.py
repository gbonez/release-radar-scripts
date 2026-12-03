import argparse
import datetime
import sys
import time

import psycopg2.extras
from spotipy.exceptions import SpotifyException

from . import alerts, config, db, genres, lb, maintenance, monitor
from .log import log
from .spotify_auth import get_client, safe_spotify_call, utcnow

RECENTLY_PLAYED_LIMIT = 50  # Spotify's hard maximum for this endpoint
GENRE_BATCH_LIMIT = 100  # songs enriched per sync, keeps API usage bounded
GENRE_RECHECK_DAYS = 30
ADVISORY_LOCK_KEY = db.ADVISORY_LOCK_KEY


def parse_played_at(value):
    dt = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)


def pick_album_image(images):
    """Prefers the ~300px image, else the first one Spotify returns (largest)."""
    if not images:
        return None
    for img in images:
        if img.get("width") == 300:
            return img.get("url")
    return images[0].get("url")


def format_track(track):
    """Maps a Spotify track object onto a songs_played_data row. None if unusable."""
    if not track or not track.get("id") or track.get("is_local"):
        return None
    artists = [{"id": a.get("id"), "name": a.get("name")} for a in track.get("artists") or []]
    primary = artists[0] if artists else {"id": None, "name": "Unknown Artist"}
    album = track.get("album") or {}
    return {
        "spotify_id": track["id"],
        "name": track.get("name") or "Unknown",
        "artist": primary["name"] or "Unknown Artist",
        "artist_id": primary["id"],
        "artists": artists,
        "isrc": (track.get("external_ids") or {}).get("isrc"),
        "album": album.get("name"),
        "album_image_url": pick_album_image(album.get("images")),
        "spotify_url": (track.get("external_urls") or {}).get("spotify"),
        "duration_ms": track.get("duration_ms"),
    }


def format_item(item):
    """Maps one recently-played item onto a song row plus its played_at. None if unusable."""
    song = format_track(item.get("track"))
    if not song or not item.get("played_at"):
        return None
    song["played_at"] = parse_played_at(item["played_at"])
    return song


def fetch_recent_plays(sp):
    data = safe_spotify_call(sp.current_user_recently_played, limit=RECENTLY_PLAYED_LIMIT)
    items = data.get("items", [])
    plays = [p for p in (format_item(i) for i in items) if p]
    log.info("Fetched %d recently played tracks from Spotify (%d skipped as local/unusable)",
             len(plays), len(items) - len(plays))
    return plays


def upsert_songs(cur, songs):
    """Inserts songs missing from songs_played_data. Returns ({spotify_id: id}, new_count)."""
    ids = list(songs)
    cur.execute("SELECT spotify_id FROM songs_played_data WHERE spotify_id = ANY(%s)", (ids,))
    existing = {r[0] for r in cur.fetchall()}
    now = utcnow()
    new_rows = [
        (s["spotify_id"], s["name"], s["artist"], s["artist_id"], psycopg2.extras.Json(s["artists"]),
         s["isrc"], s["album"], s["album_image_url"], s["spotify_url"], s["duration_ms"],
         psycopg2.extras.Json({}), now)
        for sid, s in songs.items() if sid not in existing
    ]
    if new_rows:
        psycopg2.extras.execute_values(
            cur,
            "INSERT INTO songs_played_data (spotify_id, name, artist, artist_id, artists, isrc, album, "
            "album_image_url, spotify_url, duration_ms, genres_by_source, updated_at) VALUES %s "
            "ON CONFLICT (spotify_id) DO NOTHING",
            new_rows,
        )
    cur.execute("SELECT spotify_id, id FROM songs_played_data WHERE spotify_id = ANY(%s)", (ids,))
    return dict(cur.fetchall()), len(new_rows)


def store_plays(conn, plays):
    """Upserts songs and inserts plays. Returns (new_songs, new_plays, newly_inserted_play_dicts)."""
    if not plays:
        return 0, 0, []
    songs = {p["spotify_id"]: p for p in plays}
    with conn.cursor() as cur:
        song_ids, new_songs = upsert_songs(cur, songs)
        play_rows = [(song_ids[p["spotify_id"]], p["played_at"]) for p in plays]
        inserted = psycopg2.extras.execute_values(
            cur,
            "INSERT INTO played_data (song_id, played_at) VALUES %s "
            "ON CONFLICT (song_id, played_at) DO NOTHING RETURNING song_id, played_at",
            play_rows,
            fetch=True,
        )
    conn.commit()
    inserted_keys = set(inserted)
    new_plays = [p for p in plays if (song_ids[p["spotify_id"]], p["played_at"]) in inserted_keys]
    log.info("Stored %d new plays (%d already known), %d new songs",
             len(new_plays), len(play_rows) - len(new_plays), new_songs)
    return new_songs, len(new_plays), new_plays


def push_to_listenbrainz(conn, new_plays):
    """Mirrors newly stored plays to ListenBrainz. Never fails the sync; the weekly check repairs any gap."""
    if not new_plays or not lb.enabled():
        return
    try:
        sent = lb.submit([lb.make_listen(p) for p in new_plays])
        log.info("Pushed %d new plays to ListenBrainz", sent)
    except Exception as e:
        log.warning("Could not push %d plays to ListenBrainz (the weekly check will add them): %s", len(new_plays), e)
        key, hint = alerts.describe(e)
        try:
            monitor.alert_throttled(conn, f"push_{key}", alerts.format_failure(e, hint, "Music stats ListenBrainz push"))
        except Exception as alert_exc:
            log.error("Could not send ListenBrainz push alert: %s", alert_exc)


def songs_needing_genres(conn, limit, exclude_ids=(), ignore_timers=False):
    """Never-checked songs first, then songs with no genres, then stale ones."""
    now = utcnow()
    no_genres = "NOT EXISTS (SELECT 1 FROM music_genres g WHERE g.song_id = s.id)"
    if ignore_timers:
        due = f"(s.genres_checked_at IS NULL OR {no_genres})"
        params = [list(exclude_ids), limit]
    else:
        due = (
            f"(s.genres_checked_at IS NULL OR s.genres_checked_at < %s "
            f"OR (s.genres_checked_at < %s AND {no_genres}))"
        )
        params = [
            now - datetime.timedelta(days=GENRE_RECHECK_DAYS),
            now - datetime.timedelta(hours=config.GENRE_EMPTY_RECHECK_HOURS),
            list(exclude_ids),
            limit,
        ]
    with db.dict_cursor(conn) as cur:
        cur.execute(
            f"""
            SELECT s.id, s.name, s.artist, s.artists, s.artist_id, s.isrc, s.genres_by_source,
                   s.genres_checked_at, {no_genres} AS has_no_genres
            FROM songs_played_data s
            WHERE {due} AND NOT (s.id = ANY(%s))
            ORDER BY s.genres_checked_at NULLS FIRST, s.id
            LIMIT %s
            """,
            params,
        )
        return cur.fetchall()


def _artist_ids(song):
    ids = [a.get("id") for a in (song["artists"] or [])] or [song["artist_id"]]
    return [i for i in ids if i]


def lookup_source(source, song, spotify_by_artist, spotify_ok):
    """Returns the genre names one source has for a song. Raises SourceError if the source failed."""
    if source == "spotify":
        if not spotify_ok:
            raise genres.SourceError("spotify genres unavailable")
        merged = []
        for aid in _artist_ids(song):
            merged.extend(spotify_by_artist.get(aid, []))
        return list(dict.fromkeys(merged))
    if source == "musicbrainz":
        return genres.fetch_musicbrainz_genres(song["artist"], song["isrc"])
    if source == "deezer":
        return genres.fetch_deezer_genres(song["isrc"])
    if source == "lastfm":
        return genres.fetch_lastfm_genres(song["artist"], song["name"])
    raise genres.SourceError(f"unknown genre source {source!r}")


def _summary(by_source):
    return ", ".join(f"{src}={len(names)}" for src, names in by_source.items()) or "none"


def enrich_genres(conn, sp, limit=GENRE_BATCH_LIMIT, exclude_ids=(), ignore_timers=False):
    """Fetches and stores genres. Returns the ids of the songs processed."""
    songs = songs_needing_genres(conn, limit, exclude_ids, ignore_timers)
    if not songs:
        log.info("Genres: no songs need a lookup")
        return []
    total = len(songs)
    never = sum(1 for s in songs if s["genres_checked_at"] is None)
    empty = sum(1 for s in songs if s["genres_checked_at"] is not None and s["has_no_genres"])
    log.info("Genres: %d songs to process (%d never checked, %d previously found nothing, %d stale) "
             "using sources %s", total, never, empty, total - never - empty, config.GENRE_SOURCES)

    spotify_by_artist, spotify_ok = {}, False
    if "spotify" in config.GENRE_SOURCES:
        all_artist_ids = [aid for s in songs for aid in _artist_ids(s)]
        try:
            spotify_by_artist = genres.fetch_spotify_artist_genres(sp, all_artist_ids)
            spotify_ok = True
            log.info("Genres: loaded Spotify genres for %d artists", len(spotify_by_artist))
        except genres.SourceError as e:
            log.warning("Genres: %s", e)

    processed = []
    for i, s in enumerate(songs, 1):
        label = f"[{i}/{total}] song_id={s['id']} '{s['name']}' by {s['artist']}"
        previous = "never checked" if s["genres_checked_at"] is None else (
            "no genres on record" if s["has_no_genres"] else "refreshing stale genres")
        log.info("%s (isrc=%s) - %s", label, (s["isrc"] or "none"), previous)

        found = dict(s["genres_by_source"] or {})
        fetched, ok_sources, failed = {}, [], []
        for source in config.GENRE_SOURCES:
            started = time.time()
            try:
                names = lookup_source(source, s, spotify_by_artist, spotify_ok)
            except genres.SourceError as e:
                log.warning("%s   %-11s FAILED: %s", label, source, e)
                failed.append(source)
                continue
            found[source] = names
            fetched[source] = names
            ok_sources.append(source)
            log.info("%s   %-11s fetched %d: %s (%.1fs)", label, source, len(names),
                     ", ".join(names) or "-", time.time() - started)

        saved = {}
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE songs_played_data SET genres_by_source = %s, genres_checked_at = %s, updated_at = %s "
                "WHERE id = %s",
                (psycopg2.extras.Json(found), None if failed else utcnow(), utcnow(), s["id"]),
            )
            for source in ok_sources:
                cur.execute("DELETE FROM music_genres WHERE song_id = %s AND source = %s", (s["id"], source))
                rows = [(s["id"], source, name) for name in found.get(source, [])]
                inserted = psycopg2.extras.execute_values(
                    cur,
                    "INSERT INTO music_genres (song_id, source, name) VALUES %s "
                    "ON CONFLICT (song_id, source, name) DO NOTHING RETURNING name",
                    rows,
                    fetch=True,
                ) if rows else []
                saved[source] = [r[0] for r in inserted]
        conn.commit()

        distinct = sorted({n for names in saved.values() for n in names})
        log.info("%s   saved to db: %s -> %d distinct genres: %s", label, _summary(saved), len(distinct),
                 ", ".join(distinct) or "-")
        if any(len(saved[src]) != len(fetched[src]) for src in saved):
            log.warning("%s   some fetched genres were NOT saved (fetched %s, saved %s)", label,
                        _summary(fetched), _summary(saved))
        if failed:
            log.warning("%s   sources failed: %s - song stays unchecked and will be retried", label, failed)
        elif not distinct:
            log.warning("%s   NO GENRES FOUND from any source - will retry in %sh", label,
                        config.GENRE_EMPTY_RECHECK_HOURS)
        processed.append(s["id"])
    return processed


def run_once():
    started = time.time()
    log.info("Music stats sync starting")
    conn = db.connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (ADVISORY_LOCK_KEY,))
            if not cur.fetchone()[0]:
                log.info("Another sync is already running, skipping")
                return None
        try:
            sp = get_client(conn)
            plays = fetch_recent_plays(sp)
            new_songs, new_plays, inserted_plays = store_plays(conn, plays)
            push_to_listenbrainz(conn, inserted_plays)
            try:
                enriched = len(enrich_genres(conn, sp))
            except Exception:
                # plays are already saved; a genre problem must not fail (or alert for) the whole sync
                conn.rollback()
                log.exception("Genre enrichment failed (plays were saved)")
                enriched = 0
        finally:
            try:
                conn.rollback()
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (ADVISORY_LOCK_KEY,))
                conn.commit()
            except psycopg2.Error:
                pass  # connection is gone; closing it releases the lock
        stats = {"new_songs": new_songs, "new_plays": new_plays, "genres_updated": enriched}
        log.info("Sync finished in %.1fs: %s", time.time() - started, stats)
        return stats
    finally:
        conn.close()


def _handle_failure(exc, started):
    key, hint = alerts.describe(exc)
    message = alerts.format_failure(exc, hint)
    alerted = False
    try:
        conn = db.connect()
        try:
            monitor.ensure_table(conn)
            if monitor.should_alert(conn, key):
                alerted = alerts.send_sms(message)
            monitor.record(conn, started, "error", key, f"{type(exc).__name__}: {exc}", alerted=alerted)
        finally:
            conn.close()
    except Exception as db_exc:
        # database unreachable: fall back to in-memory throttling
        log.error("Could not record failure in database (%s)", db_exc)
        if alerts.memory_should_alert(key):
            alerts.send_sms(message)


def _handle_success(stats, started):
    try:
        conn = db.connect()
        try:
            monitor.ensure_table(conn)
            if monitor.outage_was_alerted(conn):
                alerts.send_sms(alerts.format_recovery())
            monitor.record(conn, started, "ok", stats=stats)
        finally:
            conn.close()
    except Exception as e:
        log.error("Could not record sync result: %s", e)


def run_guarded():
    """One sync with failure logging + SMS alerting. Returns True unless the sync failed."""
    started = utcnow()
    try:
        stats = run_once()
    except Exception as e:
        if isinstance(e, SpotifyException):
            log.error("Spotify error during sync: %s", e)
        else:
            log.exception("Sync failed")
        _handle_failure(e, started)
        return False
    if stats is not None:
        _handle_success(stats, started)
        # weekly ListenBrainz check + retention; failures are logged/texted separately and never fail the sync
        maintenance.run_if_due()
    return True


def run_loop(interval=None):
    interval = interval or config.SYNC_INTERVAL_SECONDS
    while True:
        run_guarded()
        time.sleep(interval)


def main():
    parser = argparse.ArgumentParser(description="Sync recently played Spotify tracks into Postgres")
    parser.add_argument("--loop", action="store_true", help=f"run forever, every {config.SYNC_INTERVAL_SECONDS}s")
    args = parser.parse_args()
    if args.loop:
        run_loop()
    elif not run_guarded():
        sys.exit(1)


if __name__ == "__main__":
    main()
