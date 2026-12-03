import os

SPOTIFY_CLIENT_ID = os.environ.get("SPOTIFY_CLIENT_ID")
SPOTIFY_CLIENT_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET")
BASE_URL = os.environ.get("BASE_URL")
SPOTIFY_REDIRECT_URI = BASE_URL + "/callback" if BASE_URL else None

# Only used to bootstrap before a token exists in music_spotify_auth.
# It must have been issued with the user-read-recently-played scope.
BOOTSTRAP_REFRESH_TOKEN = os.environ.get("MUSIC_SPOTIFY_REFRESH_TOKEN")

LASTFM_API_KEY = os.environ.get("LASTFM_API_KEY")

# Free, keyless sources by default. "lastfm" can be added if you have a working API key.
GENRE_SOURCES = [
    s.strip().lower()
    for s in os.environ.get("MUSIC_GENRE_SOURCES", "spotify,musicbrainz,deezer").split(",")
    if s.strip()
]
# MusicBrainz requires an identifying User-Agent.
MUSICBRAINZ_USER_AGENT = os.environ.get(
    "MUSIC_MUSICBRAINZ_USER_AGENT", f"MusicStatsPersonal/1.0 (+{BASE_URL or 'https://example.com'})"
)

# ListenBrainz mirror (push, weekly check, API fallback). OFF unless MUSIC_LISTENBRAINZ_SYNC=true.
# Token from https://listenbrainz.org/settings/ (the username is looked up from it).
LISTENBRAINZ_SYNC = os.environ.get("MUSIC_LISTENBRAINZ_SYNC", "false").strip().lower() in ("1", "true", "yes", "on")
LISTENBRAINZ_TOKEN = os.environ.get("LISTENBRAINZ_TOKEN")
LISTENBRAINZ_USERNAME = os.environ.get("LISTENBRAINZ_USERNAME")
# 0 = keep everything in Postgres forever. Otherwise plays older than this many days are deleted from Postgres,
# but only once confirmed present in ListenBrainz (so it also needs MUSIC_LISTENBRAINZ_SYNC=true).
RETENTION_DAYS = int(os.environ.get("MUSIC_RETENTION_DAYS", "0"))
MAINTENANCE_INTERVAL_DAYS = float(os.environ.get("MUSIC_MAINTENANCE_INTERVAL_DAYS", "7"))
MAINTENANCE_RETRY_HOURS = float(os.environ.get("MUSIC_MAINTENANCE_RETRY_HOURS", "6"))
# The weekly check refuses to delete more than this many ListenBrainz listens in one run.
LB_MAX_DELETES_PER_RUN = int(os.environ.get("MUSIC_LB_MAX_DELETES", "100"))

SELFPING_API_KEY = os.environ.get("SELFPING_API_KEY")
MY_PHONE_NUMBER = os.environ.get("MY_PHONE_NUMBER")
# Same failure won't text you again until this many hours have passed.
ALERT_COOLDOWN_HOURS = float(os.environ.get("MUSIC_ALERT_COOLDOWN_HOURS", "6"))

# Songs with no genres are retried after this many hours (backfill_genres retries them immediately).
GENRE_EMPTY_RECHECK_HOURS = float(os.environ.get("MUSIC_GENRE_EMPTY_RECHECK_HOURS", "6"))

SYNC_INTERVAL_SECONDS = int(os.environ.get("MUSIC_SYNC_INTERVAL_SECONDS", "1200"))

# Comma separated list of origins allowed to call the API from a browser.
CORS_ORIGINS = [o.strip() for o in os.environ.get("MUSIC_CORS_ORIGINS", "*").split(",") if o.strip()]


def database_url():
    """MUSIC_DATABASE_URL > DATABASE_URL (Railway private) > DATABASE_PUBLIC_URL (local / external)."""
    for key in ("MUSIC_DATABASE_URL", "DATABASE_URL", "DATABASE_PUBLIC_URL"):
        value = os.environ.get(key)
        if value:
            return value
    raise RuntimeError("No database URL set (MUSIC_DATABASE_URL, DATABASE_URL or DATABASE_PUBLIC_URL)")
