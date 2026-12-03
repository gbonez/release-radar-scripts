#!/bin/bash
# One-shot local setup for music_stats: deps -> DB check -> Spotify authorization -> first sync -> verify.
# Reads everything (including DATABASE_PUBLIC_URL) from the gitignored secrets.json.
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -f secrets.json ]; then
  echo "❌ secrets.json not found"; exit 1
fi

eval "$(python3 -c "
import json, shlex
for k, v in json.load(open('secrets.json')).items():
    print(f'export {k}={shlex.quote(str(v))}')
")"
: "${DATABASE_PUBLIC_URL:?add DATABASE_PUBLIC_URL to secrets.json}"

echo "📦 Installing dependencies..."
python3 -m pip install -q -r requirements.txt

echo "🗄️  Checking database connection..."
python3 - <<'EOF'
from music_stats import db
conn = db.connect()
cur = conn.cursor()
for t in ("songs_played_data", "played_data", "music_genres", "music_spotify_auth"):
    cur.execute(f"SELECT count(*) FROM {t}")
    print(f"   {t}: {cur.fetchone()[0]} rows")
EOF

HAS_TOKEN=$(python3 -c "
from music_stats import db, spotify_auth
print('yes' if spotify_auth.load_refresh_token(db.connect()) else 'no')
")

if [ "$HAS_TOKEN" = "no" ] || [ "${1:-}" = "--reauth" ]; then
  echo "🔑 Spotify authorization needed (browser step)."
  echo "   After approving, the page should display a refresh token. Copy it (or the full URL if no token is shown)."
  python3 -m music_stats.auth_setup
else
  echo "🔑 Spotify token already stored (use --reauth to replace it)."
fi

echo "🎵 Running first sync..."
python3 -m music_stats.ingest

echo "✅ Verifying..."
python3 - <<'EOF'
from music_stats import db
conn = db.connect()
cur = conn.cursor()
cur.execute("SELECT count(*), max(played_at) FROM played_data")
print("   plays:", cur.fetchone())
cur.execute("SELECT count(*) FROM music_genres")
print("   genre rows:", cur.fetchone()[0])
EOF

echo
echo "Done. Remaining manual steps: push to git, create the Railway service (see music_stats/README.md)."
