"""Minimal ListenBrainz client: submit listens, read them back, delete our own, and read stats."""
import datetime
import time

import requests

from . import config
from .log import log

BASE = "https://api.listenbrainz.org"
CLIENT_NAME = "music_stats"  # tagged on every listen we submit; only these are ever deleted by the weekly check
CLIENT_VERSION = "1.0"
SUBMIT_CHUNK = 500  # API maximum is 1000 per request
PAGE = 1000  # API maximum for listens per GET
STATS_TTL_SECONDS = 600

_username = None
_stats_cache = {}


class LBError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def enabled():
    return bool(config.LISTENBRAINZ_SYNC and config.LISTENBRAINZ_TOKEN)


def _request(method, path, params=None, body=None, attempts=4):
    headers = {"User-Agent": config.MUSICBRAINZ_USER_AGENT}
    if config.LISTENBRAINZ_TOKEN:
        headers["Authorization"] = f"Token {config.LISTENBRAINZ_TOKEN}"
    for attempt in range(1, attempts + 1):
        resp = requests.request(method, BASE + path, params=params, json=body, headers=headers, timeout=30)
        wait = None
        if resp.status_code == 429:
            wait = float(resp.headers.get("X-RateLimit-Reset-In", 5)) + 1
        elif resp.status_code >= 500:
            wait = 2 ** attempt
        if wait is not None and attempt < attempts:
            log.warning("ListenBrainz %s %s -> %s, retrying in %.0fs", method, path, resp.status_code, wait)
            time.sleep(wait)
            continue
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("error") or resp.json().get("message") or resp.text
            except ValueError:
                detail = resp.text
            raise LBError(f"{method} {path} failed ({resp.status_code}): {str(detail)[:200]}", resp.status_code)
        # be polite: pause if we are about to hit the rate limit
        if resp.headers.get("X-RateLimit-Remaining") == "0":
            time.sleep(float(resp.headers.get("X-RateLimit-Reset-In", 1)) + 0.5)
        return resp


def username():
    global _username
    if config.LISTENBRAINZ_USERNAME:
        return config.LISTENBRAINZ_USERNAME
    if _username is None:
        data = _request("GET", "/1/validate-token").json()
        if not data.get("valid"):
            raise LBError("ListenBrainz token is invalid", 401)
        _username = data["user_name"]
    return _username


# ---- listens -------------------------------------------------------------------------------------------------

def listen_ts(played_at):
    """played_at is a naive UTC datetime (as stored in played_data) -> unix seconds."""
    return int(played_at.replace(tzinfo=datetime.timezone.utc).timestamp())


def listen_key(listened_at, track_name):
    return int(listened_at), (track_name or "").strip().casefold()


def key_of(listen):
    return listen_key(listen["listened_at"], (listen.get("track_metadata") or {}).get("track_name"))


def is_ours(listen):
    info = (listen.get("track_metadata") or {}).get("additional_info") or {}
    return info.get("submission_client") == CLIENT_NAME


def make_listen(play):
    """Builds a submit-listens payload entry from a play row (song columns + played_at)."""
    artists = [a.get("name") for a in (play.get("artists") or []) if a.get("name")]
    info = {
        "submission_client": CLIENT_NAME,
        "submission_client_version": CLIENT_VERSION,
        "music_service": "spotify.com",
        "origin_url": play.get("spotify_url") or f"https://open.spotify.com/track/{play['spotify_id']}",
        "spotify_id": f"https://open.spotify.com/track/{play['spotify_id']}",
    }
    if play.get("isrc"):
        info["isrc"] = play["isrc"]
    if play.get("duration_ms"):
        info["duration_ms"] = int(play["duration_ms"])
    metadata = {
        "artist_name": ", ".join(artists) or play["artist"],
        "track_name": play["name"],
        "additional_info": info,
    }
    if play.get("album"):
        metadata["release_name"] = play["album"]
    return {"listened_at": listen_ts(play["played_at"]), "track_metadata": metadata}


def submit(listens):
    """Submits listens as an import (idempotent for identical listened_at + track). Returns the count sent."""
    sent = 0
    for i in range(0, len(listens), SUBMIT_CHUNK):
        chunk = listens[i:i + SUBMIT_CHUNK]
        _request("POST", "/1/submit-listens", body={"listen_type": "import", "payload": chunk})
        sent += len(chunk)
    return sent


def fetch_listens(from_ts, to_ts=None):
    """All listens with from_ts <= listened_at, newest first. Pages with max_ts (min_ts and max_ts can't be combined)."""
    user = username()
    found, seen = [], set()
    max_ts = int(to_ts or time.time()) + 1
    while True:
        payload = _request("GET", f"/1/user/{user}/listens", params={"max_ts": max_ts, "count": PAGE}).json()["payload"]
        items = payload.get("listens") or []
        if not items:
            break
        for item in items:
            ident = (item["listened_at"], item.get("recording_msid"), (item.get("track_metadata") or {}).get("track_name"))
            if item["listened_at"] >= from_ts and ident not in seen:
                seen.add(ident)
                found.append(item)
        lowest = min(i["listened_at"] for i in items)
        if lowest < from_ts:
            break
        # re-request the boundary second so listens sharing it aren't skipped; ids above dedupe them
        max_ts = lowest + 1 if lowest + 1 < max_ts else lowest
    return found


def delete_listen(listened_at, recording_msid):
    """Scheduled by ListenBrainz, usually applied shortly after the next hour."""
    _request("POST", "/1/delete-listen", body={"listened_at": int(listened_at), "recording_msid": recording_msid})


# ---- stats (for ranges older than the local retention window) ------------------------------------------------

def stats(path, **params):
    """GET /1/stats/user/<me>/<path>; returns the payload or None if ListenBrainz hasn't computed it (204)."""
    cache_key = (path, tuple(sorted(params.items())))
    cached = _stats_cache.get(cache_key)
    if cached and time.monotonic() - cached[0] < STATS_TTL_SECONDS:
        return cached[1]
    resp = _request("GET", f"/1/stats/user/{username()}/{path}", params=params)
    payload = resp.json().get("payload") if resp.status_code == 200 and resp.content else None
    _stats_cache[cache_key] = (time.monotonic(), payload)
    return payload


def listen_count():
    return _request("GET", f"/1/user/{username()}/listen-count").json()["payload"]["count"]
