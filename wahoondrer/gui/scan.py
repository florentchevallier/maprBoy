"""Look into the user's export folders (Wandrer KMZ/KML, Squadrats KML).

Reading a big Wandrer export takes seconds, so results are cached on disk
(cache.json in the app's own folder, wahoondrer/home.py; keyed by path + modification time + size) and the
reading runs in a background thread that reports its progress.
"""
import json
import math
import os
import re
import threading
import time
import urllib.parse
import urllib.request
import zipfile

from wahoondrer import home
from wahoondrer.kmz import read_export
from wahoondrer.tiles import tiles_for_bbox

CACHE_PATH = home.path("cache.json")
USER_AGENT = "maprBoy/0.1 (local tool for personal use)"
HUB_CELL = 0.05          # degrees: grid used to find where the rides are concentrated

_lock = threading.Lock()
_cache = None            # {"exports": {key: info}, "places": {"lat,lon": name}}


# ----------------------------------------------------------------- cache
def _data():
    global _cache
    if _cache is None:
        try:
            with open(CACHE_PATH, encoding="utf-8") as f:
                _cache = json.load(f)
        except (OSError, ValueError):
            _cache = {}
        _cache.setdefault("exports", {})
        _cache.setdefault("places", {})
    return _cache


def _save():
    try:
        os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
        tmp = CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_data(), f)
        os.replace(tmp, CACHE_PATH)
    except OSError:
        pass


def _key(path):
    st = os.stat(path)
    return f"{path}|{int(st.st_mtime)}|{st.st_size}"


def _files(folder, exts):
    folder = os.path.expanduser(folder or "")
    if not os.path.isdir(folder):
        return []
    return sorted(os.path.join(folder, n) for n in os.listdir(folder)
                  if n.lower().endswith(exts) and not n.startswith(".")
                  and os.path.isfile(os.path.join(folder, n)))


# --------------------------------------------------------------- reading
def _hub(exp):
    """Centre of the densest 0.05-degree cell of the ridden roads: where the user rides most."""
    segs = [s for s in exp.segments.values() if s.state == "visited"] or list(exp.segments.values())
    cells = {}
    for s in segs:
        x, y = s.coords[0]
        k = (math.floor(x / HUB_CELL), math.floor(y / HUB_CELL))
        cells[k] = cells.get(k, 0) + 1
    if not cells:
        return None
    (kx, ky), _ = max(cells.items(), key=lambda kv: kv[1])
    return [round((kx + .5) * HUB_CELL, 4), round((ky + .5) * HUB_CELL, 4)]


def describe_export(path):
    """Read one Wandrer export and summarise it (cached until the file changes)."""
    with _lock:
        hit = _data()["exports"].get(_key(path))
    if hit:
        return hit
    st = os.stat(path)
    info = {"name": os.path.basename(path), "path": path, "size": st.st_size}
    try:
        exp = read_export(path)
        segs = list(exp.segments.values())
        ts = exp.timestamp
        info.update(
            activity=exp.activity, timestamp=ts,
            date=f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}" if ts else time.strftime("%Y-%m-%d", time.localtime(st.st_mtime)),
            traveled=sum(1 for s in segs if s.state == "visited"),
            untraveled=sum(1 for s in segs if s.state == "unvisited" and not s.unpaved),
            unpaved=sum(1 for s in segs if s.state == "unvisited" and s.unpaved),
            boundaries=len(exp.boundaries),
            bbox=list(exp.bbox) if segs else None,
            hub=_hub(exp),
            tiles=[list(t) for t in tiles_for_bbox(*exp.bbox)] if segs else [])
    except Exception as exc:  # unreadable file: report it, do not crash the page
        info["error"] = str(exc)
    with _lock:
        _data()["exports"][_key(path)] = info
        _save()
    return info


def cached_info(path):
    with _lock:
        return _data()["exports"].get(_key(path))


def scan_wandrer(folder):
    """Infos of the exports found in the folder. Files not read yet are flagged 'pending'."""
    out = []
    for p in _files(folder, (".kmz", ".kml")):
        info = cached_info(p)
        out.append(info or {"name": os.path.basename(p), "path": p, "pending": True,
                            "size": os.path.getsize(p)})
    return sorted(out, key=lambda i: (i.get("timestamp", ""), i["name"]), reverse=True)


# ------------------------------------------------------- place names
_last_request = [0.0]
_offline_until = [0.0]     # after a failed lookup, do not try again for a while
# Nominatim allows one request a second. The town of a dropped export and those of the background reading were asked
# from two threads at once: a refused request stopped the lookups for 10 minutes and the dropped file was named
# without its town (seen in November 2026). Requests now wait for each other.
_nominatim = threading.Lock()


def known_place(lon, lat):
    """The town already found for this point (no request), or None when it was never looked up."""
    with _lock:
        return _data()["places"].get(f"{lat:.2f},{lon:.2f}")


def lookup_place(lon, lat):
    """Nearest town name from OpenStreetMap's Nominatim (politeness: 1 request/second, cached)."""
    key = f"{lat:.2f},{lon:.2f}"
    with _lock:
        if key in _data()["places"]:
            return _data()["places"][key]
    with _nominatim:
        with _lock:                               # found by the other thread while this one waited
            if key in _data()["places"]:
                return _data()["places"][key]
        if time.time() < _offline_until[0]:
            return None
        wait = 1.1 - (time.time() - _last_request[0])
        if wait > 0:
            time.sleep(wait)
        url = "https://nominatim.openstreetmap.org/reverse?" + urllib.parse.urlencode(
            {"format": "jsonv2", "zoom": 10, "accept-language": "en", "lat": lat, "lon": lon})
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=6) as r:
                addr = json.load(r).get("address", {})
        except Exception:
            _offline_until[0] = time.time() + 600     # offline or refused: retry in 10 minutes
            return None
        finally:
            _last_request[0] = time.time()
    name = next((addr[k] for k in ("city", "town", "village", "municipality", "county", "state")
                 if addr.get(k)), None)
    with _lock:
        _data()["places"][key] = name or ""
        _save()
    return name or ""


# ------------------------------------------------------ background scan
class Scanner:
    """Reads the pending exports in a thread; the page polls `status()`."""

    def __init__(self):
        self.lock = threading.Lock()
        self._state = {"running": False, "done": 0, "total": 0, "current": "", "phase": ""}

    def status(self):
        with self.lock:
            return dict(self._state)

    def start(self, folder, geocode=True, after=None, may_move=lambda: True):
        """after(): called once the exports are read (before the town names are looked up). may_move(): False while
        a run reads the exports, so that no file is renamed under it."""
        with self.lock:
            if self._state["running"]:
                return False
            self._state = {"running": True, "done": 0, "total": 0, "current": "", "phase": "reading"}
        threading.Thread(target=self._run, args=(folder, geocode, after, may_move), daemon=True).start()
        return True

    def _set(self, **kw):
        with self.lock:
            self._state.update(kw)

    def _run(self, folder, geocode, after=None, may_move=lambda: True):
        try:
            files = _files(folder, (".kmz", ".kml"))
            pending = [p for p in files if cached_info(p) is None]
            self._set(total=len(pending))
            for i, p in enumerate(pending, 1):
                self._set(current=f"{os.path.basename(p)} ({os.path.getsize(p) // 1024 // 1024 or 1} MB)", done=i - 1)
                describe_export(p)
            self._set(done=len(pending), current="")
            if after:
                try:
                    after()
                except Exception:          # tidying the folder must never stop the reading
                    pass
                files = _files(folder, (".kmz", ".kml"))
            if not geocode:                       # lookup off: only the towns already known (no request)
                for p in files:
                    info = cached_info(p)
                    if info and info.get("hub") and info.get("place") is None:
                        place = known_place(*info["hub"])
                        if place is not None:
                            with _lock:
                                info["place"] = place
                                _save()
            if geocode:
                todo = [cached_info(p) for p in files]
                todo = [i for i in todo if i and i.get("hub") and i.get("place") is None]
                if todo:
                    self._set(phase="places", total=len(todo), done=0)
                for n, info in enumerate(todo, 1):
                    self._set(current=info["name"], done=n - 1)
                    place = lookup_place(*info["hub"])
                    if place is None and time.time() < _offline_until[0]:
                        break
                    if place is not None:
                        with _lock:
                            info["place"] = place
                            _save()
                self._set(done=len(todo), current="")
            for p in _files(folder, (".kmz", ".kml")):            # dropped while the town was not known
                info = cached_info(p)
                if info and may_move():
                    try:
                        add_town(info)
                    except OSError:
                        pass
        finally:
            self._set(running=False, phase="")


# ------------------------------------------------------ dropped files
def slug(text):
    """Letters, digits and '-' only (no spaces or accents), as the tile label files: 'München' -> 'Munchen'."""
    import unicodedata
    ascii_text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9]+", "-", ascii_text).strip("-")[:40]


def export_file_name(timestamp, place, activity, ext):
    """'wandrer-2026-10-21-Munchen-foot.kmz' from the date written in the export (YYYYMMDD-...), the town and the
    type; a missing part is left out."""
    ts = timestamp or ""
    date = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}" if re.match(r"\d{8}", ts) else time.strftime("%Y-%m-%d")
    parts = ["wandrer", date, slug(place), slug(activity)]
    return "-".join(p for p in parts if p) + ext.lower()


def free_name(folder, name):
    """name, or name-2, name-3... so that no file of the folder is ever replaced."""
    stem, ext = os.path.splitext(name)
    candidate, n = name, 2
    while os.path.exists(os.path.join(folder, candidate)):
        candidate, n = f"{stem}-{n}{ext}", n + 1
    return candidate


def same_file_in(folder, path, exts):
    """Name of a file of the folder with exactly the same content as path, else None."""
    import filecmp
    size = os.path.getsize(path)
    for other in _files(folder, exts):
        if os.path.abspath(other) != os.path.abspath(path) and os.path.getsize(other) == size \
                and filecmp.cmp(other, path, shallow=False):
            return os.path.basename(other)
    return None


def add_town(info):
    """A dropped export named before its town was known (wandrer-<date>-<type>.kmz, see export_file_name) gets the
    town in its name once it is found; its cached reading follows it. Returns the new path, or None."""
    p, place = info.get("path") or "", info.get("place")
    if not place or not os.path.isfile(p):
        return None
    folder, base = os.path.split(p)
    ext = os.path.splitext(base)[1]
    if not info.get("timestamp") or base != export_file_name(info["timestamp"], "", info.get("activity"), ext):
        return None
    name = export_file_name(info["timestamp"], place, info.get("activity"), ext)
    if name == base:                                   # a town without Latin letters: nothing to add
        return None
    new = os.path.join(folder, free_name(folder, name))
    old_key = _key(p)
    os.rename(p, new)
    with _lock:
        entry = _data()["exports"].pop(old_key, None)
        if entry is not None:
            entry.update(path=new, name=os.path.basename(new))
            _data()["exports"][_key(new)] = entry
            _save()
    return new


def name_dropped_export(path, geocode):
    """The name a dropped Wandrer export gets (see export_file_name); its original name when it cannot be read."""
    try:
        exp = read_export(path)
    except Exception:
        return None
    place = ""
    hub = _hub(exp) if exp.segments else None
    if hub:          # a town already known is used even when the online lookup is off: it needs no request
        place = (lookup_place(*hub) if geocode else known_place(*hub)) or ""
    return export_file_name(exp.timestamp, place, exp.activity, os.path.splitext(path)[1])


# --------------------------------------------------------------- others
def export_kind(path):
    """"wandrer", "squadrats" or None, from the start of the file (the first .kml of a .kmz): a Wandrer export is
    named "Wandrer Export ..." in its document, a Squadrats export has a placemark named "squadrats". The name of
    the file does not count: a Squadrats file renamed by hand was taken for a Wandrer export (December 2026)."""
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as z:
                kml = next((n for n in z.namelist() if n.lower().endswith(".kml")), None)
                if not kml:
                    return None
                with z.open(kml) as f:
                    head = f.read(8192)
        else:
            with open(path, "rb") as f:
                head = f.read(8192)
    except (OSError, zipfile.BadZipFile):
        return None
    text = head.decode("utf-8", "replace").lower()
    if "<name>wandrer export" in text:
        return "wandrer"
    if "<name>squadrats</name>" in text:
        return "squadrats"
    return None


def squadrats_files(folder):
    """Squadrats KML files, most recent first (date in the name, else file date)."""
    out = []
    for p in _files(folder, (".kml",)):
        m = re.search(r"(\d{4})-?(\d{2})-?(\d{2})", os.path.basename(p))
        date = "-".join(m.groups()) if m else time.strftime("%Y-%m-%d", time.localtime(os.path.getmtime(p)))
        out.append({"name": os.path.basename(p), "path": p, "date": date,
                    "size": os.path.getsize(p), "_sort": (date, os.path.getmtime(p))})
    out.sort(key=lambda i: i["_sort"], reverse=True)
    for i in out:
        del i["_sort"]
    return out


def list_dir(path):
    """Sub-folders of a folder (for the page's own folder browser, used if the native dialog fails)."""
    path = os.path.abspath(os.path.expanduser(path or "~"))
    if not os.path.isdir(path):
        path = os.path.expanduser("~")
    try:
        names = sorted(n for n in os.listdir(path)
                       if not n.startswith(".") and os.path.isdir(os.path.join(path, n)))
    except OSError:
        names = []
    parent = os.path.dirname(path)
    return {"path": path, "parent": parent if parent != path else None, "dirs": names}
