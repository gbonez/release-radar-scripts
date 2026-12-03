import datetime
import time

from spotipy import Spotify
from spotipy.cache_handler import MemoryCacheHandler
from spotipy.exceptions import SpotifyException
from spotipy.oauth2 import SpotifyOAuth

from . import config
from .log import log

SCOPE = "user-read-recently-played"


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def build_oauth():
    return SpotifyOAuth(
        client_id=config.SPOTIFY_CLIENT_ID,
        client_secret=config.SPOTIFY_CLIENT_SECRET,
        redirect_uri=config.SPOTIFY_REDIRECT_URI,
        scope=SCOPE,
        cache_handler=MemoryCacheHandler(),
    )


def load_refresh_token(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT refresh_token FROM music_spotify_auth ORDER BY updated_at DESC, id DESC LIMIT 1")
        row = cur.fetchone()
    return row[0] if row else None


def save_refresh_token(conn, token):
    """Keeps a single row in music_spotify_auth holding the latest refresh token."""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE music_spotify_auth SET refresh_token = %s, updated_at = %s "
            "WHERE id = (SELECT id FROM music_spotify_auth ORDER BY updated_at DESC, id DESC LIMIT 1)",
            (token, utcnow()),
        )
        if cur.rowcount == 0:
            cur.execute(
                "INSERT INTO music_spotify_auth (refresh_token, updated_at) VALUES (%s, %s)",
                (token, utcnow()),
            )
    conn.commit()


def get_client(conn):
    """Returns an authenticated Spotify client, persisting the refresh token if Spotify rotates it."""
    token = load_refresh_token(conn) or config.BOOTSTRAP_REFRESH_TOKEN
    if not token:
        raise RuntimeError(
            "No Spotify refresh token found. Run `python -m music_stats.auth_setup` to authorize."
        )
    oauth = build_oauth()
    token_info = oauth.refresh_access_token(token)
    new_token = token_info.get("refresh_token")
    if new_token and new_token != load_refresh_token(conn):
        save_refresh_token(conn, new_token)
    return Spotify(auth_manager=oauth)


def safe_spotify_call(func, *args, max_attempts=5, **kwargs):
    """Retries on 429 using Retry-After, same approach as the release radar script."""
    for attempt in range(1, max_attempts + 1):
        try:
            return func(*args, **kwargs)
        except SpotifyException as e:
            if e.http_status == 429 and attempt < max_attempts:
                retry_after = int((e.headers or {}).get("Retry-After", 5))
                log.warning("Rate limited by Spotify, retrying after %s seconds...", retry_after)
                time.sleep(retry_after + 1)
            else:
                raise
