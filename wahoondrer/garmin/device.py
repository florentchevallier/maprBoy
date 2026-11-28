"""Copy Garmin maps (.img) to a Garmin plugged in by USB.

Two ways in, both seen in November 2026:
- as a disk (Edge 830: the volume GARMIN in the Finder): the maps are copied into <volume>/Garmin/;
- by MTP (Forerunner 955: no disk, an MTP device): with the libmtp command line tools (brew install libmtp);
  on Windows through File Explorer's objects (mtp_windows.ps1, which says what was seen there).
  mtp-sendfile accepted the number of the GARMIN folder as parent, not its name ("Parent folder could not be
  found" with /GARMIN/...). Sending a name already there listed a second entry of that name; deleting one of the
  two removed both: an older map of the same name is therefore deleted before the new one is sent.

With --replace-older, the older versions of the copied maps are deleted from the device: the maps of the same place
and kind (base, or overlay of the same activity) with an earlier date in their name. Each build has its own map ids, so
the device lists an older version as another map (an Edge 830 kept both base maps switched on, November 2026).

The maps of the last run are recorded in Output/garmin/last_run.json ("mark", the last step of a Garmin build), and
the zone of each map of that folder in Output/garmin/maps.json (ondevice.py: "What's on my device").

Usage: python3 -m wahoondrer.garmin.device copy --target disk:/Volumes/GARMIN | mtp [--replace-older] FILE.img [...]
       python3 -m wahoondrer.garmin.device mark --out Output/garmin NAME.img [NAME.img ...]
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

from ..progress import MARK, gui

LAST_RUN = "last_run.json"
VOLUMES = "/Volumes"
MTP_TOOLS = ("mtp-detect", "mtp-folders", "mtp-files", "mtp-sendfile", "mtp-delfile")


class DeviceError(Exception):
    pass


_VERSION = re.compile(r"^maprboy-(?P<key>.+)-(?P<date>\d{4}-\d{2}-\d{2})-(?P<kind>base|overlay)\.img$")


def older_versions(name, names):
    """The names among `names` that are older versions of the map `name`: maprboy-<place>[-<activity>]-<date>-<kind>.img
    with the same place, activity and kind and an earlier date. Other names (maprboy-base.img, a test map) are not
    versions of anything."""
    m = _VERSION.match(name)
    if not m:
        return []
    out = []
    for n in names:
        o = _VERSION.match(n)
        if o and o["key"] == m["key"] and o["kind"] == m["kind"] and o["date"] < m["date"]:
            out.append(n)
    return sorted(out)


# ------------------------------------------------------------------ finding the device
def _garmin_dir(volume):
    """The Garmin folder of a mounted volume (any case), or None."""
    try:
        names = os.listdir(volume)
    except OSError:
        return None
    return next((os.path.join(volume, n) for n in names if n.lower() == "garmin"
                 and os.path.isdir(os.path.join(volume, n))), None)


def model_of(garmin_dir):
    """The model written in Garmin/GarminDevice.xml (e.g. "Edge 830"), or ""."""
    try:
        with open(os.path.join(garmin_dir, "GarminDevice.xml"), encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return ""
    m = re.search(r"<Model>.*?<Description>\s*([^<]+?)\s*</Description>", text, re.S)
    return m.group(1) if m else ""


def _volumes(volumes):
    """(name, path) of the mounted disks: the folders of /Volumes (macOS), the drive letters D: to Z: (Windows)."""
    if os.name == "nt" and volumes == VOLUMES:
        return [(f"{c}:", f"{c}:\\") for c in "DEFGHIJKLMNOPQRSTUVWXYZ" if os.path.isdir(f"{c}:\\")]
    try:
        return [(n, os.path.join(volumes, n)) for n in sorted(os.listdir(volumes))]
    except OSError:
        return []


def disks(volumes=VOLUMES):
    """[{"kind": "disk", "name", "path"}]: the mounted disks holding a Garmin folder with GarminDevice.xml."""
    out = []
    for n, path in _volumes(volumes):
        g = _garmin_dir(path)
        if g and os.path.isfile(os.path.join(g, "GarminDevice.xml")):
            out.append({"kind": "disk", "name": model_of(g) or n, "path": path})
    return out


WIN_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mtp_windows.ps1")


def mtp_ready():
    """libmtp's tools (macOS, Linux); on Windows, PowerShell drives File Explorer (mtp_windows.ps1)."""
    if os.name == "nt":
        return bool(shutil.which("powershell"))
    return all(shutil.which(t) for t in MTP_TOOLS)


def _win(args, timeout):
    r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", WIN_SCRIPT, *args],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    return r.returncode, r.stdout + r.stderr


def win_list():
    """{"devices": [names], "maps": [file names in GARMIN]} of the Garmin watches seen by File Explorer (Windows)."""
    code, out = _win(["list"], 120)
    line = next((l for l in out.splitlines() if l.startswith("{")), "")
    if code or not line:
        return {"devices": [], "maps": []}
    data = json.loads(line)
    return {"devices": data.get("devices") or [], "maps": data.get("maps") or []}


def parse_detect(text):
    """The Garmin models in the output of mtp-detect. The line "Device 0 (VID=091e and PID=4fb8) is a Garmin Forerunner
    955 Solar." comes from libmtp's own list of USB ids (a Forerunner 955 without Solar showed that name, November
    2026); the device's own name is the "Model:" line of its "Device info", used when there is one per device."""
    table = [m.group(1) for m in re.finditer(r"^Device \d+ \(VID=091e[^)]*\) is a Garmin ([^\n]+?)\.?$", text, re.M)]
    models = []                     # only the "Device info" of a Garmin: a Wahoo plugged in too shows its own (Nov. 2026)
    for block in re.split(r"^\s*Device info:\s*$", text, flags=re.M)[1:]:
        maker = re.search(r"^\s*Manufacturer:\s*(.+)$", block, re.M)
        model = re.search(r"^\s*Model:\s*(\S[^\n]*)$", block, re.M)
        if maker and model and "garmin" in maker.group(1).lower():
            models.append(model.group(1).strip())
    return models if len(models) == len(table) else table


def mtp_others(text):
    """The number of MTP devices in the output of mtp-detect that are not Garmin (a Wahoo, a phone). libmtp's tools
    (mtp-folders, mtp-files...) talk to the first device they find, which may then be that one."""
    every = re.findall(r"^Device \d+ \(VID=([0-9a-fA-F]{4})", text, re.M)
    return sum(v.lower() != "091e" for v in every)


def mtp_devices():
    """[{"kind": "mtp", "name"}] for the Garmin seen by MTP (needs libmtp)."""
    if not mtp_ready():
        return []
    if os.name == "nt":
        try:
            return [{"kind": "mtp", "name": n} for n in win_list()["devices"]]
        except (OSError, ValueError, subprocess.SubprocessError):
            return []
    try:
        r = subprocess.run(["mtp-detect"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    text = r.stdout + r.stderr
    others = mtp_others(text)
    return [{"kind": "mtp", "name": n, "others": others} for n in parse_detect(text)]


def status():
    """What the page shows: the Garmin plugged in (as a disk or by MTP) and whether libmtp is installed."""
    return {"devices": disks() + mtp_devices(), "mtp": mtp_ready(), "windows": os.name == "nt"}


# ------------------------------------------------------------------ copy
def _md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def copy_to_disk(files, volume, log=print, replace_older=False):
    target = _garmin_dir(volume)
    if not target:
        raise DeviceError(f"No Garmin folder on {volume}: is the device still plugged in?")
    copied = 0
    for i, f in enumerate(files, 1):
        name = os.path.basename(f)
        if gui():
            print(f"{MARK}S|{i}|{len(files)}|{name}", flush=True)
        dest = os.path.join(target, name)
        if os.path.isfile(dest) and os.path.getsize(dest) == os.path.getsize(f) and _md5(dest) == _md5(f):
            log(f"  {name}: already on the device")
            continue
        shutil.copyfile(f, dest + ".part")                # a stopped copy never leaves half a map
        os.replace(dest + ".part", dest)
        copied += 1
        log(f"  copied {name} ({os.path.getsize(f) / 1e6:.1f} MB)")
    if replace_older:                                      # a map of this copy is never deleted, older or not
        there, sent = os.listdir(target), {os.path.basename(f) for f in files}
        for old in sorted({o for f in files for o in older_versions(os.path.basename(f), there)} - sent):
            os.remove(os.path.join(target, old))
            log(f"  deleted the older version {old}")
    log(f"{copied} map(s) copied into {target}. Eject the device before unplugging it.")
    return copied


def parse_folders(text):
    """{name: id} of the top folders in the output of mtp-folders ("16777216<TAB>GARMIN"; sub-folders are indented)."""
    out = {}
    for line in text.splitlines():
        m = re.match(r"^(\d+)\t(\S.*)$", line)
        if m:
            out[m.group(2).strip()] = int(m.group(1))
    return out


def parse_files(text):
    """[{"id", "name", "size", "parent"}] from the output of mtp-files."""
    out, cur = [], None
    for line in text.splitlines():
        line = line.strip()
        m = re.match(r"^File ID: (\d+)", line)
        if m:
            cur = {"id": int(m.group(1)), "name": "", "size": -1, "parent": -1}
            out.append(cur)
        elif cur is not None:
            if line.startswith("Filename: "):
                cur["name"] = line[len("Filename: "):]
            elif line.startswith("File size "):
                cur["size"] = int(line.split()[2])
            elif line.startswith("Parent ID: "):
                cur["parent"] = int(line.split()[2])
    return out


def _mtp(args, what, timeout=3600):
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    text = r.stdout + r.stderr
    if r.returncode != 0:
        raise DeviceError(f"{what} failed: " + "\n".join(l for l in text.splitlines() if "association type" not in l)[-400:])
    return text


def copy_mtp_windows(files, log=print, replace_older=False):
    """Windows: mtp_windows.ps1 copies through File Explorer (its Replace window may ask); nothing is deleted there
    (deleting did not work reliably), so the older versions are listed for the user to delete by hand."""
    proc = subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", WIN_SCRIPT, "copy",
                             *files], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                            errors="replace")
    error = ""
    for line in proc.stdout:
        line = line.rstrip()
        if line.startswith("STEP|"):
            if gui():
                print(MARK + "S|" + line[5:], flush=True)
        elif line.startswith("Error: "):
            error = line[7:]
        elif line:
            log(line)
    if proc.wait() != 0:
        raise DeviceError(error or "the copy to the watch failed")
    if replace_older:
        names, sent = set(win_list()["maps"]), {os.path.basename(f) for f in files}
        old = sorted({o for f in files for o in older_versions(os.path.basename(f), names)} - sent)
        if old:
            log("! Older versions on the watch, to delete by hand in File Explorer (This PC > the watch > Internal "
                "Storage > GARMIN): " + ", ".join(old))


def copy_mtp(files, log=print, replace_older=False):
    if os.name == "nt":
        return copy_mtp_windows(files, log, replace_older)
    if not mtp_ready():
        raise DeviceError("libmtp is not installed (macOS: brew install libmtp).")
    folders = parse_folders(_mtp(["mtp-folders"], "mtp-folders", 120))
    garmin = next((i for n, i in folders.items() if n.lower() == "garmin"), None)
    if garmin is None:
        raise DeviceError("No GARMIN folder found by MTP: is the device plugged in, and no other program (Garmin "
                          "Express, Android File Transfer) using it?")
    log("Reading the list of files of the device ...")
    there = [f for f in parse_files(_mtp(["mtp-files"], "mtp-files", 600)) if f["parent"] == garmin]
    copied = 0
    for i, f in enumerate(files, 1):
        name = os.path.basename(f)
        if gui():
            print(f"{MARK}S|{i}|{len(files)}|{name}", flush=True)
        same = [e for e in there if e["name"] == name]
        if same and all(e["size"] == os.path.getsize(f) for e in same):
            log(f"  {name}: already on the device")
            continue
        for e in same:                                     # the older map of that name first (see above)
            _mtp(["mtp-delfile", "-n", str(e["id"])], "mtp-delfile", 120)
        out = _mtp(["mtp-sendfile", f, f"{garmin}/{name}"], "mtp-sendfile")
        if "New file ID" not in out:
            raise DeviceError(f"{name} was not sent: " + "\n".join(
                l for l in out.splitlines() if "association type" not in l)[-400:])
        copied += 1
        log(f"  copied {name} ({os.path.getsize(f) / 1e6:.1f} MB)")
    if replace_older:
        names, sent = {e["name"] for e in there}, {os.path.basename(f) for f in files}
        for old in sorted({o for f in files for o in older_versions(os.path.basename(f), names)} - sent):
            for e in (e for e in there if e["name"] == old):
                _mtp(["mtp-delfile", "-n", str(e["id"])], "mtp-delfile", 120)
            log(f"  deleted the older version {old}")
    log(f"{copied} map(s) sent to the GARMIN folder of the device.")
    return copied


def eject(volume):
    """Unmount the disk of the device (macOS: diskutil; Windows: the Eject of File Explorer)."""
    if os.name == "nt":
        drive = os.path.splitdrive(volume)[0] or volume.rstrip("\\/")
        script = (f"$d=(New-Object -ComObject Shell.Application).Namespace(17).ParseName('{drive}');"
                  "if($d){$d.InvokeVerb('Eject')}else{exit 1}")
        r = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            raise DeviceError((r.stderr or r.stdout).strip() or f"{drive} could not be ejected")
        return
    r = subprocess.run(["diskutil", "eject", volume], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise DeviceError((r.stderr or r.stdout).strip() or "the device could not be ejected")


# ------------------------------------------------------------------ last run
def mark(out_dir, names):
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, LAST_RUN), "w", encoding="utf-8") as f:
        json.dump({"maps": [os.path.basename(n) for n in names          # a base map of open sea is not made
                            if os.path.isfile(os.path.join(out_dir, os.path.basename(n)))]}, f)
    from .. import ondevice                                          # the zones of the maps, for "What's on my device"
    ondevice.update_index(out_dir)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=("copy", "mark"))
    ap.add_argument("files", nargs="+")
    ap.add_argument("--target", help="copy: disk:<volume> or mtp")
    ap.add_argument("--out", help="mark: the Output/garmin folder")
    ap.add_argument("--replace-older", action="store_true", help="copy: delete the older versions of these maps")
    args = ap.parse_args(argv)
    try:
        if args.action == "mark":
            mark(args.out, args.files)
            return
        missing = [f for f in args.files if not os.path.isfile(f)]
        if missing:
            raise DeviceError("not found: " + ", ".join(missing))
        if (args.target or "").startswith("disk:"):
            copy_to_disk(args.files, args.target[5:], replace_older=args.replace_older)
        elif args.target == "mtp":
            copy_mtp(args.files, replace_older=args.replace_older)
        else:
            raise DeviceError("--target disk:<volume> or mtp")
    except (DeviceError, OSError, subprocess.SubprocessError) as e:
        sys.exit(f"Error: {e}")


if __name__ == "__main__":
    main()
