"""What is on the device plugged in: the maprBoy maps there, their zones and dates, the older ones a newer map covers.

No list is kept per device: the files read on the device are recognised by their name, and their zone comes from
- Garmin: maps.json of Output/garmin/ (name, size, zone), filled from the .img files of that folder (the bounds
  in the TRE header of each tile: only the header and the FAT are read, not the whole file); on a Garmin seen as
  a disk, a map missing there is read on the device itself. By MTP the files cannot be read in place: a map no
  longer in Output/garmin and never indexed has no known zone.
- Karoo: the bounding box in the header of the mapsforge .map (60 bytes, read with adb exec-out on the device);
- Wahoo: maprBoy puts a <y>_<place>.txt next to each tile it copies (devcopy.plan): such a tile is ours, its zone
  is that of tile x/y at zoom 8. A Wahoo tile has a fixed place, a new copy replaces it: no older version to find.

Deleting is offered for our own maps only (maprboy-*.img, maprboy-*.map), never for the others.
"""
import json
import math
import os
import re
import shlex
import struct
import subprocess
from datetime import datetime, timezone

from . import devcopy
from .garmin import device as garmin_device
from .karoo import device as karoo_device

INDEX = "maps.json"
COVERED = 0.5            # an older map counts as covered when a newer one holds at least this share of its zone
ACTIVITIES = ("bike", "foot", "combined", "all")
_GARMIN_OURS = re.compile(r"^maprboy-[A-Za-z0-9._-]+\.img$")
_GARMIN_NAME = re.compile(r"^maprboy-(?P<key>.+?)-(?P<date>\d{4}-\d{2}-\d{2})-(?P<kind>base|overlay)\.img$")
_KAROO_NAME = re.compile(r"^maprboy-(?P<key>.+?)-(?P<date>\d{4}-\d{2}-\d{2})\.map$")
_WAHOO_NAME = re.compile(r"^(?P<y>\d+)_(?P<place>.+)\.txt$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class DeviceReadError(Exception):
    pass


# ------------------------------------------------------------------ zones read from the files
def _int24(b):
    v = b[0] | b[1] << 8 | b[2] << 16
    return (v - (1 << 24) if v & 0x800000 else v) * 360.0 / (1 << 24)


def img_zone(path):
    """(W, S, E, N) of a Garmin .img: the union of the bounds of its tiles (TRE headers), or None."""
    try:
        with open(path, "rb") as f:
            return _img_zone(f)
    except (OSError, struct.error, IndexError):
        return None


def _img_zone(f):
    head = f.read(0x200)
    xor = head[0] if head else 0
    dec = (lambda b: bytes(x ^ xor for x in b)) if xor else (lambda b: b)
    head = dec(head)
    if head[0x10:0x17] != b"DSKIMG\0":
        return None
    block = 1 << (head[0x61] + head[0x62])
    tre, off, data_start = [], 0x200, None
    while data_start is None or off < data_start:
        if off > 1 << 26:                                     # 64 MB of FAT: not a sound file
            break
        f.seek(off)
        e = dec(f.read(512))
        if len(e) < 512:
            break
        off += 512
        if e[0] != 1:
            if data_start is None and off > 0x10000:          # no FAT where it should be
                break
            continue
        base, ext = e[1:9].strip(), e[9:12].strip()
        size, part = struct.unpack("<I", e[12:16])[0], struct.unpack("<H", e[0x10:0x12])[0]
        if not base and not ext:
            data_start = size                                 # header + FAT: where the data starts
        elif ext == b"TRE" and part == 0:
            tre.append(struct.unpack("<H", e[0x20:0x22])[0])
    boxes = []
    for b in tre:
        f.seek(b * block)
        h = dec(f.read(0x21))
        if len(h) == 0x21 and h[2:12] == b"GARMIN TRE":
            n, e_, s, w = (_int24(h[i:i + 3]) for i in (0x15, 0x18, 0x1B, 0x1E))
            if s < n and w < e_:
                boxes.append((w, s, e_, n))
    if not boxes:
        return None
    return tuple(round(v, 5) for v in (min(b[0] for b in boxes), min(b[1] for b in boxes),
                                       max(b[2] for b in boxes), max(b[3] for b in boxes)))


def mapsforge_header(head):
    """(W, S, E, N), date "YYYY-MM-DD" of the first 60 bytes of a mapsforge .map, or (None, "")."""
    if len(head) < 60 or head[:20] != b"mapsforge binary OSM":
        return None, ""
    millis = struct.unpack(">q", head[36:44])[0]
    s, w, n, e = (v / 1e6 for v in struct.unpack(">4i", head[44:60]))
    try:
        date = datetime.fromtimestamp(millis / 1000, timezone.utc).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        date = ""
    return (round(w, 5), round(s, 5), round(e, 5), round(n, 5)), date


def tile_bbox(x, y, z=8):
    """(W, S, E, N) of the slippy-map tile x/y at zoom z."""
    k = 2 ** z
    lat = lambda t: math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * t / k))))
    return (round(x / k * 360 - 180, 5), round(lat(y + 1), 5), round((x + 1) / k * 360 - 180, 5), round(lat(y), 5))


# ------------------------------------------------------------------ index of the maps made (Output/garmin/maps.json)
def load_index(folder):
    try:
        with open(os.path.join(folder, INDEX), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def update_index(folder, pattern=_GARMIN_OURS, reader=img_zone):
    """Add to maps.json the maps of `folder` not indexed yet (or whose size changed); maps no longer in the
    folder are kept: they may still be on a device. Returns the index."""
    index = load_index(folder)
    changed = False
    try:
        names = os.listdir(folder)
    except OSError:
        return index
    for n in names:
        p = os.path.join(folder, n)
        if not pattern.match(n) or not os.path.isfile(p):
            continue
        size = os.path.getsize(p)
        if (index.get(n) or {}).get("size") == size:
            continue
        index[n] = {"size": size, "bbox": reader(p)}
        changed = True
    if changed:
        tmp = os.path.join(folder, INDEX + ".part")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(index, f, indent=1, sort_keys=True)
        os.replace(tmp, os.path.join(folder, INDEX))
    return index


# ------------------------------------------------------------------ older maps covered by newer ones
def _area(b):
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def share_covered(old, new):
    """The share of the zone `old` that `new` holds (0 to 1)."""
    a = _area(old)
    if not a:
        return 0.0
    i = (max(old[0], new[0]), max(old[1], new[1]), min(old[2], new[2]), min(old[3], new[3]))
    return _area(i) / a


def mark_covered(maps):
    """Set "covered_by" and "covered" on each of our maps that a newer map of the same group holds at least
    COVERED of. The group: Garmin base maps together, overlays of one activity together; Karoo maps together."""
    for m in maps:
        if not (m.get("ours") and m.get("bbox") and m.get("date")):
            continue
        best = None
        for o in maps:
            if o is m or not (o.get("ours") and o.get("bbox") and o.get("date")) or o["group"] != m["group"]:
                continue
            if (o["date"], o["name"]) <= (m["date"], m["name"]):
                continue
            share = share_covered(m["bbox"], o["bbox"])
            if share >= COVERED and (best is None or share > best[0]):
                best = (share, o["name"])
        if best:
            m["covered"], m["covered_by"] = round(best[0], 2), best[1]
    return maps


def garmin_entry(name, size, bbox):
    m = _GARMIN_NAME.match(name)
    ours = bool(_GARMIN_OURS.match(name))
    entry = {"name": name, "size": size, "bbox": bbox, "ours": ours, "can_delete": ours, "date": "",
             "kind": "", "activity": "", "place": "", "group": ""}
    if m:
        key, act = m["key"], ""
        head, _, last = key.rpartition("-")
        if m["kind"] == "overlay" and head and last in ACTIVITIES:
            key, act = head, last
        entry.update(date=m["date"], kind=m["kind"], activity=act, place=key,
                     group=m["kind"] + ("-" + act if m["kind"] == "overlay" else ""))
    elif ours:
        entry["kind"] = "base" if name.endswith("-base.img") else "overlay" if name.endswith("-overlay.img") else ""
    return entry


# ------------------------------------------------------------------ reading a device
def read_garmin(target, out_dir, name=""):
    """{"device", "kind": "garmin", "maps": [...], "deletable": bool}. target: disk:<volume> or mtp; name: the
    name the page shows for that device."""
    index = update_index(out_dir) if os.path.isdir(out_dir) else {}
    found = []                                                   # (name, size, local path or None, mtp id)
    if target.startswith("disk:"):
        volume = target[5:]
        g = garmin_device._garmin_dir(volume)
        if not g:
            raise DeviceReadError("This Garmin is not mounted any more.")
        name = garmin_device.model_of(g) or os.path.basename(volume.rstrip("/\\"))
        for n in sorted(os.listdir(g)):
            p = os.path.join(g, n)
            if n.lower().endswith(".img") and not n.startswith("._") and os.path.isfile(p):   # ._: macOS metadata
                found.append((n, os.path.getsize(p), p))
        deletable = True
    elif target == "mtp":
        name = name or "Garmin (MTP)"
        if os.name == "nt":
            found = [(n, -1, None) for n in sorted(garmin_device.win_list().get("maps", [])) if n.lower().endswith(".img")]
            deletable = False                              # deleting by File Explorer did not work reliably
        else:
            garmin, files = _mtp_listing()
            found = [(f["name"], f["size"], None) for f in files if f["parent"] == garmin
                     and f["name"].lower().endswith(".img") and not f["name"].startswith("._")]
            deletable = True
    else:
        raise DeviceReadError("Choose the Garmin to read.")
    maps = []
    for n, size, path in found:
        known = index.get(n) or {}
        bbox = known.get("bbox") if known and (size < 0 or known.get("size") == size) else None
        if bbox is None and path and _GARMIN_OURS.match(n):
            bbox = img_zone(path)
        if bbox is None and path and not _GARMIN_OURS.match(n) and size < 2_000_000_000:
            bbox = img_zone(path)                            # someone else's map: its zone too, if readable
        e = garmin_entry(n, size, list(bbox) if bbox else None)
        e["can_delete"] = e["can_delete"] and deletable
        maps.append(e)
    mark_covered(maps)
    return {"device": name, "kind": "garmin", "maps": maps, "deletable": deletable}


def _mtp_listing():
    if not garmin_device.mtp_ready():
        raise DeviceReadError("libmtp is not installed (macOS: brew install libmtp).")
    folders = garmin_device.parse_folders(garmin_device._mtp(["mtp-folders"], "mtp-folders", 120))
    garmin = next((i for n, i in folders.items() if n.lower() == "garmin"), None)
    if garmin is None:
        raise DeviceReadError("No GARMIN folder found by MTP: is the watch plugged in, and no other program "
                              "(Garmin Express, Android File Transfer) using it?")
    return garmin, garmin_device.parse_files(garmin_device._mtp(["mtp-files"], "mtp-files", 300))


def _adb(adb_path):
    adb = devcopy.find_adb(adb_path)
    if not adb:
        raise DeviceReadError("adb not found: install it (macOS: brew install android-platform-tools).")
    devs = devcopy.devices(adb)
    ready = [d for d in devs if d["state"] == "device"]
    if not devs:
        raise DeviceReadError("No device found: plug it in by USB.")
    if not ready:                                 # the same case as in step 2, which says how to authorise it
        raise DeviceReadError("The device is plugged in but not authorised yet: see step 2.")
    return devcopy.Adb(adb, ready[0]["serial"]), ready[0]["serial"]


def _model(dev, default):
    """The model the device gives (Android's ro.product.model), or `default`."""
    try:
        return dev.shell("getprop ro.product.model", check=False).strip() or default
    except (OSError, subprocess.SubprocessError):
        return default


def _head(dev, remote, n=60):
    r = subprocess.run(dev.base + ["exec-out", f"head -c {n} {shlex.quote(remote)}"], capture_output=True, timeout=60)
    return r.stdout if r.returncode == 0 else b""


def read_karoo(adb_path, out_dir):
    dev, serial = _adb(adb_path)
    there = dev.sizes(karoo_device.REMOTE_MAPS)
    maps, others = [], 0
    for n in sorted(there):
        if not _KAROO_NAME.match(n) and not karoo_device._MAP_NAME.match(n):
            others += n.endswith(".map")
            continue
        local = os.path.join(out_dir, n)
        head = b""
        if os.path.isfile(local) and os.path.getsize(local) == there[n]:
            with open(local, "rb") as f:
                head = f.read(60)
        if not head:
            head = _head(dev, f"{karoo_device.REMOTE_MAPS}/{n}")
        bbox, made = mapsforge_header(head)
        m = _KAROO_NAME.match(n)
        maps.append({"name": n, "size": there[n], "bbox": list(bbox) if bbox else None, "ours": True,
                     "can_delete": True, "date": m["date"] if m else made, "kind": "map", "activity": "",
                     "place": m["key"] if m else "", "group": "karoo"})
    mark_covered(maps)
    model = _model(dev, "Karoo")
    return {"device": f"{model} ({serial})", "model": model, "kind": "karoo", "maps": maps, "others": others,
            "deletable": True}


def parse_ls_r(text):
    """{folder: {name: (size, "YYYY-MM-DD")}} from the `ls -lR` of the device (toybox)."""
    out, cur = {}, None
    for line in text.splitlines():
        line = line.rstrip()
        if line.endswith(":") and not line.startswith(("-", "d", "l", "total")):
            cur = out.setdefault(line[:-1].rstrip("/"), {})
            continue
        parts = line.split(None, 7)
        if cur is not None and len(parts) == 8 and parts[0].startswith("-") and parts[4].isdigit():
            cur[parts[7]] = (int(parts[4]), parts[5] if _DATE.match(parts[5]) else "")
    return out


def read_wahoo(adb_path):
    dev, serial = _adb(adb_path)
    root = devcopy.REMOTE + "/maps/tiles/8"
    listing = parse_ls_r(dev.shell(f"ls -lR {shlex.quote(root)} 2>/dev/null", check=False))
    places, ours, total = {}, set(), 0
    for folder, files in listing.items():
        x = folder.rsplit("/", 1)[-1]
        if not x.isdigit():
            continue
        total += sum(n.endswith((".map.lzma", ".map.gz")) for n in files)
        for n, (size, date) in files.items():
            m = _WAHOO_NAME.match(n)
            if not m:
                continue
            y = m["y"]
            tile = next((files[t] for t in (y + ".map.lzma", y + ".map.gz") if t in files), None)
            if tile is None:
                continue
            ours.add((x, y))
            p = places.setdefault(m["place"], {"tiles": [], "size": 0, "date": ""})
            p["tiles"].append(f"{x}/{y}")
            p["size"] += tile[0]
            p["date"] = max(p["date"], tile[1] or date)
    maps = []
    for place, p in sorted(places.items(), key=lambda kv: kv[1]["date"], reverse=True):
        rects = [list(tile_bbox(*map(int, t.split("/")))) for t in sorted(p["tiles"])]
        maps.append({"name": place.replace("_", " "), "size": p["size"], "bbox": None, "rects": rects,
                     "tiles": sorted(p["tiles"]), "ours": True, "can_delete": False, "date": p["date"],
                     "kind": "tiles", "activity": "", "place": place, "group": "wahoo"})
    model = _model(dev, "ELEMNT")
    return {"device": f"{model} ({serial})", "model": model, "kind": "wahoo", "maps": maps, "others": total - len(ours),
            "deletable": False}


# ------------------------------------------------------------------ deleting our maps
def delete_garmin(target, names, log=print):
    names = [n for n in names if _GARMIN_OURS.match(n)]
    if target.startswith("disk:"):
        g = garmin_device._garmin_dir(target[5:])
        if not g:
            raise DeviceReadError("This Garmin is not mounted any more.")
        for n in names:
            p = os.path.join(g, n)
            if os.path.isfile(p):
                os.remove(p)
                log(f"deleted {n}")
        return names
    if target == "mtp" and os.name != "nt":
        garmin, files = _mtp_listing()
        for n in names:
            for f in (f for f in files if f["parent"] == garmin and f["name"] == n):
                garmin_device._mtp(["mtp-delfile", "-n", str(f["id"])], "mtp-delfile", 120)
                log(f"deleted {n}")
        return names
    raise DeviceReadError("On Windows, delete the maps of a watch by hand in File Explorer.")


def delete_karoo(adb_path, names, out_dir, log=print):
    """Delete our maps from the Karoo; the copy in Output/karoo/ goes to Output/karoo/removed/, or the next
    copy to the Karoo would put it back (it sends every map of that folder)."""
    names = [n for n in names if karoo_device._MAP_NAME.match(n)]
    dev, _ = _adb(adb_path)
    for n in names:
        dev.shell(f"rm -f {shlex.quote(karoo_device.REMOTE_MAPS + '/' + n)}")
        local = os.path.join(out_dir, n)
        if os.path.isfile(local):
            os.makedirs(os.path.join(out_dir, "removed"), exist_ok=True)
            os.replace(local, os.path.join(out_dir, "removed", n))
        log(f"deleted {n}")
    return names
