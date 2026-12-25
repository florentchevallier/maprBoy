"""The local web server. It only listens on 127.0.0.1 and runs the project's own scripts."""
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .. import contour, devcopy, gztiles, home, ondevice, poi_config, update
from ..garmin import device as garmin_device
from . import jobs, native, organise, regions, scan, settings

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
JOB = jobs.Job()
SCANNER = scan.Scanner()
DOWNLOADER = regions.Downloader()
MAX_UPLOAD = 1 << 30      # 1 GB


def effective_activity(s, infos):
    """bike / foot / combined to use: the type chosen for this device, else the type of the newest export.
    'any' (all types mixed) is Pro only; it returns ''."""
    act = s["activity"]
    pole = ((s.get("ui") or {}).get("sections") or {}).get("wandrer")       # the Wandrer block may be Pro on its own
    if act == "any" and (pole if pole in ("simple", "pro") else s["mode"]) == "pro":
        return ""
    if act in settings.ACTIVITIES:
        return act
    for i in infos:                          # infos are sorted newest first
        if i.get("activity") in settings.ACTIVITIES:
            return i["activity"]
    return "bike"


def annotate(s, infos):
    """Add 'active' (will be used in the run) and 'why' to each info; return the activity used."""
    usable = [i for i in infos if "error" not in i and not i.get("pending")]
    act = effective_activity(s, usable)
    for i in infos:
        if i.get("pending"):
            i["active"], i["why"] = False, "not read yet"
        elif "error" in i:
            i["active"], i["why"] = False, "unreadable"
        elif i["name"] in s["excluded_exports"]:
            i["active"], i["why"] = False, "unticked"
        elif act and i.get("activity") and i["activity"] != act:
            i["active"], i["why"] = False, f"other type ({i['activity']})"
        else:
            i["active"], i["why"] = True, ""
    return act


def pick_squadrats(s, files):
    if s["squadrats"]["file"]:
        for f in files:
            if f["name"] == s["squadrats"]["file"]:
                return f
    return files[0] if files else None


def state(s):
    """Everything the page needs to draw itself (only reads caches: never slow)."""
    infos = scan.scan_wandrer(s["folders"]["wandrer"])
    act = annotate(s, infos)
    sq = scan.squadrats_files(s["folders"]["squadrats"])
    chosen = pick_squadrats(s, sq)
    return {"settings": s, "exports": infos, "activity_used": act,
            "activities": sorted({i["activity"] for i in infos if i.get("activity")}),
            "pending": sum(1 for i in infos if i.get("pending")),
            "squadrats": sq, "squadrats_used": chosen["name"] if chosen else "",
            "dev_copy": update.current() is None,
            "archived": organise.last(), "archive_count": len(organise.archived_exports(s["folders"]["wandrer"])),
            "organise_kept": organise.kept_count(s["folders"]["wandrer"], s.get("organise_keep") or []),
            "squadrats_unused": len(organise.unused_squadrats(sq, s["squadrats"]["file"])),
            "scan": SCANNER.status(), "job": JOB.snapshot(0), "env": jobs.check_environment(),
            "garmin_missing": jobs.garmin_missing(s) if s.get("device") == "garmin" else [],
            "karoo_missing": jobs.karoo_missing(s) if s.get("device") == "karoo" else []}


def poi_catalog():
    """The POIs the page offers (config/poi-rules.json) and the icons that can be chosen."""
    paths = poi_config.Paths()
    pois = []
    for p in poi_config.read_rules():
        pois.append({"id": poi_config.poi_id(p), "key": p["key"], "value": p["value"],
                     "label": p.get("label") or poi_config.poi_id(p), "zoom": p["zoom"],
                     "size": p.get("size"), "icon": p["icon"], "enabled": p.get("enabled", True),
                     "variants": [{"tag": v["tag"], "value": v["value"], "icon": v["icon"],
                                   "label": v.get("label") or f'{v["tag"]} = {v["value"]}'} for v in p.get("variants", [])],
                     "hide_if": p.get("hide_if", {}), "only_if": p.get("only_if", {}),
                     "group": p.get("group", ""), "group_label": p.get("group_label", "")})
    return {"pois": pois, "icons": poi_config.library_icons(paths.icon_dir),
            "shapes": list(poi_config.SHAPES), "colors": list(poi_config.COLORS),
            "zoom_min": poi_config.ZOOM_MIN, "zoom_max": poi_config.ZOOM_MAX}


def is_junk(name):
    """Files the operating system adds on its own (.DS_Store, ._x, Thumbs.db, desktop.ini...): never offered."""
    return name.startswith(".") or name.lower() in ("thumbs.db", "ehthumbs.db", "desktop.ini")


def results(out, fmt="lzma"):
    """What a build left in the output folder: the files to copy to the device (theme, then tiles).
    fmt "gz": the files of Output/wahoondrer_maps_gz/ (.map.gz tiles, cfg file), laid out like the device."""
    out = os.path.abspath(os.path.expanduser(out or ""))
    is_gz = fmt == "gz"
    maps = os.path.join(out, gztiles.DIR if is_gz else "wahoondrer_maps", "maps")
    names_dir = os.path.join(out, "wahoondrer_maps", "maps", "tiles", "8")      # the place names (.txt) stay there
    tile_ext = (".map.gz",) if is_gz else (".map.lzma", ".map.lzma.17")

    def entry(path):
        return {"name": os.path.basename(path), "size": os.path.getsize(path),
                "rel": os.path.relpath(path, out).replace(os.sep, "/")}

    res = {"out": out, "theme": None, "tiles": [], "last_run": None, "format": "gz" if is_gz else "lzma"}
    if is_gz:
        cfg = os.path.join(out, gztiles.DIR, gztiles.CFG)
        res["gz"] = {"dir": os.path.join(out, gztiles.DIR), "cfg": entry(cfg) if os.path.isfile(cfg) else None,
                     "missing": gztiles.missing(out)}
    try:                                    # written by build_tiles.py at the end of each run
        with open(os.path.join(out, "last_run.json"), encoding="utf-8") as f:
            res["last_run"] = json.load(f)
    except (OSError, ValueError):
        pass
    try:
        with open(os.path.join(out, "tiles_info.json"), encoding="utf-8") as f:
            info = json.load(f)
    except (OSError, ValueError):
        info = {}
    lr = res["last_run"] or {}
    last_x = {str(k).split("/")[0] for k in lr.get("selected", [])}
    built = set(lr.get("built", []))
    theme = os.path.join(maps, "vtm-elemnt")
    if os.path.isdir(theme):
        icons = os.path.join(theme, "icons")
        res["theme"] = {"dir": theme, "icons_dir": icons, "new": bool(lr.get("theme_new")),
                        "files": [entry(os.path.join(theme, f)) for f in sorted(os.listdir(theme))
                                  if not is_junk(f) and os.path.isfile(os.path.join(theme, f))],
                        "icons": [entry(os.path.join(icons, f)) for f in sorted(os.listdir(icons))
                                  if f.endswith(".svg") and not is_junk(f)] if os.path.isdir(icons) else []}
    tiles = os.path.join(maps, "tiles", "8")
    if os.path.isdir(tiles):
        for x in sorted((d for d in os.listdir(tiles) if d.isdigit()), key=int):
            xdir = os.path.join(tiles, x)
            labels = {}
            files = []
            ndir = os.path.join(names_dir, x)
            for f in sorted(os.listdir(ndir)) if os.path.isdir(ndir) else []:
                m = re.match(r"^(\d+)(?: - |_)(.*)\.txt$", f)
                if m and not is_junk(f):
                    labels[m.group(1)] = m.group(2)
            for f in sorted(os.listdir(xdir)):
                if not is_junk(f) and f.endswith(tile_ext):
                    files.append(entry(os.path.join(xdir, f)))
            items = {}
            for fe in files:
                y = fe["name"].split(".")[0]
                it = items.setdefault(y, {"y": int(y), "label": labels.get(y, ""), "files": [], "new": f"{x}/{y}" in built,
                                          "mtime": 0, "size": 0,
                                          "contour": (info.get(f"{x}/{y}") or {}).get("contour", ""),
                                          "plain": (info.get(f"{x}/{y}") or {}).get("wandrer") is False})
                it["files"].append(fe)
                if fe["name"].endswith((".map.lzma", ".map.gz")):
                    it["size"] = fe["size"]
                    it["mtime"] = int(os.path.getmtime(os.path.join(xdir, fe["name"])))
            res["tiles"].append({"x": int(x), "dir": xdir, "labels": labels, "files": files, "last": x in last_x,
                                 "items": sorted(items.values(), key=lambda i: i["y"])})
    return res


def karoo_results(out):
    """The Karoo maps of Output/karoo/: the map of the last run, then the others (newest first)."""
    out = os.path.abspath(os.path.expanduser(out or ""))
    folder = os.path.join(out, jobs.KAROO_DIR)
    res = {"out": out, "dir": folder, "last": [], "other": []}
    if not os.path.isdir(folder):
        return res
    try:                                    # written by build_karoo.py
        with open(os.path.join(folder, "last_run.json"), encoding="utf-8") as f:
            last = json.load(f).get("map", "")
    except (OSError, ValueError, AttributeError):
        last = ""
    maps = []
    for name in os.listdir(folder):
        path = os.path.join(folder, name)
        if name.startswith("maprboy-") and name.endswith(".map") and os.path.isfile(path):
            maps.append({"name": name, "size": os.path.getsize(path), "mtime": int(os.path.getmtime(path)),
                         "rel": f"{jobs.KAROO_DIR}/{name}"})
    for m in sorted(maps, key=lambda m: -m["mtime"]):
        res["last" if m["name"] == last else "other"].append(m)
    return res


def garmin_results(out):
    """The Garmin maps of Output/garmin/: those of the last run, then the others (newest first)."""
    out = os.path.abspath(os.path.expanduser(out or ""))
    folder = os.path.join(out, jobs.GARMIN_DIR)
    res = {"out": out, "dir": folder, "last": [], "other": []}
    if not os.path.isdir(folder):
        return res
    try:                                    # written by the last step of a Garmin build
        with open(os.path.join(folder, "last_run.json"), encoding="utf-8") as f:
            last = set(json.load(f).get("maps", []))
    except (OSError, ValueError, AttributeError, TypeError):
        last = set()
    maps = []
    for name in os.listdir(folder):
        path = os.path.join(folder, name)
        if name.endswith(".img") and not is_junk(name) and os.path.isfile(path):
            maps.append({"name": name, "size": os.path.getsize(path), "mtime": int(os.path.getmtime(path)),
                         "rel": f"{jobs.GARMIN_DIR}/{name}"})
    for m in sorted(maps, key=lambda m: (-m["mtime"], m["name"])):
        res["last" if m["name"] in last else "other"].append(m)
    return res


def result_file(out, rel):
    """Absolute path of a built file, only inside wahoondrer_maps / wmc_classic / wahoondrer_maps_gz / karoo of the
    output folder."""
    out = os.path.realpath(os.path.expanduser(out or ""))
    full = os.path.realpath(os.path.join(out, rel))
    allowed = [os.path.join(out, d) + os.sep
               for d in ("wahoondrer_maps", "wmc_classic", gztiles.DIR, jobs.KAROO_DIR, jobs.GARMIN_DIR)]
    if not out or not any(full.startswith(a) for a in allowed) or not os.path.isfile(full):
        return None
    return full


def contour_status():
    """Contour lines need pyhgtmap (installed once with build_tiles.py --setup-contour, or by the installers).
    installed: the page runs from an installation made by the installers (MAPRBOY_HOME is set by its launcher)."""
    return {"pyhgtmap": contour.pyhgtmap_path() is not None, "installed": bool(os.environ.get("MAPRBOY_HOME"))}


def regions_state():
    plan = JOB.plan or {}
    needed = set(plan.get("regions", []))
    down = regions.downloaded()
    have = {r["key"] for r in down}
    for r in down:
        r["needed"] = r["key"] in needed
    missing = [{"key": k, "name": regions.pretty_name(k)} for k in sorted(needed - have)]
    return {"downloaded": down, "missing": missing, "plan_done": bool(plan),
            "catalog_ready": bool(regions.catalog()), "download": DOWNLOADER.status(),
            "max_days": settings.osm_max_days(settings.load())}   # 0 = never renewed


class Handler(BaseHTTPRequestHandler):
    server_version = "maprBoy"

    def log_message(self, fmt, *args):   # keep the terminal quiet
        pass

    # ---- helpers
    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    # ---- GET
    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        try:
            if url.path == "/api/update":           # a newer release? (GitHub asked at most once a day, unless forced)
                force = q.get("force") == ["1"]
                enabled = q["enabled"] == ["1"] if "enabled" in q else settings.load().get("check_updates", True)
                return self._send(200, update.status(enabled=enabled, force=force))
            if url.path == "/api/state":
                return self._send(200, state(settings.load()))
            if url.path == "/api/scan_status":
                return self._send(200, SCANNER.status())
            if url.path == "/api/ls":
                return self._send(200, scan.list_dir(q.get("path", [""])[0]))
            if url.path == "/api/job":
                return self._send(200, JOB.snapshot(int(q.get("since", ["0"])[0])))
            if url.path == "/api/regions":
                return self._send(200, regions_state())
            if url.path == "/api/contour_status":
                return self._send(200, contour_status())
            if url.path == "/api/results":
                s = settings.load()
                if s.get("device") == "karoo":
                    return self._send(200, karoo_results(s["folders"]["out"]))
                if s.get("device") == "garmin":
                    return self._send(200, garmin_results(s["folders"]["out"]))
                fmt = settings.tile_format(s) if s.get("device", "wahoo") == "wahoo" else "lzma"
                return self._send(200, results(s["folders"]["out"], fmt))
            if url.path == "/api/file":
                return self._file(q.get("rel", [""])[0])
            if url.path == "/api/poi_catalog":
                return self._send(200, poi_catalog())
            if url.path.startswith("/poi_icons/"):
                return self._poi_icon(url.path.rsplit("/", 1)[-1])
            if url.path == "/api/osm_data":
                return self._send(200, regions.data_dir_info(settings.load()["folders"]["data"]))
            if url.path in ("/api/region_shapes", "/api/region_tiles"):
                keys = [k for k in q.get("keys", [""])[0].split(",") if k]
                return self._send(200, regions.shapes(keys) if url.path == "/api/region_shapes"
                                  else {"tiles": regions.tiles_of(keys)})
            if url.path == "/api/cfg_file":         # the empty file that switches on the VTM maps (our theme)
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f'attachment; filename="{gztiles.CFG}"')
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if url.path == "/api/garmin_device":    # a Garmin plugged in, as a disk or by MTP
                return self._send(200, garmin_status())
            if url.path == "/api/device":           # adb and the ELEMNT plugged in (automatic copy)
                return self._send(200, devcopy.status((settings.load().get("tools") or {}).get("adb") or ""))
            if url.path == "/api/estimate":
                g = lambda k: q.get(k, [""])[0]
                return self._send(200, {"estimate": jobs.per_tile_estimate(
                    jobs.load_runs(), g("device") or "wahoo", g("skip") == "1", g("contour") == "1")})
            if url.path == "/api/regions_available":
                return self._send(200, {"available": regions.available()})
            return self._static(url.path)
        except Exception as exc:
            return self._send(500, {"error": str(exc)})

    def _file(self, rel):
        full = result_file(settings.load()["folders"]["out"], rel)
        if not full:
            return self._send(404, {"error": "not found"})
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(os.path.getsize(full)))
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % os.path.basename(full).replace('"', ""))
        self.end_headers()
        with open(full, "rb") as f:
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _poi_icon(self, name):
        m = re.match(r"^shape-([a-z]+)-([a-z]+)\.svg$", name)
        try:
            if m:
                data = poi_config.shape_svg(*poi_config.shape_parts(f"shape:{m.group(1)}:{m.group(2)}")).encode("utf-8")
            elif name in poi_config.library_icons(poi_config.Paths().icon_dir):
                data = (poi_config.Paths().icon_dir / name).read_bytes()
            else:
                return self._send(404, {"error": "not found"})
        except (ValueError, OSError):
            return self._send(404, {"error": "not found"})
        self._send(200, data, "image/svg+xml")

    def _static(self, path):
        name = "index.html" if path in ("/", "") else path.lstrip("/")
        full = os.path.realpath(os.path.join(STATIC, name))
        if not full.startswith(os.path.realpath(STATIC) + os.sep) or not os.path.isfile(full):
            return self._send(404, {"error": "not found"})
        with open(full, "rb") as f:
            self._send(200, f.read(), mimetypes.guess_type(full)[0] or "application/octet-stream")

    # ---- POST (the custom header blocks requests coming from other web sites)
    def do_POST(self):
        if self.headers.get("X-Wahoondrer") != "1":
            return self._send(403, {"error": "forbidden"})
        try:
            url = urlparse(self.path)
            if url.path == "/api/upload":
                return self._upload(parse_qs(url.query))
            body = self._body()
            path = url.path
            if path == "/api/settings":
                return self._send(200, {"settings": settings.save(body)})
            if path == "/api/continents":
                return self._continents(body)
            if path in ("/api/run", "/api/plan"):
                return self._run(body, plan=(path == "/api/plan"))
            if path == "/api/cancel":
                JOB.cancel()
                return self._send(200, {"ok": True})
            if path == "/api/update_run":           # the installer in a new terminal window, then this page stops
                problem = update.start_update()
                if problem:
                    return self._send(400, {"error": problem})
                quit_server()
                return self._send(200, {"ok": True})
            if path == "/api/quit":
                quit_server()
                return self._send(200, {"ok": True})
            if path == "/api/restart":                # 🔄 of a development copy: the same program with the code as it is now
                if update.current() is not None:
                    raise jobs.SettingsError("Restart is for a development copy only.")
                if JOB.running():
                    raise jobs.SettingsError("A run is going on: wait for it to end.")
                _RESTART[:] = [True]
                quit_server()
                return self._send(200, {"ok": True})
            if path == "/api/scan":
                s = settings.load()
                folder = s["folders"]["wandrer"]
                tidy = (lambda: JOB.running() or organise.archive_covered(           # never under a run
                    os.path.expanduser(folder), scan.scan_wandrer(folder), keep=s.get("organise_keep") or [])) \
                    if s.get("organise_exports", True) and folder else None
                started = SCANNER.start(folder, s["geocode"], after=tidy, may_move=lambda: not JOB.running())
                return self._send(200, {"started": started})
            if path == "/api/archive":                # the note after an automatic move: ok / undo / undo and never again
                if body.get("action") == "ok":
                    organise.dismiss()
                    return self._send(200, {"ok": True})
                s = settings.load()
                if body.get("action") == "forget":    # the exports put back with Cancel may be archived again
                    s["organise_keep"] = []
                    settings.save(s)
                    return self._send(200, {"ok": True})
                back = organise.undo()
                keep = list(s.get("organise_keep") or [])
                keep += [b for b in back if b not in keep]  # not moved again by that export (a newer one may)
                s["organise_keep"] = keep
                if body.get("action") == "never":
                    s["organise_exports"] = False
                settings.save(s)
                return self._send(200, {"back": [b["name"] for b in back]})
            if path == "/api/trash":                  # 🗑️: the archived Wandrer exports or the unused Squadrats files
                s = settings.load()
                cand = organise.archived_exports(s["folders"]["wandrer"]) if body.get("kind") == "wandrer" else \
                    organise.unused_squadrats(scan.squadrats_files(s["folders"]["squadrats"]), s["squadrats"]["file"])
                if body.get("list"):
                    return self._send(200, {"files": [{"name": f["name"], "size": f["size"]} for f in cand]})
                names, done, failed = set(body.get("names") or []), [], []
                for f in cand:
                    if f["name"] in names:
                        try:
                            organise.to_trash(f["path"])
                            done.append(f["name"])
                        except OSError as exc:
                            failed.append(f"{f['name']}: {exc}")
                return self._send(200, {"trashed": done, "failed": failed})
            if path == "/api/pick_folder":
                try:
                    chosen = native.pick_folder(body.get("prompt", "Choose a folder"), body.get("start", ""))
                    return self._send(200, {"path": chosen})
                except native.NoDialog as exc:
                    return self._send(200, {"unavailable": str(exc)})
            if path == "/api/open_folder":
                native.open_folder(body.get("path", ""))
                return self._send(200, {"ok": True})
            if path == "/api/make_folders":
                paths = settings.make_standard_folders(body.get("base", ""))
                s = settings.load()
                s["folders"].update(paths)
                s["folders"]["data"] = os.path.abspath(os.path.expanduser(body["base"]))
                osm = "skipped"
                try:     # OSM data folder + link for WMC (only when WMC has no data yet)
                    if not os.path.lexists(regions.WMC_DIR):
                        osm = regions.link_data_dir(s["folders"]["data"], False)
                except (OSError, ValueError):
                    pass
                return self._send(200, {"settings": settings.save(s), "osm": osm})
            if path == "/api/regions_download":
                if JOB.running():
                    raise jobs.SettingsError("A job is running: wait for it to finish.")
                how = DOWNLOADER.start(body.get("keys", []), bool(body.get("force")))
                return self._send(200, {"started": True, "queued": how == "queued"})   # queued: after the running one
            if path == "/api/regions_delete":
                if JOB.running() or DOWNLOADER.status()["running"]:
                    raise jobs.SettingsError("A job or a download is running: wait for it to finish.")
                keys = body.get("keys") or [body.get("key", "")]
                if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
                    raise ValueError("Invalid list of regions.")
                freed, n = 0, 0
                for k in keys:
                    try:
                        freed += regions.delete(k)
                        n += 1
                    except ValueError:
                        if len(keys) == 1:
                            raise                 # a single region that is not there: tell the user
                return self._send(200, {"freed": freed, "deleted": n})
            if path == "/api/osm_link":
                if JOB.running() or DOWNLOADER.status()["running"]:
                    raise jobs.SettingsError("A job or a download is running: wait for it to finish.")
                base = settings.load()["folders"]["data"]
                if not base:
                    raise ValueError("Choose or create the data folder first.")
                try:
                    res = regions.link_data_dir(base, bool(body.get("move")))
                except OSError as exc:
                    raise ValueError(f"Cannot create the link: {exc}")
                return self._send(200, {"result": res, "info": regions.data_dir_info(base)})
            if path == "/api/device_copy":
                s = settings.load()
                if s.get("device", "wahoo") == "karoo":
                    JOB.start([jobs.karoo_copy_command(s, "copy")], "copy")
                    return self._send(200, {"started": True})
                if s.get("device") == "garmin":
                    if JOB.running():
                        raise jobs.SettingsError("A job is running: wait for it to finish.")
                    JOB.start([jobs.garmin_copy_command(s, body.get("maps") or [], body.get("target", ""),
                                                        body.get("replace_older") is True)], "copy")
                    return self._send(200, {"started": True})
                if s.get("device", "wahoo") != "wahoo":
                    raise jobs.SettingsError("The automatic copy is for the Wahoo ELEMNT and the Karoo.")
                tiles = body.get("tiles")                # ticked in step 2 (earlier runs too); none: the last run
                JOB.start([jobs.copy_command(s, tiles if isinstance(tiles, list) else None)], "copy")
                return self._send(200, {"started": True})
            if path == "/api/device_maps":          # "What's on my device": read it, or delete our older maps
                return self._send(200, device_maps(body))
            if path == "/api/device_eject":         # Garmin seen as a disk: unmount it before unplugging
                vol = body.get("volume", "")
                if not any(d["path"] == vol for d in garmin_device.disks()):
                    raise jobs.SettingsError("This Garmin is not mounted any more.")
                try:
                    garmin_device.eject(vol)
                except (garmin_device.DeviceError, OSError, subprocess.SubprocessError) as exc:
                    raise jobs.SettingsError(f"Eject: {exc}")
                return self._send(200, {"ejected": vol})
            if path == "/api/device_remove":        # Karoo: our maps, icons and theme rules off the device
                s = settings.load()
                if s.get("device") != "karoo":
                    raise jobs.SettingsError("Taking the maps off is for the Karoo only.")
                if JOB.running():
                    raise jobs.SettingsError("A job is running: wait for it to finish.")
                JOB.start([jobs.karoo_copy_command(s, "remove")], "copy")
                return self._send(200, {"started": True})
            if path == "/api/device_reboot":        # the new maps show after a restart of the ELEMNT
                if JOB.running() and JOB.kind == "copy":
                    raise jobs.SettingsError("Wait for the end of the copy.")
                try:
                    serial = devcopy.reboot((settings.load().get("tools") or {}).get("adb") or "")
                except (devcopy.CopyError, OSError, subprocess.SubprocessError) as exc:
                    raise jobs.SettingsError(str(exc))
                return self._send(200, {"rebooting": serial})
            if path == "/api/gz_prepare":           # write the .map.gz of the tiles already built
                s = settings.load()
                JOB.start([jobs.gz_command(s)], "gz")
                return self._send(200, {"started": True})
            if path == "/api/regions_cancel":
                DOWNLOADER.cancel()
                return self._send(200, {"ok": True})
            return self._send(404, {"error": "not found"})
        except (jobs.SettingsError, ValueError, FileNotFoundError) as exc:
            return self._send(400, {"error": str(exc)})
        except Exception as exc:
            return self._send(500, {"error": str(exc)})

    def _run(self, body, plan):
        s = settings.save(body)
        jobs.require_environment()          # the build would stop at its first import: say why now
        if SCANNER.status()["running"]:
            raise jobs.SettingsError("The exports are still being read: wait a moment.")
        if DOWNLOADER.status()["running"]:
            raise jobs.SettingsError("A region download is running: wait for it to finish.")
        cmds = self._commands(s, plan)
        if s["folders"]["work"]:
            os.makedirs(os.path.expanduser(s["folders"]["work"]), exist_ok=True)
        os.makedirs(os.path.expanduser(s["folders"]["out"]), exist_ok=True)
        JOB.start(cmds, "plan" if plan else "run", notify=bool(s["build"].get("notify", True)),
                  profile=jobs.run_profile(s))
        return self._send(200, {"started": True, "commands": [c[1] for c in cmds]})

    def _continents(self, body):
        """Before a Garmin or Karoo run: the whole continents it would download, so the page asks first.
        Anything that keeps the run from starting gives [] here: the run itself says what is wrong."""
        try:
            s = settings.save(body)
            if s.get("device") not in ("garmin", "karoo"):
                return self._send(200, {"continents": []})
            keys, max_days = jobs.fetch_keys(self._commands(s, False, look_up=False))
            return self._send(200, {"continents": regions.continent_question(keys, max_days)})
        except Exception:
            return self._send(200, {"continents": []})

    def _commands(self, s, plan, look_up=True):
        """[(title, argv), ...] of a run with the settings s (look_up=False: without the place name of a Garmin
        or Karoo map, which reads every extract of the area)."""
        infos = scan.scan_wandrer(s["folders"]["wandrer"])
        annotate(s, infos)
        chosen = [i["path"] for i in infos if i["active"]]
        sq = pick_squadrats(s, scan.squadrats_files(s["folders"]["squadrats"]))
        if s.get("device") == "garmin":
            if plan:
                raise jobs.SettingsError("\"Check first\" is for the Wahoo maps only.")
            cmds = jobs.garmin_commands(s, [i for i in infos if i["active"]], sq["path"] if sq else None, look_up=look_up)
        elif s.get("device") == "karoo":
            if plan:
                raise jobs.SettingsError("\"Check first\" is for the Wahoo maps only.")
            cmds = jobs.karoo_commands(s, [i for i in infos if i["active"]], sq["path"] if sq else None, look_up=look_up)
        else:
            cmds = jobs.build_commands(s, chosen, sq["path"] if sq else None, plan=plan)
        return cmds

    def _upload(self, q):
        """Drag-and-drop: the page sends each dropped file as the raw request body. The file goes to the folder of
        what it is (scan.export_kind: a Wandrer or a Squadrats export), wherever it was dropped on the page."""
        s = settings.load()
        name = os.path.basename(q.get("name", [""])[0].replace("\\", "/"))
        if not name or name.startswith(".") or not name.lower().endswith((".kmz", ".kml")):
            raise ValueError(f"Only Wandrer .kmz and Squadrats .kml files are accepted (got '{name}').")
        size = int(self.headers.get("Content-Length") or 0)
        if size <= 0 or size > MAX_UPLOAD:
            raise ValueError("Empty or too large file.")
        os.makedirs(home.app_home(), exist_ok=True)
        # received under a hidden name in state/, then recognised, named and moved: an existing file is never replaced
        ext = os.path.splitext(name)[1].lower()
        part, left = home.path(f".upload-{os.getpid()}-{threading.get_ident()}{ext}"), size
        try:
            with open(part, "wb") as f:
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
            if left:
                raise ValueError("Upload interrupted.")
            kind = scan.export_kind(part)
            if kind is None:
                raise ValueError("This is neither a Wandrer export nor a Squadrats export.")
            folder = os.path.expanduser(s["folders"][kind] or "")
            if not folder:
                raise ValueError(f"Choose or create your {kind.capitalize()} folder first (⚙ at the top).")
            os.makedirs(folder, exist_ok=True)
            ok_ext = (".kmz", ".kml") if kind == "wandrer" else (".kml",)
            same = scan.same_file_in(folder, part, ok_ext)
            if same:
                return self._send(200, {"saved": same, "already": True, "kind": kind})
            if kind == "wandrer":
                name = scan.name_dropped_export(part, s["geocode"]) or name
            elif name.lower().startswith("wandrer"):      # a Squadrats file renamed by hand: its usual name back
                name = "squadrats" + name[len("wandrer"):]
            name = scan.free_name(folder, name)
            shutil.move(part, os.path.join(folder, name))  # state/ may be on another disk than the folder
        finally:
            if os.path.exists(part):
                os.remove(part)
        return self._send(200, {"saved": name, "already": False, "kind": kind})


_SERVER = []          # the running server, for "Quit maprBoy"
_RESTART = []         # set by "Restart" (a development copy): the program starts again once the server has stopped
_GARMIN_SEEN = {}     # the last answer of garmin_status()
_READING = threading.Lock()   # "What's on my device": one reading at a time
_MTP = threading.Lock()       # one program at a time can open a watch by MTP: the look-up (mtp-detect) or the reading


def device_maps(body):
    """Read the device plugged in ({"action": "read"}), or delete some of our maps from it and read it again
    ({"action": "delete", "names": [...]}). Garmin: body "target" (disk:<volume> or mtp) and "name"."""
    if JOB.running():
        raise jobs.SettingsError("A job is running: wait for it to finish.")
    if not _READING.acquire(blocking=False):
        raise jobs.SettingsError("The device is being read already.")
    mtp = False
    try:
        if settings.load().get("device") == "garmin":
            mtp = _MTP.acquire(timeout=45)                   # a look-up running (30 s at most) ends first
            if not mtp:
                raise jobs.SettingsError("The watch is busy: try again in a moment.")
        s = settings.load()
        kind = s.get("device", "wahoo")
        out = os.path.abspath(os.path.expanduser(s["folders"]["out"]))
        adb = (s.get("tools") or {}).get("adb") or ""
        names = [n for n in body.get("names") or [] if isinstance(n, str)]
        deleted = []
        if body.get("action") == "delete":
            if kind == "garmin":
                deleted = ondevice.delete_garmin(body.get("target", ""), names, log=lambda *_: None)
            elif kind == "karoo":
                deleted = ondevice.delete_karoo(adb, names, os.path.join(out, jobs.KAROO_DIR), log=lambda *_: None)
            else:
                raise jobs.SettingsError("maprBoy does not delete tiles from the ELEMNT.")
        if kind == "garmin":
            res = ondevice.read_garmin(body.get("target", ""), os.path.join(out, jobs.GARMIN_DIR), body.get("name", ""))
        elif kind == "karoo":
            res = ondevice.read_karoo(adb, os.path.join(out, jobs.KAROO_DIR))
        else:
            res = ondevice.read_wahoo(adb)
        res["deleted"] = deleted
        return res
    except (ondevice.DeviceReadError, garmin_device.DeviceError, devcopy.CopyError, OSError,
            subprocess.SubprocessError) as exc:
        raise jobs.SettingsError(str(exc))
    finally:
        if mtp:
            _MTP.release()
        _READING.release()


def garmin_status():
    """The Garmin plugged in. Not looked for during a copy: mtp-detect opens the watch, and the copy then failed
    ("libusb_claim_interface() = -3", seen in November 2026 when the page was built again because its window got
    the focus back); the last answer is given instead."""
    if JOB.running() and JOB.kind == "copy" and _GARMIN_SEEN:
        return _GARMIN_SEEN
    if not _MTP.acquire(blocking=False):                     # the device is being read: the last answer, said busy
        return dict(_GARMIN_SEEN or {"devices": [], "mtp": garmin_device.mtp_ready(), "windows": os.name == "nt"},
                    busy=True)
    try:
        seen = garmin_device.status()
    finally:
        _MTP.release()
    _GARMIN_SEEN.clear()
    _GARMIN_SEEN.update(seen)
    return _GARMIN_SEEN


def stop_adb():
    """Stop the adb server: the page's first `adb devices` starts it in the background and it outlives maprBoy
    (seen on Windows: it kept the code folder in use, so the installer could not replace it). adb starts it again
    by itself when it is needed."""
    adb = devcopy.find_adb((settings.load().get("tools") or {}).get("adb") or "")
    if not adb:
        return
    try:
        subprocess.run([adb, "kill-server"], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass


def quit_server():
    """Stop a run, then the page server: serve() returns and the program ends (its window says so)."""
    JOB.cancel()
    DOWNLOADER.cancel()
    stop_adb()
    for srv in _SERVER:
        threading.Timer(0.3, srv.shutdown).start()     # after the answer is sent


def serve(port=8765, open_browser=True):
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    _SERVER[:] = [srv]
    url = f"http://127.0.0.1:{port}/"
    print(f"maprBoy is running at {url}  (Ctrl+C to stop)")
    env = jobs.check_environment()
    if env["message"]:
        print(f"\nWARNING: {env['message']}\n")
    if env["notice"]:
        print(f"\nNOTE: {env['notice']}\n")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        JOB.cancel()
        DOWNLOADER.cancel()
        srv.server_close()
    if _RESTART:                                       # same Python, same script, same port, no new browser tab
        args = [a for a in sys.argv if a != "--no-browser"] + ["--no-browser"]
        print("\nRestarting with the code as it is now ...", flush=True)
        os.execv(sys.executable, [sys.executable] + args)
