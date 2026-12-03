"""One-time authorization: grants user-read-recently-played and stores the refresh token in Postgres.

    python -m music_stats.auth_setup

Add --print-only to skip the database and just print the token.
"""
import sys

from . import config, db
from .spotify_auth import SCOPE, build_oauth, save_refresh_token


def main():
    if not (config.SPOTIFY_CLIENT_ID and config.SPOTIFY_CLIENT_SECRET and config.SPOTIFY_REDIRECT_URI):
        sys.exit("Set SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET and BASE_URL first (see load_env.sh).")

    oauth = build_oauth()
    print(f"Requesting scope: {SCOPE}")
    print(f"Redirect URI: {config.SPOTIFY_REDIRECT_URI}")
    print("\nOpen this URL and authorize the app:\n")
    print(oauth.get_authorize_url())
    print(
        "\nIf the redirect page already displays a refresh token (the callback service exchanges the code itself),"
        "\npaste that token here. Otherwise paste the full redirected URL."
    )
    response = input("\nRefresh token or redirected URL: ").strip()
    if "code=" in response or "://" in response:
        code = oauth.parse_response_code(response)
        token = oauth.get_access_token(code, as_dict=True, check_cache=False)["refresh_token"]
    else:
        token = response

    granted = oauth.refresh_access_token(token).get("scope", "")
    if SCOPE not in granted.split():
        sys.exit(f"❌ Token is missing the {SCOPE} scope (has: {granted!r}). Authorize again with the URL above.")

    if "--print-only" in sys.argv:
        print(f"\nRefresh token:\n{token}")
        return
    conn = db.connect()
    try:
        save_refresh_token(conn, token)
    finally:
        conn.close()
    print("\n✅ Refresh token saved to music_spotify_auth")


if __name__ == "__main__":
    main()
