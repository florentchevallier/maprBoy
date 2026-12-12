"""Tidy the export folders.

Wandrer: an export fully covered by a newer one is moved to the archive/ subfolder of the Wandrer folder (the page
only reads the files at the top of the folder), after each reading of the folder, unless the user turned it off.
Covered means: same type (bike / foot / combined), written later (the date inside the file), its area inside the
newer one's, and every kind of road or line it holds held by the newer one too (visited, unvisited, unpaved,
boundaries): an export made with fewer options never replaces one made with more. The last move can be undone.
The 🗑️ buttons send to the system trash (never a final delete) the archived Wandrer exports, or the Squadrats files
that are not used (all but the most recent one and the one chosen in the settings).
"""
import os
import shutil
import threading

ARCHIVE = "archive"
KINDS = ("traveled", "untraveled", "unpaved", "boundaries")      # counted by scan.describe_export

_lock = threading.Lock()
_last = {"moved": []}          # the last automatic move: [{name, from, to, by}], for Cancel


def covers(new, old):
    """True when the export `new` holds everything the export `old` holds (see the module text)."""
    if new is old or any(i.get("error") or i.get("pending") for i in (new, old)):
        return False
    if not new.get("activity") or new.get("activity") != old.get("activity"):
        return False
    if not (new.get("timestamp") and old.get("timestamp")) or new["timestamp"] <= old["timestamp"]:
        return False
    nb, ob = new.get("bbox"), old.get("bbox")
    if not nb or not ob or not (nb[0] <= ob[0] and nb[1] <= ob[1] and nb[2] >= ob[2] and nb[3] >= ob[3]):
        return False
    return all((new.get(k) or 0) > 0 for k in KINDS if (old.get(k) or 0) > 0)


def covered(infos):
    """[(old, new)]: each export covered by a newer one, with the newest export that covers it."""
    out = []
    for old in infos:
        by = [n for n in infos if covers(n, old)]
        if by:
            out.append((old, max(by, key=lambda n: n["timestamp"])))
    return out


def _free(folder, name):
    """name, or "name (2).kmz"... when a file of that name is already in folder."""
    base, ext = os.path.splitext(name)
    out, n = name, 2
    while os.path.exists(os.path.join(folder, out)):
        out, n = f"{base} ({n}){ext}", n + 1
    return out


def kept(old, new, keep):
    """True when the user put `old` back with Cancel after `new` had archived it: {"name", "by"} in `keep`. A newer
    export that covers it later archives it as usual. A plain name (kept by an earlier version) keeps it always."""
    from .scan import export_file_name
    names = {old["name"]}
    if old.get("timestamp"):   # also under its name before its town was added to it (scan.add_town)
        names.add(export_file_name(old.get("timestamp"), "", old.get("activity"), os.path.splitext(old["name"])[1]))
    for e in keep:
        if isinstance(e, str) and e in names:
            return True
        if isinstance(e, dict) and e.get("name") in names and e.get("by") == new["name"]:
            return True
    return False


def archive_covered(folder, infos, keep=()):
    """Move the covered exports of `folder` to folder/archive/, except those put back by the user with Cancel
    (`keep`, see kept()). Returns the moves (kept for undo())."""
    pairs = [(o, n) for o, n in covered(infos) if not kept(o, n, keep)]
    moved = []
    if pairs:
        dest = os.path.join(folder, ARCHIVE)
        os.makedirs(dest, exist_ok=True)
        for old, new in pairs:
            src = old["path"]
            if not os.path.isfile(src) or os.path.dirname(os.path.abspath(src)) != os.path.abspath(folder):
                continue
            target = os.path.join(dest, _free(dest, os.path.basename(src)))
            shutil.move(src, target)
            moved.append({"name": os.path.basename(src), "from": src, "to": target, "by": new["name"]})
    if moved:
        with _lock:
            _last["moved"] = moved
    return moved


def last():
    with _lock:
        return [dict(m) for m in _last["moved"]]


def dismiss():
    with _lock:
        _last["moved"] = []


def undo():
    """Put the files of the last move back. Returns [{"name", "by"}]: each file and the export that had archived it."""
    with _lock:
        moved, _last["moved"] = _last["moved"], []
    back = []
    for m in moved:
        if os.path.isfile(m["to"]) and not os.path.exists(m["from"]):
            shutil.move(m["to"], m["from"])
            back.append({"name": m["name"], "by": m["by"]})
    return back


def kept_count(folder, keep):
    """How many exports of `folder` the user keeps out of the archive (put back with Cancel)."""
    try:
        here = set(os.listdir(os.path.expanduser(folder or "")))
    except OSError:
        return 0
    return len({e if isinstance(e, str) else e.get("name") for e in keep} & here)


# ------------------------------------------------------------------ the trash
def archived_exports(folder):
    """The exports in the archive/ subfolder of the Wandrer folder: [{name, path, size}]."""
    d = os.path.join(os.path.expanduser(folder or ""), ARCHIVE)
    if not os.path.isdir(d):
        return []
    return [{"name": n, "path": os.path.join(d, n), "size": os.path.getsize(os.path.join(d, n))}
            for n in sorted(os.listdir(d))
            if n.lower().endswith((".kmz", ".kml")) and not n.startswith(".") and os.path.isfile(os.path.join(d, n))]


def unused_squadrats(files, chosen=""):
    """The Squadrats files (scan.squadrats_files, most recent first) that are not used: all but the most recent
    one and the one chosen in the settings."""
    keep = {files[0]["name"]} if files else set()
    if chosen:
        keep.add(chosen)
    return [f for f in files if f["name"] not in keep]


def to_trash(path):
    """Send one file to the system trash (send2trash; on a Mac without it: ~/.Trash). Never a final delete."""
    try:
        from send2trash import send2trash
    except ImportError:
        trash = os.path.expanduser("~/.Trash")
        if not os.path.isdir(trash):
            raise OSError("the trash cannot be reached here (the Python module send2trash is missing: run Update)")
        shutil.move(path, os.path.join(trash, _free(trash, os.path.basename(path))))
        return
    send2trash(path)
