"""
live_tracker.py - holds the live Trackernet picture and compares it with the working timetable.

app.py downloads the Trackernet XML (see the "LIVE SCHEDULE TRACKING" section there) and hands
every response to  LIVE.ingest(xml_bytes, endpoint).  wtt_search.py then asks this module
how each scheduled run is doing:

    * which stops the train has already reached, and WHEN (actual time),
    * the delay at each of those stops (OT / 3L / 2E),
    * for stops still ahead: expected time = scheduled time + current delay.

How a live train is matched to a timetable run
    line (LN)  +  SetNo = WTT train number  +  TripNo = WTT trip number
    (a trailing letter on the WTT number, e.g. 324D, is ignored for the comparison)

Polling does NOT happen on the website (Vercel cannot run background jobs): poller.py runs in
GitHub Actions, saves one JSON snapshot per date to a data repo, and the website reads it.

Actual times are recorded by the server itself: the first time a train is seen "At <station>"
is its arrival there, and the first time it is seen "Between <station> and ..." is its departure.
So actual times exist only for stops observed while the app was running and polling.
"""

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

try:
    from zoneinfo import ZoneInfo
    _LONDON = ZoneInfo("Europe/London")
except Exception:          # tzdata missing (some Windows / slim Docker images): pip install tzdata
    _LONDON = None

# --------------------------------------------------------------------------
# Settings you may want to edit
# --------------------------------------------------------------------------
# Trackernet line code (LN attribute) -> line name used inside the WTT .txt files ("Line: ...")
LINE_CODE_TO_NAME = {
    "B": "Bakerloo",
    "C": "Central",
    "D": "District",
    "H": "Circle / Hammersmith & City",
    "J": "Jubilee",
    "M": "Metropolitan",
    "N": "Northern",
    "P": "Piccadilly",
    "V": "Victoria",
    "W": "Waterloo & City",
}

# Trackernet station spelling (normalised, see norm_name) -> WTT spelling (normalised).
# Add entries here when /api/live/status lists a station under "unmatched_stations".
STATION_ALIASES = {
    "heathrow terminals 2 and 3": "heathrow terminals 2 3",
    "heathrow terminal 2 and 3": "heathrow terminals 2 3",
    # ("Kings Cross St. P" needs no entry: a whole-word prefix of the name counts as a match)
}

OT_SECONDS = 30            # within +/- this many seconds counts as "OT" (on time)
REMOTE_TTL_TODAY = 45      # website: re-read today's saved snapshot at most this often (seconds)
REMOTE_TTL_PAST = 3600     # ... and past dates this often
REMOTE_KEEP_DATES = 5      # website: dates kept in memory at once


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def london_now():
    return datetime.now(_LONDON) if _LONDON else datetime.now()


def service_date_now():
    """The timetable date running now (before 03:30 it is still yesterday's)."""
    n = london_now()
    if n.hour * 3600 + n.minute * 60 < 3.5 * 3600:
        n = n - timedelta(days=1)
    return n.date()


def service_day_now():
    """'mon'..'sun' for the timetable day running now."""
    return ["mon", "tue", "wed", "thu", "fri", "sat", "sun"][service_date_now().weekday()]


def parse_clock(text):
    """'9:50:40' or '09:50' -> seconds since midnight (None if unreadable)."""
    m = re.match(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?", text or "")
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3) or 0)


def fmt_clock(secs):
    if secs is None:
        return ""
    secs = int(round(secs)) % 86400
    return f"{secs // 3600:02d}:{secs % 3600 // 60:02d}:{secs % 60:02d}"


def wrapdiff(a, b):
    """a - b on a 24h clock, in the range -12h .. +12h."""
    return (a - b + 43200) % 86400 - 43200


def fmt_delay(diff):
    """OT / 3L / 2E ; '-' when unknown."""
    if diff is None:
        return "-"
    if abs(diff) < OT_SECONDS:
        return "OT"
    mins = int(abs(diff) / 60 + 0.5)
    return f"{mins}{'L' if diff > 0 else 'E'}"


def norm_train(no):
    """WTT '324D' and Trackernet '324' compare equal; '000' (no number) never matches."""
    no = re.sub(r"[^0-9A-Za-z]", "", str(no or "")).upper()
    digits = re.sub(r"[A-Z]+$", "", no)
    digits = digits.lstrip("0")
    return digits


def norm_trip(trip):
    trip = str(trip or "").strip()
    return str(int(trip)) if trip.isdigit() else trip


def norm_name(name):
    s = (name or "").lower().replace("\u2019", "'").replace("&", " and ")
    s = re.sub(r"\([^)]*\)", " ", s)              # (I.R.) (O.R.) (Olympia) ...
    s = re.sub(r"[^a-z0-9 ]", "", s.replace("'", ""))
    s = re.sub(r"\s+", " ", s).strip()
    return STATION_ALIASES.get(s, s)


def names_match(a_norm, b_norm):
    """Equal, or one is a whole-word prefix of the other (Trackernet truncates long names)."""
    if not a_norm or not b_norm:
        return False
    return (a_norm == b_norm or a_norm.startswith(b_norm + " ")
            or b_norm.startswith(a_norm + " "))


LOC_AT = re.compile(r"^At\s+(.+?)(?:\s+Platform\s+(\S+))?$", re.I)
LOC_APPROACH = re.compile(r"^Approaching\s+(.+?)(?:\s+Platform\s+\S+)?$", re.I)
LOC_BETWEEN = re.compile(r"^Between\s+(.+?)\s+and\s+(.+)$", re.I)
LOC_DEPARTED = re.compile(r"^(?:Departed|Left|Leaving)\s+(.+?)(?:\s+Platform\s+\S+)?$", re.I)


def parse_location(text):
    """-> (kind, station_a, station_b, platform) with kind in at/approaching/between/departed."""
    text = (text or "").strip()
    m = LOC_BETWEEN.match(text)
    if m:
        return ("between", norm_name(m.group(1)), norm_name(m.group(2)), "")
    m = LOC_AT.match(text)
    if m:
        return ("at", norm_name(m.group(1)), "", m.group(2) or "")
    m = LOC_APPROACH.match(text)
    if m:
        return ("approaching", norm_name(m.group(1)), "", "")
    m = LOC_DEPARTED.match(text)
    if m:
        return ("departed", norm_name(m.group(1)), "", "")
    return None


# --------------------------------------------------------------------------
# Live state
# --------------------------------------------------------------------------
class LiveTrain:
    __slots__ = ("train_id", "date", "line_name", "set_no", "trip_no", "dest", "location", "loc",
                 "last_obs", "wall", "passed", "seq", "first_wall")

    def __init__(self, train_id, date, line_name, set_no, trip_no):
        self.train_id, self.date = train_id, date
        self.line_name, self.set_no, self.trip_no = line_name, set_no, trip_no
        self.dest = ""
        self.location = ""
        self.loc = None
        self.last_obs = None          # Trackernet clock (secs since midnight) of the latest sighting
        self.wall = time.time()
        self.first_wall = self.wall
        self.passed = {}              # station norm -> {"at": secs|None, "left": secs|None, "pfm": str}
        self.seq = 0                  # bumps whenever something changes (cache key)


class _Snapshot:
    """Frozen copy of a LiveTrain, so a search never reads it while the poller is changing it."""
    def __init__(self, lt):
        self.train_id, self.date, self.seq = lt.train_id, lt.date, lt.seq
        self.passed = {k: dict(v) for k, v in lt.passed.items()}
        self.loc, self.location = lt.loc, lt.location
        self.last_obs, self.wall = lt.last_obs, lt.wall


class LiveTracker:
    """Live picture per timetable date. Used by poller.py (ingest + export) and, via
    RemoteTracker below, by the website (import of the saved snapshot)."""

    def __init__(self):
        self._lock = threading.RLock()
        self.dates = {}               # "YYYY-MM-DD" -> {"trains": {train_id: LiveTrain}, "by_key": {key: [LiveTrain]}}
        self.progress_cache = {}      # (run id, train_id, date) -> (seq, progress)
        self.unmatched_stations = {}  # live station name -> count (for /api/live/status)
        self.poll_log = {}            # endpoint -> (ok, message, wall time)
        self.last_ingest = 0.0
        self.touched = set()          # dates changed since the poller last saved them

    def _bucket(self, date_str):
        return self.dates.setdefault(date_str, {"trains": {}, "by_key": {}})

    # ---- feeding (poller) ----------------------------------------------------------------
    def record_poll(self, endpoint, ok, message=""):
        self.poll_log[endpoint] = (ok, message, time.time())

    def ingest(self, xml_bytes, endpoint=""):
        """Parse one Trackernet PredictionDetailed response and update every train in it."""
        root = ET.fromstring(xml_bytes)
        updates = 0
        with self._lock:
            date_str = service_date_now().isoformat()
            bucket = self._bucket(date_str)
            for station in root.iter():
                if not station.tag.endswith("}S") and station.tag != "S":
                    continue
                cur = parse_clock(station.attrib.get("CurTime", ""))
                if cur is None:
                    continue
                for t in station.iter():
                    if not (t.tag.endswith("}T") or t.tag == "T"):
                        continue
                    if self._update_train(bucket, date_str, t.attrib, cur):
                        updates += 1
            self.last_ingest = time.time()
        return updates

    def _update_train(self, bucket, date_str, a, cur):
        train_id = a.get("TrainId", "").strip()
        line_name = LINE_CODE_TO_NAME.get(a.get("LN", "").strip().upper())
        set_no, trip = norm_train(a.get("SetNo", "")), norm_trip(a.get("TripNo", ""))
        if not train_id or not line_name or not set_no:
            return False
        lt = bucket["trains"].get(train_id)
        if lt is None:
            lt = bucket["trains"][train_id] = LiveTrain(train_id, date_str, line_name, set_no, trip)
        # ignore a sighting older than one we already processed (same train in several feeds)
        if lt.last_obs is not None and -120 < wrapdiff(cur, lt.last_obs) < 0:
            return False
        loc_text = a.get("Location", "").strip()
        loc = parse_location(loc_text)
        changed = (loc_text != lt.location) or (trip != lt.trip_no)
        lt.trip_no, lt.dest = trip or lt.trip_no, a.get("Destination", "").strip()
        lt.location, lt.loc, lt.last_obs, lt.wall = loc_text, loc, cur, time.time()
        if loc:
            kind, a_name, _b, pfm = loc
            rec = lt.passed.setdefault(a_name, {"at": None, "left": None, "pfm": ""})
            if kind == "at" and rec["at"] is None:
                rec["at"], rec["pfm"] = cur, pfm
                changed = True
            elif kind in ("between", "departed") and rec["left"] is None:
                rec["left"] = cur
                changed = True
        if changed:
            lt.seq += 1
        self.touched.add(date_str)
        key = (line_name, set_no, lt.trip_no)
        runs = bucket["by_key"].setdefault(key, [])
        if lt in runs:
            runs.remove(lt)
        runs.insert(0, lt)                     # most recently seen first
        return True

    # ---- snapshot files (poller writes, website reads) ------------------------------------
    def export_day(self, date_str):
        """One date as a compact JSON-able dict."""
        with self._lock:
            trains = [[t.train_id, t.line_name, t.set_no, t.trip_no, t.dest, t.location,
                       t.last_obs, round(t.wall),
                       {k: [v["at"], v["left"], v["pfm"]] for k, v in t.passed.items()}]
                      for t in self._bucket(date_str)["trains"].values()]
        return {"v": 1, "date": date_str, "updated": int(time.time()), "trains": trains}

    def import_day(self, payload):
        """Replace one date with a snapshot made by export_day."""
        date_str, version = payload["date"], int(payload.get("updated", 0))
        trains, by_key = {}, {}
        for (tid, line, set_no, trip, dest, loc, last_obs, wall, passed) in payload["trains"]:
            lt = LiveTrain(tid, date_str, line, set_no, trip)
            lt.dest, lt.location, lt.loc = dest or "", loc or "", parse_location(loc or "")
            lt.last_obs, lt.wall, lt.first_wall, lt.seq = last_obs, wall or 0, wall or 0, version
            lt.passed = {k: {"at": v[0], "left": v[1], "pfm": v[2]} for k, v in passed.items()}
            trains[tid] = lt
            by_key.setdefault((line, set_no, trip), []).append(lt)
        for runs in by_key.values():
            runs.sort(key=lambda x: x.wall, reverse=True)       # newest first
        with self._lock:
            self.dates[date_str] = {"trains": trains, "by_key": by_key}
            self.progress_cache = {k: v for k, v in self.progress_cache.items() if k[2] != date_str}

    # ---- lookups -----------------------------------------------------------------------------
    def find_all(self, line_name, train_no, trip, date_str):
        """Live trains seen on this date with this line / train number / trip (newest first)."""
        with self._lock:
            b = self._bucket(date_str)
            return list(b["by_key"].get((line_name, norm_train(train_no), norm_trip(trip)), []))

    def find(self, line_name, train_no, trip, date_str=None):
        runs = self.find_all(line_name, train_no, trip, date_str or service_date_now().isoformat())
        return runs[0] if runs else None

    def has_data(self, date_str):
        with self._lock:
            return bool(self._bucket(date_str)["trains"])

    def progress_for(self, run_id, live, stops):
        """Cached compute_progress for (timetable run, live train)."""
        key = (run_id, live.train_id, live.date)
        hit = self.progress_cache.get(key)
        if hit and hit[0] == live.seq:
            return hit[1]
        with self._lock:                        # work on a copy: the data may be replaced meanwhile
            snap = _Snapshot(live)
        prog = compute_progress(stops, snap, self)
        self.progress_cache[key] = (snap.seq, prog)
        return prog

    def status(self):
        today = service_date_now().isoformat()
        with self._lock:
            tracked = len(self.dates.get(today, {}).get("trains", {}))
        return {
            "service_date": today, "live_trains_tracked_today": tracked,
            "dates_in_memory": sorted(self.dates),
            "seconds_since_last_ingest": round(time.time() - self.last_ingest, 1) if self.last_ingest else None,
            "endpoints_polled": len(self.poll_log),
            "endpoint_errors": {ep: msg for ep, (ok, msg, _t) in self.poll_log.items() if not ok},
            "unmatched_stations": dict(sorted(self.unmatched_stations.items(), key=lambda x: -x[1])[:40]),
        }


class RemoteTracker(LiveTracker):
    """Website side (Vercel): no polling here - the saved snapshot for a date is downloaded from
    LIVE_DATA_URL (a URL containing {date}) and cached for a short time."""

    def __init__(self):
        super().__init__()
        self._fetched = {}            # date -> (wall time of last attempt, snapshot "updated" or None)
        self.last_error = ""

    def _bucket(self, date_str):
        ttl = REMOTE_TTL_TODAY if date_str >= service_date_now().isoformat() else REMOTE_TTL_PAST
        last = self._fetched.get(date_str)
        if last is None or time.time() - last[0] > ttl:
            with self._lock:
                last = self._fetched.get(date_str)
                if last is None or time.time() - last[0] > ttl:
                    self._fetched[date_str] = (time.time(), self._fetch(date_str))
                    old = sorted((d for d in self.dates if d != service_date_now().isoformat()))
                    for d in old[:max(0, len(old) - REMOTE_KEEP_DATES)]:
                        self.dates.pop(d, None)
        return self.dates.setdefault(date_str, {"trains": {}, "by_key": {}})

    def _fetch(self, date_str):
        url = os.getenv("LIVE_DATA_URL", "").replace("{date}", date_str)
        if not url:
            self.last_error = "LIVE_DATA_URL is not set"
            return None
        headers = {"User-Agent": "tubular-site", "Accept": "application/vnd.github.raw+json, application/json"}
        if os.getenv("LIVE_DATA_TOKEN"):
            headers["Authorization"] = "Bearer " + os.environ["LIVE_DATA_TOKEN"]
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=8) as r:
                payload = json.loads(r.read().decode("utf-8"))
            self.import_day(payload)
            self.last_error = ""
            return payload.get("updated")
        except urllib.error.HTTPError as e:
            self.last_error = "" if e.code == 404 else f"HTTP {e.code} reading {date_str}"
        except Exception as e:                  # keep serving whatever we already have
            self.last_error = f"{type(e).__name__}: {e}"
        return None

    def status(self):
        st = super().status()
        st.update(source=os.getenv("LIVE_DATA_URL", ""), last_error=self.last_error,
                  snapshots={d: (u and int(time.time() - u)) for d, (_w, u) in self._fetched.items()})
        return st


# On the website LIVE_DATA_URL is set and snapshots are read; poller.py builds its own LiveTracker.
LIVE = RemoteTracker() if os.getenv("LIVE_DATA_URL") else LiveTracker()


# --------------------------------------------------------------------------
# Schedule <-> live comparison
# --------------------------------------------------------------------------
_TIME = re.compile(r"(\d{2}):(\d{2}):(\d{2})")


def _secs(t):
    m = _TIME.match(t)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))


def schedule_times(stops):
    """Per stop: (reference time, departure time) in 'service seconds' (past midnight = +86400)."""
    refs, deps = [], []
    prev = None
    for s in stops:
        seq = ([("arr", s["arr"])] if s.get("arr") else []) \
            + [("plain", p) for p in s.get("plain", [])] \
            + ([("dep", s["dep"])] if s.get("dep") else [])
        vals = {}
        for kind, text in seq:
            v = _secs(text)
            if prev is not None:
                while v < prev - 6 * 3600:
                    v += 86400
            prev = v
            vals.setdefault(kind, []).append(v)
        ref = (vals.get("arr") or vals.get("plain") or vals.get("dep") or [None])[0]
        dep = (vals.get("dep") or [ref])[0]
        refs.append(ref)
        deps.append(dep)
    return refs, deps


def compute_progress(stops, live, tracker=None):
    """
    stops: the run's real stops (dicts with key/station/arr/dep/plain).
    Returns None if this live train does not look like it is running this timetable run, else
        {"rows": [per stop dicts], "delay": seconds|None, "pos": index|None,
         "location": live location text}
    """
    n = len(stops)
    refs, deps = schedule_times(stops)
    names = [norm_name(s.get("key") or s.get("station", "")) for s in stops]

    def best_index(name, t, want_dep=False):
        cands = [i for i in range(n) if refs[i] is not None and names_match(name, names[i])]
        if not cands:
            return None
        base = deps if want_dep else refs
        return min(cands, key=lambda i: abs(wrapdiff(t, base[i] if base[i] is not None else refs[i])))

    actual = {}                                    # stop index -> (clock secs, diff secs, "at"/"left")
    unmatched = []
    for st_name, rec in live.passed.items():
        if rec["at"] is not None:
            clock, kind = rec["at"], "at"
        elif rec["left"] is not None:
            clock, kind = rec["left"], "left"
        else:
            continue
        i = best_index(st_name, clock, want_dep=(kind == "left"))
        if i is None:
            unmatched.append(st_name)
            continue
        basis = deps[i] if kind == "left" else refs[i]
        diff = wrapdiff(clock, basis)
        if abs(diff) > 3 * 3600:
            continue                               # nowhere near the schedule: a different run
        if i not in actual or abs(diff) < abs(actual[i][1]):
            actual[i] = (clock, diff, kind)

    pos = None
    if live.loc and live.last_obs is not None:
        kind, a_name, _b, _p = live.loc
        i = best_index(a_name, live.last_obs)
        if i is not None and abs(wrapdiff(live.last_obs, refs[i])) <= 3 * 3600:
            pos = i - 1 if kind == "approaching" else i
    if pos is None and actual:
        pos = max(actual)
    if pos is None and not actual:
        return None

    if tracker is not None and unmatched and (actual or pos is not None):
        # this run does match the live train, yet some stations it reported have no WTT equivalent:
        # a spelling difference to add to STATION_ALIASES (shown by /api/live/status)
        for st_name in unmatched:
            tracker.unmatched_stations[st_name] = tracker.unmatched_stations.get(st_name, 0) + 1

    with_actual = [i for i in actual if pos is None or i <= pos] or list(actual)
    delay = actual[max(with_actual)][1] if with_actual else None

    rows = []
    for i in range(n):
        passed = pos is not None and i <= pos
        row = {"i": i, "passed": passed, "actual": None, "delay": None, "expected": None}
        if i in actual:
            clock, diff, kind = actual[i]
            row.update(actual=clock, delay=diff, kind=kind)
        if refs[i] is not None:
            if i in actual:
                row["expected"] = refs[i] + actual[i][1]
            elif not passed:
                row["expected"] = refs[i] + (delay or 0)
        rows.append(row)
    return {"rows": rows, "delay": delay, "pos": pos, "location": live.location,
            "age": round(time.time() - live.wall)}
