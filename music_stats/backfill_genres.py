"""Find genres for every song that has none yet (ignores the normal retry timers).

    python -m music_stats.backfill_genres            # never-checked songs + songs with no genres
    python -m music_stats.backfill_genres --limit 50 # stop after 50 songs
"""
import argparse

from . import db, ingest
from .log import log
from .spotify_auth import get_client

BATCH = 100


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--limit", type=int, default=None, help="maximum number of songs to process")
    args = parser.parse_args()

    conn = db.connect()
    try:
        sp = get_client(conn)
        processed = []
        while args.limit is None or len(processed) < args.limit:
            batch = BATCH if args.limit is None else min(BATCH, args.limit - len(processed))
            ids = ingest.enrich_genres(conn, sp, limit=batch, exclude_ids=processed, ignore_timers=True)
            if not ids:
                break
            processed.extend(ids)
            log.info("Backfill progress: %d songs processed so far", len(processed))
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM songs_played_data s "
                "WHERE NOT EXISTS (SELECT 1 FROM music_genres g WHERE g.song_id = s.id)"
            )
            remaining = cur.fetchone()[0]
        log.info("Backfill done: %d songs processed, %d songs still have no genres", len(processed), remaining)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
