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
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

from live_tracker import LiveTracker, service_date_now

HERE = Path(__file__).resolve().parent
DATA = HERE / "data" / "live"
POLL_INTERVAL = 30            # seconds between full passes
MAX_REQUESTS_PER_MIN = 400    # per key (TfL limit is 500/min)
WORKERS_PER_KEY = 6
SAVE_EVERY = 90               # seconds between saves/pushes
KEEP_DAYS = 60                # older snapshot files are deleted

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
    """Resume today's (and yesterday's) picture from the saved JSON after a hand-over/restart."""
    for d in (service_date_now(), service_date_now() - timedelta(days=1)):
        f = DATA / f"{d.isoformat()}.json"
        if f.exists():
            try:
                tracker.import_day(json.loads(f.read_text(encoding="utf-8")))
                print(f"[poller] resumed {f.name}: {len(tracker.dates[d.isoformat()]['trains'])} trains")
            except Exception as e:
                print(f"[poller] could not resume {f.name}: {e}")
    cutoff = (service_date_now() - timedelta(days=KEEP_DAYS)).isoformat()
    for f in DATA.glob("*.json"):
        if f.stem < cutoff:
            f.unlink()


def save(use_git):
    dates = sorted(tracker.touched)
    tracker.touched.clear()
    for d in dates:
        (DATA / f"{d}.json").write_text(json.dumps(tracker.export_day(d), separators=(",", ":")),
                                        encoding="utf-8")
    if dates and use_git:
        run = lambda *a: subprocess.run(a, cwd=HERE, check=True, capture_output=True)
        try:
            run("git", "add", "-A", "data/live")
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
    keys = [k for k in (os.getenv("TFL_APP_KEY_2"), os.getenv("TFL_APP_KEY_3")) if k]
    endpoints = [l.strip() for l in (HERE / "endpoints.txt").read_text().splitlines()
                 if l.strip() and not l.startswith("#")]
    if not keys or not endpoints:
        sys.exit("Need TFL_APP_KEY_2 / TFL_APP_KEY_3 (repo secrets) and endpoints.txt")
    DATA.mkdir(parents=True, exist_ok=True)
    load_saved()
    limiters = {k: Limiter(MAX_REQUESTS_PER_MIN) for k in keys}
    print(f"[poller] {len(endpoints)} endpoints, {len(keys)} key(s), running {args.minutes:.0f} min")
    end, last_save = time.monotonic() + args.minutes * 60, time.monotonic()
    while time.monotonic() < end:
        started = time.monotonic()
        shares = [endpoints[i::len(keys)] for i in range(len(keys))]     # both keys work at once
        with ThreadPoolExecutor(max_workers=len(keys) * WORKERS_PER_KEY) as ex:
            futures = [ex.submit(fetch, ep, k, limiters[k]) for k, share in zip(keys, shares) for ep in share]
            for f in futures:
                f.result()
        if time.monotonic() - last_save >= SAVE_EVERY:
            save(not args.no_git)
            last_save = time.monotonic()
            print(f"[poller] saved - {tracker.status()['live_trains_tracked_today']} trains today")
        time.sleep(max(1.0, POLL_INTERVAL - (time.monotonic() - started)))
    save(not args.no_git)


if __name__ == "__main__":
    main()
