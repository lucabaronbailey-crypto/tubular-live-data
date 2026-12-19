#!/usr/bin/env python3
"""
poller.py - runs inside GitHub Actions (see .github/workflows/poll.yml).

Polls Trackernet with two API keys at the same time, keeps the day's train picture in memory
(live_tracker.LiveTracker) and every SAVE_EVERY seconds writes data/live/<date>.json and pushes it
to this repo.  The website (Vercel) just downloads that JSON.  Each run lasts about 5h50m; the next
run is already queued and takes over straight away, and it first reloads the saved JSON so no
history is lost.

Local test:   python poller.py --no-git --minutes 2
"""
import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

from live_tracker import LiveTracker, pretty_json, service_date_now

HERE = Path(__file__).resolve().parent
DATA = HERE / "data" / "live"      # compact snapshot per day - what the website downloads
LOGS = HERE / "data" / "logs"      # full formatted log per day - everything Trackernet reported

# ============================== SETTINGS (change these) ==============================
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", 10))   # <<< seconds between refreshes of every endpoint (5-10 is fast)
MAX_REQUESTS_PER_MIN = 450    # per API key (TfL allows 500 a minute per key)
WORKERS_PER_KEY = 8           # requests in flight at once per key
SAVE_EVERY = 60               # seconds between saves of the website snapshot
FULL_LOG_EVERY = 1200         # seconds between rewrites of the full daily log
KEEP_DAYS = 60                # website snapshots older than this are deleted
KEEP_LOG_DAYS = 30            # full logs older than this are deleted
# =====================================================================================

tracker = LiveTracker()


class Limiter:
    def __init__(self, per_minute):
        self.gap, self._next, self._lock = 60.0 / per_minute, 0.0, threading.Lock()

    def wait(self):
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + self.gap
        if start > now:
            time.sleep(start - now)


def load_keys():
    """API keys: TFL_APP_KEYS (comma / space / newline separated) plus any TFL_APP_KEY_<n> variables."""
    found = re.split(r"[,\s]+", os.getenv("TFL_APP_KEYS", ""))
    found += [v for k, v in sorted(os.environ.items()) if re.fullmatch(r"TFL_APP_KEY_\d+", k)]
    keys = []
    for k in found:
        if k and not k.startswith("TFL_APP_KEY") and k not in keys:
            keys.append(k)
    return keys


def fetch(endpoint, key, limiter):
    limiter.wait()
    req = urllib.request.Request(
        f"https://api.tfl.gov.uk/trackernet/PredictionDetailed/{endpoint}?app_key={key}",
        headers={"Cache-Control": "no-cache", "app_key": key,
                 "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            tracker.ingest(r.read(), endpoint)
        tracker.record_poll(endpoint, True)
    except urllib.error.HTTPError as e:
        tracker.record_poll(endpoint, False, f"HTTP {e.code}")
        if e.code == 429:
            time.sleep(5)
    except Exception as e:
        tracker.record_poll(endpoint, False, str(e))


def load_saved():
    """Resume today's (and yesterday's) picture from the saved full log after a hand-over/restart."""
    for d in (service_date_now(), service_date_now() - timedelta(days=1)):
        full, compact = LOGS / f"{d.isoformat()}.json", DATA / f"{d.isoformat()}.json"
        try:
            if full.exists():
                tracker.import_full(json.loads(full.read_text(encoding="utf-8")))
            elif compact.exists():
                tracker.import_day(json.loads(compact.read_text(encoding="utf-8")))
            else:
                continue
            print(f"[poller] resumed {d}: {len(tracker.dates[d.isoformat()]['trains'])} trains")
        except Exception as e:
            print(f"[poller] could not resume {d}: {e}")
    for folder, keep in ((DATA, KEEP_DAYS), (LOGS, KEEP_LOG_DAYS)):
        cutoff = (service_date_now() - timedelta(days=keep)).isoformat()
        for f in folder.glob("*.json"):
            if f.stem < cutoff:
                f.unlink()


full_dirty = set()


def save(use_git, full=False):
    dates = sorted(tracker.touched)
    tracker.touched.clear()
    full_dirty.update(dates)
    for d in dates:
        (DATA / f"{d}.json").write_text(json.dumps(tracker.export_day(d), separators=(",", ":")), encoding="utf-8")
    if full:
        for d in sorted(full_dirty):
            text = pretty_json(tracker.export_full(d))
            if len(text) > 95_000_000:
                print(f"[poller] WARNING: log for {d} is {len(text) // 1_000_000} MB - GitHub rejects files over 100 MB")
            else:
                (LOGS / f"{d}.json").write_text(text, encoding="utf-8")
        full_dirty.clear()
    if (dates or full) and use_git:
        run = lambda *a: subprocess.run(a, cwd=HERE, check=True, capture_output=True)
        try:
            run("git", "add", "-A", "data/live", "data/logs")
            # amend one single commit + force-push, so the repo never grows
            run("git", "commit", "--amend", "--no-edit", "--allow-empty", "-q")
            run("git", "push", "--force", "-q", "origin", "HEAD")
        except subprocess.CalledProcessError as e:
            print("[poller] git push failed:", (e.stderr or b"").decode()[-300:])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-git", action="store_true")
    ap.add_argument("--minutes", type=float, default=5 * 60 + 50)
    args = ap.parse_args()
    keys = load_keys()
    endpoints = [l.strip() for l in (HERE / "endpoints.txt").read_text().splitlines()
                 if l.strip() and not l.startswith("#")]
    if not keys or not endpoints:
        sys.exit("Need API keys (secret TFL_APP_KEYS = key1,key2,key3 ...) and endpoints.txt")
    DATA.mkdir(parents=True, exist_ok=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    load_saved()
    needed = len(endpoints) * 60 / POLL_INTERVAL
    capacity = len(keys) * MAX_REQUESTS_PER_MIN
    interval = POLL_INTERVAL
    if needed > capacity:
        interval = len(endpoints) * 60 / capacity
        more = -(-int(needed - capacity) // MAX_REQUESTS_PER_MIN)
        print(f"[poller] WARNING: {len(endpoints)} endpoints every {POLL_INTERVAL}s needs {needed:.0f} requests/min "
              f"but {len(keys)} key(s) allow {capacity}. Refreshing every {interval:.0f}s instead - "
              f"add {more} more key(s) to TFL_APP_KEYS to reach {POLL_INTERVAL}s.")
    limiters = {k: Limiter(MAX_REQUESTS_PER_MIN) for k in keys}
    print(f"[poller] {len(endpoints)} endpoints, {len(keys)} key(s), refresh every {interval:.0f}s, running {args.minutes:.0f} min")
    now = time.monotonic()
    end, last_save, last_full = now + args.minutes * 60, now, now
    while time.monotonic() < end:
        started = time.monotonic()
        shares = [endpoints[i::len(keys)] for i in range(len(keys))]     # all keys work at once
        with ThreadPoolExecutor(max_workers=len(keys) * WORKERS_PER_KEY) as ex:
            futures = [ex.submit(fetch, ep, k, limiters[k]) for k, share in zip(keys, shares) for ep in share]
            for f in futures:
                f.result()
        t = time.monotonic()
        if t - last_save >= SAVE_EVERY:
            do_full = t - last_full >= FULL_LOG_EVERY
            save(not args.no_git, full=do_full)
            last_save, last_full = t, (t if do_full else last_full)
            print(f"[poller] saved{' (full log)' if do_full else ''} - {tracker.status()['live_trains_tracked_today']} trains today")
        time.sleep(max(0.5, interval - (time.monotonic() - started)))
    save(not args.no_git, full=True)


if __name__ == "__main__":
    main()
