"""New versions: which maprBoy is installed, whether GitHub has a newer release, and running the installer again.

The installers put the release they installed in the VERSION file of the code folder ("v1.2"; "main" when GitHub had
no release yet). A copy run from a clone has no VERSION file: it is a development copy and is never offered updates.
The check asks the GitHub API for the latest release, at most once a day (the answer is kept in state/), unless the
user presses "Check now". Nothing about the user is sent. Standard library only.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.request

from . import home

REPO = "florentchevallier/maprboy"
API_RELEASES = f"https://api.github.com/repos/{REPO}/releases?per_page=15"    # newest first
RAW = f"https://raw.githubusercontent.com/{REPO}/main"
CODE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = "update_check.json"
DAY = 24 * 3600
PORT = 8765


def current(code_dir=CODE_DIR):
    """The installed release ("v1.2"), "main", "copy" (installed from a folder, version unknown), or None for a
    development copy (no VERSION file)."""
    try:
        with open(os.path.join(code_dir, "VERSION"), encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def parse(tag):
    """(1, 2) for "v1.2" or "1.2"; None when the text is not a version number."""
    m = re.fullmatch(r"v?(\d+(?:\.\d+)*)", (tag or "").strip())
    return tuple(int(n) for n in m.group(1).split(".")) if m else None


def is_newer(latest, installed):
    """True when the release `latest` should replace what is installed. A copy installed from the main branch
    (before the first release) takes any release; a development copy is never offered one."""
    new = parse(latest)
    if not new or not installed:
        return False
    old = parse(installed)
    if old is None:
        return True
    width = max(len(new), len(old))                  # v1.2 and v1.2.0 are the same version
    return new + (0,) * (width - len(new)) > old + (0,) * (width - len(old))


NOTES_MAX = 20000                                 # characters of the release text kept for the page
RELEASES_KEPT = 10                                # the releases whose text is kept: someone may have skipped several


def releases_of(data):
    """[{"tag", "url", "notes"}] of GitHub's list of releases, newest version first: no draft, no pre-release, only
    tags that are version numbers (update.parse)."""
    out = []
    for r in data if isinstance(data, list) else []:
        if not isinstance(r, dict) or r.get("draft") or r.get("prerelease") or not parse(r.get("tag_name")):
            continue
        notes = r.get("body") if isinstance(r.get("body"), str) else ""
        out.append({"tag": r["tag_name"], "url": r.get("html_url"), "notes": notes[:NOTES_MAX]})
    out.sort(key=lambda r: parse(r["tag"]), reverse=True)
    return out[:RELEASES_KEPT]


def _fetch_latest(timeout=8):
    req = urllib.request.Request(API_RELEASES, headers={"Accept": "application/vnd.github+json", "User-Agent": "maprBoy"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        rels = releases_of(json.load(r))
    if not rels:                                      # no release published yet
        return {"tag": None, "url": None}
    return {**rels[0], "releases": rels}


def missed_notes(info, installed):
    """The text to read before updating: the notes of every release newer than the one installed, newest first,
    each under a "# maprBoy X.Y.Z" title when there are several; the latest release's own text otherwise."""
    missed = [r for r in info.get("releases") or [] if is_newer(r.get("tag"), installed) and r.get("notes")]
    if len(missed) < 2:
        return missed[0]["notes"] if missed else info.get("notes") or ""
    return "\n\n".join(f"# maprBoy {r['tag'].lstrip('v')}\n{r['notes']}" for r in missed)


def _read_cache():
    try:
        with open(home.path(CACHE), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write_cache(data):
    try:
        os.makedirs(home.app_home(), exist_ok=True)
        with open(home.path(CACHE), "w", encoding="utf-8") as f:
            json.dump(data, f)
    except OSError:
        pass


def latest(force=False, now=None, fetch=_fetch_latest):
    """{"tag", "url", "notes", "checked", "error"?}: the latest release (notes: its text, in Markdown), asked from
    GitHub when the kept answer is a day old (or when forced). A failed check (no internet) is kept too, so that
    it is not retried at every page load."""
    now = time.time() if now is None else now
    kept = _read_cache()
    old_format = kept.get("tag") and "releases" not in kept         # kept by a version that read the latest release only
    if not force and kept and not old_format and 0 <= now - kept.get("checked", 0) < DAY:
        return kept
    try:
        info = {"releases": [], **fetch(), "checked": now}
    except (OSError, ValueError) as e:                # offline, GitHub down, rate limit, bad answer: tried again tomorrow
        info = {"tag": kept.get("tag"), "url": kept.get("url"), "notes": kept.get("notes", ""),
                "releases": kept.get("releases", []), "checked": now, "error": str(e) or e.__class__.__name__}
    _write_cache(info)
    return info


def install_dir(state_dir=None):
    """The folder the installer installed into (it holds maprBoy-app/), or None when the page was not started by
    an installed copy."""
    app = os.path.dirname(state_dir or home.app_home())
    if os.path.basename(app) == "maprBoy-app" and os.path.isfile(os.path.join(app, "code", "scripts", "gui.py")):
        return os.path.dirname(app)
    return None


def status(enabled=True, force=False, **kw):
    """What the page shows: the installed version, the latest release, whether to offer it, whether the update
    button can work here."""
    installed = current(kw.pop("code_dir", CODE_DIR))
    out = {"current": installed, "enabled": enabled, "can_update": install_dir(kw.pop("state_dir", None)) is not None}
    if installed is None or not (enabled or force):
        return out
    info = latest(force=force, **kw)
    # notes: all the releases missed (the banner of an update); latest_notes: the latest one alone (the settings)
    out.update(latest=info.get("tag"), url=info.get("url"), notes=missed_notes(info, installed),
               latest_notes=info.get("notes") or "", checked=info.get("checked"), error=info.get("error"),
               newer=is_newer(info.get("tag"), installed))
    return out


# ------------------------------------------------------------------ running the installer again

# Known terminals first, each with its own way of being given a command: x-terminal-emulator (Debian, Ubuntu) points
# to one of them, and on Ubuntu 26.04 straight to Ptyxis, which has no -e option (seen in November 2026: nothing opened).
TERMINALS = (["ptyxis", "--"], ["gnome-terminal", "--"], ["kgx", "--"], ["konsole", "-e"], ["xfce4-terminal", "-x"],
             ["mate-terminal", "-x"], ["lxterminal", "-e"], ["kitty"], ["alacritty", "-e"], ["x-terminal-emulator", "-e"],
             ["xterm", "-e"])


def script_text(target_dir, system=None):
    """The small script run in a terminal window: it downloads the installer of the main branch (which installs the
    latest release), runs it for the same folder (the installer first waits for this page to stop), then starts
    maprBoy again. When something fails, the window stays open with the installer's message."""
    system = system or sys.platform
    if system == "win32":
        quoted = "'" + target_dir.replace("'", "''") + "'"
        return ("# maprBoy update (made by the maprBoy page): installs the latest version into the same folder.\n"
                "$ProgressPreference = 'SilentlyContinue'\n"
                "[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor "
                "[Net.SecurityProtocolType]::Tls12\n"
                f"$dir = {quoted}\n"
                "Set-Location $env:USERPROFILE           # not in the code folder, which the installer replaces\n"
                "$installer = Join-Path $env:TEMP 'maprboy-install.ps1'\n"
                "try {\n"
                f"    Invoke-WebRequest -UseBasicParsing -Uri '{RAW}/install_windows.ps1' -OutFile $installer\n"
                "    & powershell -NoProfile -ExecutionPolicy Bypass -File $installer -Dir $dir -Update\n"
                "    if ($LASTEXITCODE -eq 0) {\n"
                "        Start-Process (Join-Path $dir 'maprBoy-app\\maprBoy.bat')\n"
                "        Write-Host 'maprBoy starts again: its page opens in your browser.'\n"
                "        Start-Sleep -Seconds 5\n"
                "        exit\n"
                "    }\n"
                "} catch { Write-Host \"Error: $($_.Exception.Message)\" -ForegroundColor Red }\n"
                "Read-Host 'maprBoy was not updated (see above). Press Enter to close this window'\n")
    launcher = os.path.join(target_dir, "maprBoy-app", "maprBoy.command" if system == "darwin" else "maprBoy.sh")
    url = f"{RAW}/install_macos_linux.sh"
    get = f"curl -fsSL {url}" if system == "darwin" else f"{{ curl -fsSL {url} 2>/dev/null || wget -qO- {url}; }}"
    return ("#!/bin/bash\n"
            "# maprBoy update (made by the maprBoy page): installs the latest version into the same folder, then starts it.\n"
            'cd "$HOME"           # not in the code folder, which the installer replaces (bash then warned about getcwd)\n'
            f'if installer="$({get})" && [ -n "$installer" ]; then\n'
            f'    bash -c "$installer" maprboy-install --dir {shlex.quote(target_dir)} --update && exec bash {shlex.quote(launcher)}\n'
            "else\n"
            '    echo "The installer could not be downloaded (internet connection?)."\n'
            "fi\n"
            'echo; read -r -p "maprBoy was not updated (see above). Press Enter to close this window. "\n')


def _opened(proc, wait=2):
    """False when the terminal program stopped at once with an error (an option it does not know): the next one is
    tried. Still running, or ended well (gnome-terminal hands the window over to its server), is taken as opened."""
    try:
        return proc.wait(timeout=wait) == 0
    except subprocess.TimeoutExpired:
        return True


def start_update(system=None, which=shutil.which, popen=subprocess.Popen):
    """Write the update script into state/ and open it in a new terminal window. Returns None, or a message when
    it could not be started (the page then stays up)."""
    system = system or sys.platform
    target = install_dir()
    if not target:
        return "This maprBoy was not installed with the installer: update it with git, or run the installer."
    name = {"win32": "update.ps1", "darwin": "update.command"}.get(system, "update.sh")
    path = home.path(name)
    os.makedirs(home.app_home(), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\r\n" if system == "win32" else "\n") as f:
        f.write(script_text(target, system))
    if system != "win32":
        os.chmod(path, 0o755)
    home_dir = os.path.expanduser("~")
    try:
        if system == "win32":
            popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", path], cwd=home_dir,
                  creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10))
        elif system == "darwin":
            popen(["open", "-a", "Terminal", path], cwd=home_dir)
        else:
            for term in TERMINALS:
                if which(term[0]) and _opened(popen(term + ["bash", path], cwd=home_dir)):
                    break
            else:
                return f"No terminal program was found: run it yourself in a terminal: bash {shlex.quote(path)}"
    except OSError as e:
        return f"The update could not be started ({e})."
    return None
