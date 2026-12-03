import logging
import os
import sys

_configured = False


def get_logger():
    """Timestamped logger writing to stdout (flushes every line, so Railway shows it live)."""
    global _configured
    logger = logging.getLogger("music_stats")
    if not _configured:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S"))
        logger.addHandler(handler)
        logger.setLevel(os.environ.get("MUSIC_LOG_LEVEL", "INFO").upper())
        logger.propagate = False
        _configured = True
    return logger


log = get_logger()
