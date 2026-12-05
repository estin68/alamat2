"""Origin policy and bounded request budgets for the checkout integration."""

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Lock
from time import time

from address_resolver import registry_path

WINDOWS = {}
WINDOW_LOCK = Lock()


def checkout_site(site_id, origin):
    if not origin or origin == "null":
        return None
    try:
        site = json.loads(os.environ.get("ALAMAT_CHECKOUT_SITES", "{}")).get(site_id)
        if isinstance(site, dict) and isinstance(site.get("origins"), list) and origin in site["origins"]:
            return site
    except (ValueError, AttributeError):
        pass
    return None


def allow_checkout_request(site_id, limit=120):
    minute = int(time()) // 60
    with WINDOW_LOCK:
        last_minute, count = WINDOWS.get(site_id, (minute, 0))
        if last_minute != minute:
            count = 0
        if count >= limit:
            return False
        WINDOWS[site_id] = (minute, count + 1)
        return True


def positive_limit(value):
    return value if type(value) is int and value > 0 else 0


def retry_after():
    return 60 - int(time()) % 60


def google_budget(site_id=None, site=None):
    try:
        total = positive_limit(int(os.environ.get("ALAMAT_GOOGLE_DAILY_LIMIT", "0")))
    except ValueError:
        return None
    limits = {"all": total}
    if site_id is not None:
        limits[f"site:{site_id}"] = positive_limit(site.get("googleDailyLimit"))
    if not all(limits.values()):
        return None
    default_path = registry_path().with_name("google-validation-usage.sqlite3")
    path = Path(os.environ.get("ALAMAT_GOOGLE_QUOTA_DB") or default_path)
    return lambda: reserve_daily_request(path, limits)


def reserve_daily_request(path, limits):
    day = int(time()) // 86400
    try:
        with closing(sqlite3.connect(path, timeout=1)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS usage (scope TEXT PRIMARY KEY, day INTEGER, calls INTEGER)")
            db.execute("BEGIN IMMEDIATE")
            for scope, limit in limits.items():
                row = db.execute("SELECT calls FROM usage WHERE scope = ? AND day = ?", (scope, day)).fetchone()
                if row and row[0] >= limit:
                    return False
            db.executemany("""
                INSERT INTO usage VALUES (?, ?, 1)
                ON CONFLICT(scope) DO UPDATE SET
                    calls = CASE WHEN day = excluded.day THEN calls + 1 ELSE 1 END,
                    day = excluded.day
            """, [(scope, day) for scope in limits])
    except sqlite3.Error:
        return False
    return True
