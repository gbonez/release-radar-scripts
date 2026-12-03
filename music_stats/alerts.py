"""SelfPing SMS alerts for sync failures.  Test with:  python -m music_stats.alerts --test"""
import datetime
import sys
import time

import psycopg2
import requests
from spotipy.exceptions import SpotifyException
from spotipy.oauth2 import SpotifyOauthError

from . import config
from .lb import LBError
from .log import log

SELFPING_ENDPOINT = "https://www.selfping.com/api/sms"
_last_sent = {}  # error key -> monotonic time; fallback throttle when the database itself is down


def send_sms(message):
    if not (config.SELFPING_API_KEY and config.MY_PHONE_NUMBER):
        log.warning("SelfPing not configured (SELFPING_API_KEY / MY_PHONE_NUMBER); alert not sent: %s", message)
        return False
    try:
        resp = requests.post(
            SELFPING_ENDPOINT,
            json={"api_key": config.SELFPING_API_KEY, "to": config.MY_PHONE_NUMBER, "message": message},
            timeout=10,
        )
    except requests.RequestException as e:
        log.error("Could not send SelfPing SMS: %s", e)
        return False
    if resp.status_code != 200:
        log.error("SelfPing rejected SMS (%s): %s", resp.status_code, resp.text[:200])
        return False
    log.info("📱 SelfPing alert sent")
    return True


def memory_should_alert(key):
    last = _last_sent.get(key)
    if last is not None and time.monotonic() - last < config.ALERT_COOLDOWN_HOURS * 3600:
        return False
    _last_sent[key] = time.monotonic()
    return True


def describe(exc):
    """Returns (error_key, what_to_do) for an exception raised during a sync."""
    if isinstance(exc, SpotifyOauthError):
        return "spotify_auth", (
            "Spotify refresh token was rejected (expired/revoked). Re-authorize: run "
            "./setup_music_stats.sh --reauth, then restart/redeploy the service."
        )
    if isinstance(exc, SpotifyException):
        status = exc.http_status
        if status in (401, 403):
            return f"spotify_{status}", (
                f"Spotify denied access ({status}). Token likely lacks user-read-recently-played or was "
                "revoked: run ./setup_music_stats.sh --reauth."
            )
        if status == 429:
            return "spotify_429", "Spotify is rate limiting us. It should recover on its own."
        return f"spotify_{status}", f"Spotify API error ({status}). Usually temporary; next run retries."
    if isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError)):
        return "database", (
            "Cannot reach Postgres. Check the Railway database service and DATABASE_URL; "
            "a restart or redeploy may be needed."
        )
    if isinstance(exc, LBError):
        if exc.status in (401, 403):
            return "listenbrainz_auth", (
                "ListenBrainz token rejected. Create a new one at listenbrainz.org/settings, update "
                "LISTENBRAINZ_TOKEN on the service and redeploy."
            )
        return f"listenbrainz_{exc.status}", "ListenBrainz API error. Usually temporary; it is retried automatically."
    if isinstance(exc, requests.RequestException):
        return "network", "Network error reaching an external service. Usually temporary; next run retries."
    if isinstance(exc, RuntimeError) and "No Spotify refresh token" in str(exc):
        return "no_token", "No Spotify token stored. Run ./setup_music_stats.sh --reauth."
    if isinstance(exc, RuntimeError) and "No database URL" in str(exc):
        return "no_db_config", "Database URL env var missing. Set DATABASE_URL on the service and redeploy."
    return f"unexpected_{type(exc).__name__}", "Unexpected error. Check the service logs."


def format_failure(exc, hint, what="Music stats sync"):
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%m/%d %H:%M UTC")
    detail = " ".join(str(exc).split())[:180]
    return f"🚨 {what} FAILED ({now})\n{hint}\n{type(exc).__name__}: {detail}"


def format_recovery():
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%m/%d %H:%M UTC")
    return f"✅ Music stats sync recovered ({now})"


if __name__ == "__main__":
    if "--test" in sys.argv:
        ok = send_sms("📱 Test alert from music_stats")
        sys.exit(0 if ok else 1)
    print(__doc__)
