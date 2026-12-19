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

# A live train is matched to a timetable run by LINE + TIMETABLE NUMBER + TRIP NUMBER (all three).
# The WTT sometimes prints a letter after the number (324D, 74D); with this True that letter is ignored
# so "324D" in the WTT matches SetNo "324" in Trackernet. Set False to demand an exact match.
MATCH_IGNORE_TRAIN_SUFFIX = True
NO_LONGER_LIVE_AFTER = 600  # seconds without a sighting before a train is labelled "no longer live"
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


def pretty_json(obj):
    """Indented JSON where small inner objects/lists stay on one line (readable, not huge)."""
    text = json.dumps(obj, indent=2, ensure_ascii=False)
    collapse = lambda m: re.sub(r"\s*\n\s*", " ", m.group(0))
    text = re.sub(r"\{[^{}\[\]]*\}", collapse, text)
    return re.sub(r"\[[^{}\[\]]*\]", collapse, text)


def fmt_delay(diff):
    """OT / 3L / 2E ; '-' when unknown."""
    if diff is None:
        return "-"
    if abs(diff) < OT_SECONDS:
        return "OT"
    mins = int(abs(diff) / 60 + 0.5)
    return f"{mins}{'L' if diff > 0 else 'E'}"


def norm_train(no):
    """Timetable number used for matching ('' = no number, never matches)."""
    no = re.sub(r"[^0-9A-Za-z]", "", str(no or "")).upper()
    if MATCH_IGNORE_TRAIN_SUFFIX:
        no = re.sub(r"[A-Z]+$", "", no)
    no = no.lstrip("0")
    return no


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


def parse_location(text, raw=False):
    """-> (kind, station_a, station_b, platform); kind is at/approaching/between/departed.
    With raw=True the station names are returned as Trackernet spelt them."""
    text = (text or "").strip()
    f = (lambda x: x.strip()) if raw else norm_name
    m = LOC_BETWEEN.match(text)
    if m:
        return ("between", f(m.group(1)), f(m.group(2)), "")
    m = LOC_AT.match(text)
    if m:
        return ("at", f(m.group(1)), "", m.group(2) or "")
    m = LOC_APPROACH.match(text)
    if m:
        return ("approaching", f(m.group(1)), "", "")
    m = LOC_DEPARTED.match(text)
    if m:
        return ("departed", f(m.group(1)), "", "")
    return None


class LiveTrain:
    __slots__ = ("train_id", "date", "line_name", "set_no", "trip_no", "dest", "location", "loc",
                 "last_obs", "wall", "passed", "seq", "first_wall", "names", "raw_set", "lcid",
                 "leading_car", "dest_code", "input_dest", "first_obs", "tracks", "locs",
                 "sightings", "nseen", "last_sig")

    def __init__(self, train_id, date, line_name, set_no, trip_no):
        self.train_id, self.date = train_id, date
        self.line_name, self.set_no, self.trip_no = line_name, set_no, trip_no
        self.raw_set = set_no
        self.dest = self.location = self.lcid = self.leading_car = self.dest_code = self.input_dest = ""
        self.loc = None
        self.last_obs = self.first_obs = None   # Trackernet clock (secs since midnight)
        self.wall = self.first_wall = time.time()
        self.passed = {}              # station norm -> {"at": secs|None, "left": secs|None, "pfm": str} (first-seen order)
        self.names = {}               # station norm -> name as Trackernet spells it
        self.tracks = []              # [clock text, track code, location] each time the track code changes
        self.locs = []                # [clock text, location] each time the location changes
        self.sightings = []           # everything Trackernet said, whenever something changed
        self.nseen = 0
        self.last_sig = None
        self.seq = 0                  # bumps whenever something changes (cache key)

    def route_rows(self):
        return [[self.names.get(k, k), v["at"], v["left"], v["pfm"]] for k, v in self.passed.items()]


class _Snapshot:
    """Frozen copy of a LiveTrain, so a search never reads it while the poller is changing it."""
    def __init__(self, lt):
        self.train_id, self.date, self.seq = lt.train_id, lt.date, lt.seq
        self.passed = {k: dict(v) for k, v in lt.passed.items()}
        self.loc, self.location = lt.loc, lt.location
        self.last_obs, self.wall = lt.last_obs, lt.wall


# attributes that identify a sighting; a new log entry is written only when one of them changes
_SIG_KEYS = ("Location", "TrackCode", "Destination", "DestCode", "InputDest", "IsStalled",
             "Direction", "TripNo", "SetNo", "LCID", "LeadingCarNo")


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
        """Parse one Trackernet PredictionDetailed response and record every train in it."""
        root = ET.fromstring(xml_bytes)
        updates, cur, st, pl = 0, None, {}, {}
        with self._lock:
            date_str = service_date_now().isoformat()
            bucket = self._bucket(date_str)
            for el in root.iter():                      # document order: S, then its P, then its T
                tag = el.tag.rsplit("}", 1)[-1]
                if tag == "S":
                    cur = parse_clock(el.attrib.get("CurTime", ""))
                    st = {"station_code": el.attrib.get("Code", ""), "station": el.attrib.get("N", ""),
                          "feed_time": el.attrib.get("CurTime", ""), "message": el.attrib.get("Mess", "")}
                    pl = {}
                elif tag == "P":
                    pl = {"platform": el.attrib.get("N", ""), "platform_num": el.attrib.get("Num", ""),
                          "platform_track_code": el.attrib.get("TrackCode", ""),
                          "next_train": el.attrib.get("NextTrain", "")}
                elif tag == "T" and cur is not None:
                    if self._update_train(bucket, date_str, el.attrib, cur, {**st, **pl}):
                        updates += 1
            self.last_ingest = time.time()
        return updates

    def _update_train(self, bucket, date_str, a, cur, feed):
        train_id = a.get("TrainId", "").strip()
        line_name = LINE_CODE_TO_NAME.get(a.get("LN", "").strip().upper())
        set_no, trip = norm_train(a.get("SetNo", "")), norm_trip(a.get("TripNo", ""))
        if not train_id or not line_name or not set_no:
            return False
        lt = bucket["trains"].get(train_id)
        if lt is None:
            lt = bucket["trains"][train_id] = LiveTrain(train_id, date_str, line_name, set_no, trip)
            lt.first_obs, lt.raw_set = cur, a.get("SetNo", "").strip()
        # ignore a sighting older than one we already processed (same train in several feeds)
        if lt.last_obs is not None and -120 < wrapdiff(cur, lt.last_obs) < 0:
            return False
        clock = feed.get("feed_time", "")
        loc_text = a.get("Location", "").strip()
        loc, raw_loc = parse_location(loc_text), parse_location(loc_text, raw=True)
        changed = (loc_text != lt.location) or (trip != lt.trip_no)
        lt.nseen += 1
        lt.trip_no, lt.dest = trip or lt.trip_no, a.get("Destination", "").strip()
        lt.lcid, lt.leading_car = a.get("LCID", lt.lcid), a.get("LeadingCarNo", lt.leading_car)
        lt.dest_code, lt.input_dest = a.get("DestCode", lt.dest_code), a.get("InputDest", lt.input_dest)
        if loc_text != lt.location:
            lt.locs.append([clock, loc_text])
        track = a.get("TrackCode", "").strip()
        if track and (not lt.tracks or lt.tracks[-1][1] != track):
            lt.tracks.append([clock, track, loc_text])
        sig = tuple(a.get(k, "") for k in _SIG_KEYS)
        if sig != lt.last_sig:                         # keep the file size sane: log changes only
            lt.last_sig = sig
            lt.sightings.append({"t": clock, "feed": dict(feed), "trackernet": dict(a)})
            changed = True
        lt.location, lt.loc, lt.last_obs, lt.wall = loc_text, loc, cur, time.time()
        if loc:
            kind, a_name, _b, pfm = loc
            if kind == "at" and not pfm and feed.get("platform_num") and \
                    names_match(norm_name(feed.get("station", "")), a_name):
                pfm = feed["platform_num"]          # reported by that station's own platform feed
            lt.names.setdefault(a_name, raw_loc[1])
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

    # ---- files: compact snapshot (website) and full log (archive + poller resume) --------
    def export_day(self, date_str):
        """Compact snapshot the website downloads."""
        with self._lock:
            trains = [[t.train_id, t.line_name, t.set_no, t.trip_no, t.dest, t.location,
                       t.last_obs, round(t.wall), t.route_rows(), t.raw_set]
                      for t in self._bucket(date_str)["trains"].values()]
        return {"v": 2, "date": date_str, "updated": int(time.time()), "trains": trains}

    def export_full(self, date_str):
        """Everything recorded for one date, one readable object per train."""
        with self._lock:
            trains = []
            for t in sorted(self._bucket(date_str)["trains"].values(), key=lambda x: (x.first_wall, x.train_id)):
                trains.append({
                    "train_id": t.train_id, "line": t.line_name, "timetable_number": t.raw_set,
                    "trip_number": t.trip_no, "match_key": f"{t.line_name} / {t.set_no} / {t.trip_no}",
                    "lcid": t.lcid, "leading_car": t.leading_car, "destination": t.dest,
                    "dest_code": t.dest_code, "input_dest": t.input_dest,
                    "first_seen": fmt_clock(t.first_obs), "last_seen": fmt_clock(t.last_obs),
                    "first_seen_epoch": round(t.first_wall), "last_seen_epoch": round(t.wall),
                    "times_seen": t.nseen, "last_location": t.location,
                    "route": [{"station": n, "arrived": fmt_clock(at) or None, "departed": fmt_clock(lf) or None,
                               "platform": pf or None} for n, at, lf, pf in t.route_rows()],
                    "track_codes": [{"t": c, "track_code": k, "location": loc} for c, k, loc in t.tracks],
                    "locations": [{"t": c, "location": loc} for c, loc in t.locs],
                    "sightings": list(t.sightings),
                })
        return {"v": 2, "date": date_str, "generated_epoch": int(time.time()),
                "train_count": len(trains), "trains": trains}

    def _build(self, date_str, items):
        trains, by_key = {}, {}
        for t in items:
            trains[t.train_id] = t
            by_key.setdefault((t.line_name, t.set_no, t.trip_no), []).append(t)
        for runs in by_key.values():
            runs.sort(key=lambda x: x.wall, reverse=True)       # newest first
        with self._lock:
            self.dates[date_str] = {"trains": trains, "by_key": by_key}
            self.progress_cache = {k: v for k, v in self.progress_cache.items() if k[2] != date_str}

    def import_day(self, payload):
        """Load a compact snapshot (website side)."""
        date_str, version, items = payload["date"], int(payload.get("updated", 0)), []
        for row in payload["trains"]:
            tid, line, set_no, trip, dest, loc, last_obs, wall, route = row[:9]
            lt = LiveTrain(tid, date_str, line, set_no, trip)
            lt.raw_set = row[9] if len(row) > 9 else set_no
            lt.dest, lt.location, lt.loc = dest or "", loc or "", parse_location(loc or "")
            lt.last_obs, lt.wall, lt.first_wall, lt.seq = last_obs, wall or 0, wall or 0, version
            for name, at, left, pfm in route:
                k = norm_name(name)
                lt.names[k] = name
                lt.passed[k] = {"at": at, "left": left, "pfm": pfm}
            items.append(lt)
        self._build(date_str, items)

    def import_full(self, payload):
        """Resume from a full log (poller restarts / hand-over keep every detail)."""
        date_str, items = payload["date"], []
        for d in payload["trains"]:
            lt = LiveTrain(d["train_id"], date_str, d["line"], norm_train(d["timetable_number"]), d["trip_number"])
            lt.raw_set, lt.lcid, lt.leading_car = d["timetable_number"], d["lcid"], d["leading_car"]
            lt.dest, lt.dest_code, lt.input_dest = d["destination"], d["dest_code"], d["input_dest"]
            lt.first_obs, lt.last_obs = parse_clock(d["first_seen"]), parse_clock(d["last_seen"])
            lt.first_wall, lt.wall, lt.nseen = d["first_seen_epoch"], d["last_seen_epoch"], d["times_seen"]
            lt.location, lt.loc = d["last_location"], parse_location(d["last_location"])
            for r in d["route"]:
                k = norm_name(r["station"])
                lt.names[k] = r["station"]
                lt.passed[k] = {"at": parse_clock(r["arrived"] or ""), "left": parse_clock(r["departed"] or ""),
                                "pfm": r["platform"] or ""}
            lt.tracks = [[x["t"], x["track_code"], x["location"]] for x in d["track_codes"]]
            lt.locs = [[x["t"], x["location"]] for x in d["locations"]]
            lt.sightings = d["sightings"]
            lt.last_sig = tuple(lt.sightings[-1]["trackernet"].get(k, "") for k in _SIG_KEYS) if lt.sightings else None
            lt.seq = 1
            items.append(lt)
        self._build(date_str, items)

    # ---- lookups -----------------------------------------------------------------------------
    def trains_for(self, date_str):
        with self._lock:
            return list(self._bucket(date_str)["trains"].values())

    def get_train(self, date_str, train_id):
        with self._lock:
            return self._bucket(date_str)["trains"].get(train_id)

    def find_all(self, line_name, train_no, trip, date_str):
        """Live trains seen on this date with this line + timetable number + trip number."""
        trip = norm_trip(trip)
        if not trip or trip == "0":
            return []                       # no trip number: never matched
        with self._lock:
            b = self._bucket(date_str)
            return list(b["by_key"].get((line_name, norm_train(train_no), trip), []))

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
