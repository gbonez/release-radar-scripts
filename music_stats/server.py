"""Single-process entrypoint: API + background sync every 20 minutes.

    gunicorn music_stats.server:app --workers 1 --threads 4 --bind 0.0.0.0:$PORT
"""
import threading

from .api import app
from .ingest import run_loop

_started = False
_lock = threading.Lock()


def start_background_sync():
    global _started
    with _lock:
        if _started:
            return
        _started = True
    threading.Thread(target=run_loop, name="music-sync", daemon=True).start()


start_background_sync()

if __name__ == "__main__":
    import os
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5001")))
