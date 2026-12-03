"""Run history (syncs + weekly maintenance) and alert throttling, stored in Postgres so it survives cron restarts."""
import datetime
import json

from . import alerts, config
from .spotify_auth import utcnow

DDL = """
CREATE TABLE IF NOT EXISTS music_sync_runs (
    id SERIAL PRIMARY KEY,
    started_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    finished_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    status VARCHAR NOT NULL,
    error_key VARCHAR,
    error TEXT,
    new_songs INTEGER,
    new_plays INTEGER,
    genres_updated INTEGER,
    alerted BOOLEAN NOT NULL DEFAULT FALSE
)
"""


MAINTENANCE_DDL = """
CREATE TABLE IF NOT EXISTS music_maintenance_runs (
    id SERIAL PRIMARY KEY,
    started_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    finished_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    status VARCHAR NOT NULL,
    details TEXT
)
"""

ALERTS_DDL = """
CREATE TABLE IF NOT EXISTS music_alerts (
    id SERIAL PRIMARY KEY,
    alert_key VARCHAR NOT NULL,
    sent_at TIMESTAMP WITHOUT TIME ZONE NOT NULL
)
"""


def ensure_table(conn):
    with conn.cursor() as cur:
        cur.execute(DDL)
        cur.execute(MAINTENANCE_DDL)
        cur.execute(ALERTS_DDL)
    conn.commit()


def alert_throttled(conn, key, message):
    """Texts `message` unless the same key was already texted within the cooldown. Returns True if sent."""
    ensure_table(conn)
    cutoff = utcnow() - datetime.timedelta(hours=config.ALERT_COOLDOWN_HOURS)
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM music_alerts WHERE alert_key = %s AND sent_at > %s LIMIT 1", (key, cutoff))
        if cur.fetchone():
            return False
    if not alerts.send_sms(message):
        return False
    with conn.cursor() as cur:
        cur.execute("INSERT INTO music_alerts (alert_key, sent_at) VALUES (%s, %s)", (key, utcnow()))
        cur.execute("DELETE FROM music_alerts WHERE sent_at < %s", (utcnow() - datetime.timedelta(days=30),))
    conn.commit()
    return True


def maintenance_due(conn):
    """Due once a week; after a failure, retried no sooner than MAINTENANCE_RETRY_HOURS."""
    now = utcnow()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT max(finished_at) FILTER (WHERE status = 'ok'), max(finished_at) FROM music_maintenance_runs"
        )
        last_ok, last_any = cur.fetchone()
    if last_ok and now - last_ok < datetime.timedelta(days=config.MAINTENANCE_INTERVAL_DAYS):
        return False
    if last_any and now - last_any < datetime.timedelta(hours=config.MAINTENANCE_RETRY_HOURS):
        return False
    return True


def record_maintenance(conn, started, status, details):
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO music_maintenance_runs (started_at, finished_at, status, details) VALUES (%s, %s, %s, %s)",
            (started, utcnow(), status, json.dumps(details, default=str)),
        )
        cur.execute("DELETE FROM music_maintenance_runs WHERE finished_at < %s", (utcnow() - datetime.timedelta(days=365),))
    conn.commit()


def outage_was_alerted(conn):
    """True if the sync is currently failing (last run errored) and we already texted about this outage."""
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM music_sync_runs ORDER BY id DESC LIMIT 1")
        row = cur.fetchone()
        if not row or row[0] != "error":
            return False
        cur.execute(
            "SELECT 1 FROM music_sync_runs WHERE alerted "
            "AND id > coalesce((SELECT max(id) FROM music_sync_runs WHERE status = 'ok'), 0) LIMIT 1"
        )
        return cur.fetchone() is not None


def should_alert(conn, error_key):
    """False if we already texted about this same failure within the cooldown window."""
    cutoff = utcnow() - datetime.timedelta(hours=config.ALERT_COOLDOWN_HOURS)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM music_sync_runs WHERE alerted AND error_key = %s AND finished_at > %s LIMIT 1",
            (error_key, cutoff),
        )
        return cur.fetchone() is None


def record(conn, started, status, error_key=None, error=None, stats=None, alerted=False):
    stats = stats or {}
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO music_sync_runs (started_at, finished_at, status, error_key, error, new_songs, "
            "new_plays, genres_updated, alerted) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (started, utcnow(), status, error_key, error, stats.get("new_songs"), stats.get("new_plays"),
             stats.get("genres_updated"), alerted),
        )
        # keep the table small
        cur.execute("DELETE FROM music_sync_runs WHERE finished_at < %s", (utcnow() - datetime.timedelta(days=30),))
    conn.commit()
