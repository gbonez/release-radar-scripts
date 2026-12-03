"""Weekly ListenBrainz check + retention.

1. Compares every play in Postgres with ListenBrainz (same time range) and submits plays ListenBrainz is missing.
2. Removes listens from ListenBrainz that THIS app submitted but that are no longer in Postgres.
   Listens from other sources (e.g. another scrobbler) are never touched.
3. If MUSIC_RETENTION_DAYS > 0, deletes plays older than that from Postgres, but only plays that were just seen in ListenBrainz,
   then drops songs/genres that no longer have any plays.

    python -m music_stats.maintenance --dry-run   # show what would change
    python -m music_stats.maintenance             # run now (ignores the weekly schedule)
"""
import argparse
import datetime
import sys
import time

import psycopg2

from . import alerts, config, db, lb, monitor
from .log import log
from .spotify_auth import utcnow

_warned_disabled = False


def load_local_plays(conn):
    with db.dict_cursor(conn) as cur:
        cur.execute(
            """
            SELECT p.id AS play_id, p.played_at, s.spotify_id, s.name, s.artist, s.artists, s.album, s.isrc,
                   s.duration_ms, s.spotify_url
            FROM played_data p JOIN songs_played_data s ON s.id = p.song_id
            ORDER BY p.played_at
            """
        )
        return cur.fetchall()


def purge_plays(conn, play_ids):
    """Deletes the given plays, then songs (and their genres) that have no plays left. Returns (plays, songs)."""
    with conn.cursor() as cur:
        for i in range(0, len(play_ids), 5000):
            cur.execute("DELETE FROM played_data WHERE id = ANY(%s)", (play_ids[i:i + 5000],))
        cur.execute(
            "DELETE FROM music_genres g WHERE NOT EXISTS (SELECT 1 FROM played_data p WHERE p.song_id = g.song_id)"
        )
        cur.execute(
            "DELETE FROM songs_played_data s WHERE NOT EXISTS (SELECT 1 FROM played_data p WHERE p.song_id = s.id)"
        )
        songs = cur.rowcount
    conn.commit()
    return len(play_ids), songs


def reconcile(conn, dry_run=False):
    """Does the ListenBrainz comparison/sync/purge. Returns a dict of counts."""
    plays = load_local_plays(conn)
    result = {"local_plays": len(plays), "dry_run": dry_run}
    if not plays:
        log.info("Maintenance: no local plays, nothing to compare")
        return result

    from_ts = lb.listen_ts(plays[0]["played_at"])
    log.info("Maintenance: comparing %d local plays since %s with ListenBrainz user %s",
             len(plays), plays[0]["played_at"], lb.username())
    lb_listens = lb.fetch_listens(from_ts)
    lb_keys = {lb.key_of(l) for l in lb_listens}
    ours = [l for l in lb_listens if lb.is_ours(l)]
    local_by_key = {lb.listen_key(lb.listen_ts(p["played_at"]), p["name"]): p for p in plays}
    log.info("Maintenance: ListenBrainz has %d listens in range (%d submitted by this app, %d from elsewhere)",
             len(lb_listens), len(ours), len(lb_listens) - len(ours))

    missing = [p for k, p in local_by_key.items() if k not in lb_keys]
    extra = [l for l in ours if lb.key_of(l) not in local_by_key]
    result.update(lb_listens=len(lb_listens), missing_in_listenbrainz=len(missing),
                  extra_in_listenbrainz=len(extra), submitted=0, deleted=0, delete_skipped=0)
    log.info("Maintenance: %d plays missing from ListenBrainz, %d app-submitted listens not in Postgres",
             len(missing), len(extra))

    if missing and not dry_run:
        result["submitted"] = lb.submit([lb.make_listen(p) for p in missing])
        log.info("Maintenance: submitted %d missing plays to ListenBrainz", result["submitted"])

    if extra:
        for l in extra[:20]:
            log.info("Maintenance:   %s listened_at=%s '%s' by %s", "would remove" if dry_run else "remove candidate",
                     l["listened_at"], l["track_metadata"].get("track_name"), l["track_metadata"].get("artist_name"))
        if len(extra) > config.LB_MAX_DELETES_PER_RUN:
            result["delete_skipped"] = len(extra)
            log.warning("Maintenance: %d removals exceeds the safety limit of %d; not deleting anything",
                        len(extra), config.LB_MAX_DELETES_PER_RUN)
        elif not dry_run:
            for l in extra:
                if not l.get("recording_msid"):
                    log.warning("Maintenance: listen at %s has no recording_msid, cannot delete", l["listened_at"])
                    continue
                lb.delete_listen(l["listened_at"], l["recording_msid"])
                result["deleted"] += 1
            log.info("Maintenance: requested removal of %d listens from ListenBrainz", result["deleted"])

    if config.RETENTION_DAYS <= 0:
        return result  # retention off: Postgres keeps everything
    cutoff = utcnow() - datetime.timedelta(days=config.RETENTION_DAYS)
    old = [(k, p) for k, p in local_by_key.items() if p["played_at"] < cutoff]
    verified = [p["play_id"] for k, p in old if k in lb_keys]
    result.update(older_than_retention=len(old), purged_plays=0, purged_songs=0,
                  kept_unverified=len(old) - len(verified))
    if old:
        log.info("Maintenance: %d plays older than %d days; %d confirmed in ListenBrainz, %d kept until confirmed",
                 len(old), config.RETENTION_DAYS, len(verified), len(old) - len(verified))
    if verified and not dry_run:
        result["purged_plays"], result["purged_songs"] = purge_plays(conn, verified)
        log.info("Maintenance: removed %d old plays and %d songs without plays from Postgres",
                 result["purged_plays"], result["purged_songs"])
    return result


def run_locked(conn, dry_run=False):
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (db.ADVISORY_LOCK_KEY,))
        if not cur.fetchone()[0]:
            log.info("Maintenance: a sync is running, will try again later")
            return None
    try:
        return reconcile(conn, dry_run)
    finally:
        try:
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s)", (db.ADVISORY_LOCK_KEY,))
            conn.commit()
        except psycopg2.Error:
            pass


def run_if_due(force=False, dry_run=False):
    """Runs the weekly job when due (or when forced). Never raises; failures are logged and texted."""
    global _warned_disabled
    if not lb.enabled():
        if not _warned_disabled:
            log.info("ListenBrainz sync is off (set MUSIC_LISTENBRAINZ_SYNC=true and LISTENBRAINZ_TOKEN to enable); "
                     "no pushes, weekly check or purging")
            _warned_disabled = True
        return True
    started = utcnow()
    conn = None
    try:
        conn = db.connect()
        monitor.ensure_table(conn)
        if not force and not monitor.maintenance_due(conn):
            return True
        log.info("Maintenance: starting%s", " (dry run)" if dry_run else "")
        t0 = time.time()
        result = run_locked(conn, dry_run)
        if result is None:
            return True
        log.info("Maintenance: finished in %.1fs: %s", time.time() - t0, result)
        if not dry_run:
            monitor.record_maintenance(conn, started, "ok", result)
            if result.get("delete_skipped"):
                monitor.alert_throttled(
                    conn, "lb_delete_limit",
                    f"⚠️ Music stats weekly check: {result['delete_skipped']} ListenBrainz listens look out of sync "
                    f"(> limit {config.LB_MAX_DELETES_PER_RUN}), nothing was removed. Review logs, then run "
                    f"python -m music_stats.maintenance --dry-run",
                )
        return True
    except Exception as e:
        log.exception("Maintenance failed")
        key, hint = alerts.describe(e)
        try:
            if conn is not None:
                conn.rollback()
                monitor.record_maintenance(conn, started, "error", {"error": f"{type(e).__name__}: {e}"})
                monitor.alert_throttled(conn, f"maintenance_{key}",
                                        alerts.format_failure(e, hint, "Music stats weekly ListenBrainz check"))
        except Exception as inner:
            log.error("Could not record maintenance failure: %s", inner)
        return False
    finally:
        if conn is not None:
            conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="report only, change nothing")
    args = parser.parse_args()
    if not lb.enabled():
        sys.exit("Set MUSIC_LISTENBRAINZ_SYNC=true and LISTENBRAINZ_TOKEN first (https://listenbrainz.org/settings/)")
    sys.exit(0 if run_if_due(force=True, dry_run=args.dry_run) else 1)


if __name__ == "__main__":
    main()
