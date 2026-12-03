import psycopg2
import psycopg2.extras

from . import config

ADVISORY_LOCK_KEY = 7_204_001  # one sync/maintenance job at a time (cron + loop, multiple replicas)


def connect():
    return psycopg2.connect(config.database_url(), connect_timeout=15)


def dict_cursor(conn):
    return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
