"""Read-only JSON API for the music stats page. Keeps database credentials off the frontend."""
import datetime
import decimal

import psycopg2.pool
from flask import Flask, jsonify, request
from flask_cors import CORS

from . import config, db, lb

app = Flask(__name__)
CORS(app, origins=config.CORS_ORIGINS, methods=["GET"])

_pool = None


def pool():
    global _pool
    if _pool is None:
        _pool = psycopg2.pool.ThreadedConnectionPool(1, 5, config.database_url(), connect_timeout=15)
    return _pool


def _jsonable(value):
    if isinstance(value, datetime.datetime):
        return value.isoformat() + "Z"  # stored as naive UTC
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value)
    return value


def query(sql, params=None):
    conn = pool().getconn()
    try:
        with db.dict_cursor(conn) as cur:
            cur.execute(sql, params or {})
            rows = cur.fetchall()
        conn.rollback()
    except Exception:
        conn.rollback()
        raise
    finally:
        pool().putconn(conn)
    return [{k: _jsonable(v) for k, v in row.items()} for row in rows]


def respond(payload):
    resp = jsonify(payload)
    resp.headers["Cache-Control"] = "public, max-age=300"
    return resp


def int_arg(name, default, lo, hi):
    try:
        value = int(request.args.get(name, default))
    except ValueError:
        value = default
    return max(lo, min(hi, value))


def days_arg():
    """?days=N limits to the last N days; ?days=all (or 0) means everything."""
    raw = request.args.get("days", "30")
    if raw.lower() == "all" or raw == "0":
        return None
    try:
        return max(1, min(3650, int(raw)))
    except ValueError:
        return 30


def beyond_local(days):
    """True when the requested range reaches past what Postgres keeps and ListenBrainz can answer instead."""
    return lb.enabled() and config.RETENTION_DAYS > 0 and (days is None or days > config.RETENTION_DAYS)


def lb_range(days):
    """Closest ListenBrainz stats range that covers `days` (None = all time)."""
    if days is None or days > 365:
        return "all_time"
    return "year" if days > 183 else "half_yearly"


def clamp_local(days):
    """For endpoints ListenBrainz can't answer: limit to the retained window. Returns (days, note)."""
    if lb.enabled() and config.RETENTION_DAYS > 0 and (days is None or days > config.RETENTION_DAYS):
        return config.RETENTION_DAYS, {"clamped_to_days": config.RETENTION_DAYS}
    return days, {}


def lb_unavailable():
    return jsonify({"error": "ListenBrainz has not calculated these statistics yet, try again later"}), 503


# played_at is naive UTC, so compare against naive UTC "now".
WINDOW = "(%(days)s::int IS NULL OR p.played_at >= (now() AT TIME ZONE 'utc') - make_interval(days => %(days)s::int))"


@app.get("/api/music/health")
def health():
    row = query("SELECT max(played_at) AS last_play, count(*) AS plays FROM played_data")[0]
    return jsonify({"ok": True, **row})


@app.get("/api/music/summary")
def summary():
    days = days_arg()
    if beyond_local(days):
        if days is not None:
            days, note = clamp_local(days)  # ListenBrainz only exposes an all-time count
            return summary_local(days, note)
        return respond({"days": None, "source": "listenbrainz", "plays": lb.listen_count()})
    return summary_local(days, {})


def summary_local(days, note):
    row = query(
        f"""
        SELECT count(*) AS plays,
               count(DISTINCT s.id) AS unique_songs,
               count(DISTINCT s.artist) AS unique_artists,
               round(coalesce(sum(s.duration_ms), 0) / 60000.0, 1) AS minutes_listened,
               min(p.played_at) AS first_play,
               max(p.played_at) AS last_play
        FROM played_data p JOIN songs_played_data s ON s.id = p.song_id
        WHERE {WINDOW}
        """,
        {"days": days},
    )[0]
    return respond({"days": days, **note, **row})


@app.get("/api/music/recent")
def recent():
    limit = int_arg("limit", 50, 1, 200)
    offset = int_arg("offset", 0, 0, 100000)
    rows = query(
        """
        SELECT p.played_at, s.id AS song_id, s.spotify_id, s.name, s.artist, s.artists, s.album,
               s.album_image_url, s.spotify_url, s.duration_ms
        FROM played_data p JOIN songs_played_data s ON s.id = p.song_id
        ORDER BY p.played_at DESC, p.id DESC
        LIMIT %(limit)s OFFSET %(offset)s
        """,
        {"limit": limit, "offset": offset},
    )
    return respond({"items": rows, "limit": limit, "offset": offset})


@app.get("/api/music/top-songs")
def top_songs():
    days, limit = days_arg(), int_arg("limit", 20, 1, 100)
    if beyond_local(days):
        rng = lb_range(days)
        payload = lb.stats("recordings", range=rng, count=limit)
        if payload is None:
            return lb_unavailable()
        items = [{"name": r.get("track_name"), "artist": r.get("artist_name"), "album": r.get("release_name"),
                  "plays": r.get("listen_count"), "recording_mbid": r.get("recording_mbid")}
                 for r in payload.get("recordings") or []]
        return respond({"days": days, "source": "listenbrainz", "range": rng, "items": items})
    rows = query(
        f"""
        SELECT s.id AS song_id, s.spotify_id, s.name, s.artist, s.album, s.album_image_url, s.spotify_url,
               count(*) AS plays, max(p.played_at) AS last_played
        FROM played_data p JOIN songs_played_data s ON s.id = p.song_id
        WHERE {WINDOW}
        GROUP BY s.id
        ORDER BY plays DESC, last_played DESC
        LIMIT %(limit)s
        """,
        {"days": days, "limit": limit},
    )
    return respond({"days": days, "items": rows})


@app.get("/api/music/top-artists")
def top_artists():
    days, limit = days_arg(), int_arg("limit", 20, 1, 100)
    if beyond_local(days):
        rng = lb_range(days)
        payload = lb.stats("artists", range=rng, count=limit)
        if payload is None:
            return lb_unavailable()
        items = [{"artist": a.get("artist_name"), "artist_mbid": a.get("artist_mbid"), "plays": a.get("listen_count")}
                 for a in payload.get("artists") or []]
        return respond({"days": days, "source": "listenbrainz", "range": rng, "items": items})
    rows = query(
        f"""
        SELECT s.artist, max(s.artist_id) AS artist_id,
               (array_agg(s.album_image_url ORDER BY p.played_at DESC))[1] AS image_url,
               count(*) AS plays, count(DISTINCT s.id) AS unique_songs,
               round(coalesce(sum(s.duration_ms), 0) / 60000.0, 1) AS minutes_listened
        FROM played_data p JOIN songs_played_data s ON s.id = p.song_id
        WHERE {WINDOW}
        GROUP BY s.artist
        ORDER BY plays DESC, minutes_listened DESC
        LIMIT %(limit)s
        """,
        {"days": days, "limit": limit},
    )
    return respond({"days": days, "items": rows})


@app.get("/api/music/top-genres")
def top_genres():
    """?source=spotify|lastfm restricts to one source; default counts a play once per genre name."""
    days, limit = days_arg(), int_arg("limit", 20, 1, 100)
    days, note = clamp_local(days)
    source = request.args.get("source")
    rows = query(
        f"""
        SELECT g.name, count(DISTINCT p.id) AS plays, count(DISTINCT p.song_id) AS unique_songs
        FROM played_data p JOIN music_genres g ON g.song_id = p.song_id
        WHERE {WINDOW} AND (%(source)s::text IS NULL OR g.source = %(source)s::text)
        GROUP BY g.name
        ORDER BY plays DESC, g.name
        LIMIT %(limit)s
        """,
        {"days": days, "limit": limit, "source": source},
    )
    return respond({"days": days, **note, "source": source, "items": rows})


def _timezone_arg():
    return request.args.get("tz", "UTC")


@app.get("/api/music/plays-by-day")
def plays_by_day():
    days, tz = days_arg() or 365, _timezone_arg()
    days, note = clamp_local(days)
    try:
        rows = query(
            """
            SELECT ((p.played_at AT TIME ZONE 'utc') AT TIME ZONE %(tz)s)::date AS day,
                   count(*) AS plays,
                   round(coalesce(sum(s.duration_ms), 0) / 60000.0, 1) AS minutes_listened
            FROM played_data p JOIN songs_played_data s ON s.id = p.song_id
            WHERE p.played_at >= (now() AT TIME ZONE 'utc') - make_interval(days => %(days)s)
            GROUP BY day ORDER BY day
            """,
            {"days": days, "tz": tz},
        )
    except psycopg2.errors.InvalidParameterValue:
        return jsonify({"error": f"unknown timezone {tz!r}"}), 400
    return respond({"days": days, **note, "tz": tz, "items": rows})


@app.get("/api/music/plays-by-hour")
def plays_by_hour():
    days, tz = days_arg(), _timezone_arg()
    if beyond_local(days):
        rng = lb_range(days)
        payload = lb.stats("daily-activity", range=rng)
        if payload is None:
            return lb_unavailable()
        names = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
        items = [{"weekday": i, "hour": h["hour"], "plays": h["listen_count"]}
                 for i, n in enumerate(names) for h in (payload.get("daily_activity") or {}).get(n, [])
                 if h.get("listen_count")]
        return respond({"days": days, "source": "listenbrainz", "range": rng, "tz": "UTC", "items": items})
    try:
        rows = query(
            f"""
            SELECT extract(dow FROM (p.played_at AT TIME ZONE 'utc') AT TIME ZONE %(tz)s)::int AS weekday,
                   extract(hour FROM (p.played_at AT TIME ZONE 'utc') AT TIME ZONE %(tz)s)::int AS hour,
                   count(*) AS plays
            FROM played_data p
            WHERE {WINDOW}
            GROUP BY weekday, hour ORDER BY weekday, hour
            """,
            {"days": days, "tz": tz},
        )
    except psycopg2.errors.InvalidParameterValue:
        return jsonify({"error": f"unknown timezone {tz!r}"}), 400
    return respond({"days": days, "tz": tz, "items": rows})


@app.errorhandler(Exception)
def on_error(e):
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return jsonify({"error": e.description}), e.code
    if isinstance(e, lb.LBError):
        app.logger.warning("ListenBrainz error: %s", e)
        return jsonify({"error": "ListenBrainz is unavailable"}), 502
    app.logger.exception("API error")
    return jsonify({"error": "internal error"}), 500
