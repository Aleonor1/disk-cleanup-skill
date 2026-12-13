#!/usr/bin/env python3
"""cleanup.py: the measuring and moving behind the disk-cleanup skill.

The model decides what to clean. This script only measures, moves into a
quarantine it can restore from, and deletes nothing but quarantine batches the
human said yes to.

  cleanup.py scan [--root DIR]... [--top N] [--large-mb N] [--old-days N]
                  [--dup-min-mb N] [--no-duplicates] [--time-limit S] [--out FILE]
      Read-only. Prints a JSON report: free space, the biggest folders, known
      caches and their size, dev junk (node_modules and the like), large files,
      old downloads, duplicate files, and what waits in the quarantine. Paths
      under the home folder are shown as ~/...

  cleanup.py move [PATH]... [--from FILE | --from -] [--note TEXT] [--dry-run]
      Moves each path into a new quarantine batch and records where it came
      from. A path ending in /* means what is inside the folder, not the folder.
      Refuses anything outside the home and temp folders, the home folder
      itself, the top-level personal folders (Documents, Desktop, ...), a known
      cache folder itself (use <folder>/*), git history, and keys and
      credentials (.ssh, Keychains, ...).

  cleanup.py list
  cleanup.py restore BATCH [--item PATH]...
  cleanup.py purge (BATCH... | --older-than DAYS) --yes
      purge is the only command that deletes, and it deletes only batches.

Every command takes --quarantine DIR (default ~/.disk-cleanup-quarantine).
Exit 0 done, 1 something was refused or failed (the rest was done), 2 usage
error. Standard library only; Windows, macOS, and Linux.
"""
from __future__ import annotations

import argparse
import hashlib
import heapq
import json
import math
import ntpath
import os
import posixpath
import shutil
import stat
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime

QUARANTINE = ".disk-cleanup-quarantine"
MB = 1024 * 1024
DAY = 86400
REPARSE_POINT = 0x400  # Windows junctions and cloud placeholders: never followed, never counted
CASELESS = ("win32", "darwin")

# Top-level folders under home that never move whole; what is inside them may, item by item.
PERSONAL = ("Desktop", "Documents", "Downloads", "Pictures", "Movies", "Music", "Videos", "Public",
            "Library", "AppData", "Applications", "OneDrive", ".config", ".local")
# Keys, credentials, the agent's own folder, and VM disks: never moved, nor anything inside them.
NEVER = (
    (".ssh",), (".gnupg",), (".aws",), (".azure",), (".kube",), (".password-store",), (".claude",),
    ("Library", "Keychains"), ("Library", "Containers", "com.docker.docker"),
    ("AppData", "Roaming", "Microsoft", "Credentials"), ("AppData", "Local", "Microsoft", "Credentials"),
    ("AppData", "Roaming", "Microsoft", "Protect"), ("AppData", "Local", "Docker"),
)
# iCloud and other cloud drives: reading them downloads files, so the scan skips them.
CLOUD = (("Library", "Mobile Documents"), ("Library", "CloudStorage"))
JUNK = {"node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".next", ".nuxt",
        ".parcel-cache", ".turbo"}
INSTALLER = {".dmg", ".pkg", ".exe", ".msi", ".msix", ".appx", ".deb", ".rpm", ".appimage", ".iso"}
ARCHIVE = {".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".xz", ".bz2"}


# ---------------------------------------------------------------- paths

def _pm(system: str):
    return ntpath if system == "win32" else posixpath


def _fold(text: str, system: str) -> str:
    return text.casefold() if system in CASELESS else text


def _key(path: str, system: str) -> str:
    return _fold(_pm(system).normpath(path), system)


def _inside(child: str, parent: str, pm) -> bool:
    """True when child is strictly inside parent; both already keyed."""
    return child != parent and child.startswith(parent.rstrip(pm.sep) + pm.sep)


def check_target(path: str, home: str, quarantine: str, temp_dirs: list[str], system: str) -> str | None:
    """Why `path` must not be moved, or None when it may be. Pure, so any platform's rules test anywhere."""
    pm = _pm(system)
    if not pm.isabs(path):
        return "not an absolute path"
    k, h, q = _key(path, system), _key(home, system), _key(quarantine, system)
    if k == h or _inside(h, k, pm):
        return "the home folder, or a folder that holds it"
    if k == q or _inside(k, q, pm) or _inside(q, k, pm):
        return "the quarantine, or a folder that holds it"
    if not _inside(k, h, pm):
        temps = [_key(t, system) for t in temp_dirs]
        if k in temps or any(_inside(k, t, pm) for t in temps):
            return None
        return "outside the home and temp folders"
    parts = tuple(k[len(h):].lstrip(pm.sep).split(pm.sep))
    if len(parts) == 1 and parts[0] in {_fold(p, system) for p in PERSONAL}:
        return "a top-level personal folder; pick what is inside it"
    if ".git" in parts:
        return "inside a git repository's history"
    for never in NEVER:
        if parts[:len(never)] == tuple(_fold(p, system) for p in never):
            return "keys, credentials, or app data that must not move"
    return None


def known_locations(home: str, system: str, env) -> list[dict]:
    """Folders whose size and nature are known on this platform."""
    pm = _pm(system)
    out: list[dict] = []

    def add(path: str, category: str, regenerable: bool, note: str) -> None:
        out.append({"path": path, "category": category, "regenerable": regenerable, "note": note})

    def at(*parts: str) -> str:
        return pm.join(home, *parts)

    if system == "darwin":
        add(at("Library", "Caches"), "cache", True, "app caches; apps rebuild them")
        add(at("Library", "Logs"), "logs", True, "app logs")
        add(at(".Trash"), "trash", False, "the Trash; emptying it is permanent")
        add(at("Library", "Developer", "Xcode", "DerivedData"), "dev-cache", True, "Xcode build output")
        add(at("Library", "Developer", "Xcode", "iOS DeviceSupport"), "dev-cache", True,
            "downloaded again when a device connects")
        add(at("Library", "Developer", "CoreSimulator", "Caches"), "dev-cache", True, "simulator caches")
        add(at("Library", "Developer", "Xcode", "Archives"), "dev-archive", False,
            "apps you built; needed to read old crash reports")
        add(at("Library", "Application Support", "MobileSync", "Backup"), "device-backup", False,
            "iPhone and iPad backups")
        add(at("Library", "Containers", "com.docker.docker", "Data", "vms"), "docker", False,
            "Docker's disk; clean it with `docker system prune`, never move it")
    elif system == "win32":
        local = env.get("LOCALAPPDATA") or at("AppData", "Local")
        add(env.get("TEMP") or pm.join(local, "Temp"), "temp", True, "temporary files; files in use are skipped")
        add(pm.join(local, "Microsoft", "Windows", "INetCache"), "browser-cache", True, "Windows web cache")
        add(pm.join(local, "CrashDumps"), "logs", True, "crash dumps")
        add(pm.join(local, "Google", "Chrome", "User Data", "Default", "Cache"), "browser-cache", True,
            "close Chrome first")
        add(pm.join(local, "Microsoft", "Edge", "User Data", "Default", "Cache"), "browser-cache", True,
            "close Edge first")
        add(pm.join(local, "npm-cache"), "dev-cache", True, "npm download cache")
        add(pm.join(local, "pip", "Cache"), "dev-cache", True, "pip download cache")
        add(pm.join(local, "Docker", "wsl"), "docker", False,
            "Docker's disk; clean it with `docker system prune`, never move it")
    else:
        add(at(".cache"), "cache", True, "app caches; apps rebuild them")
        add(at(".local", "share", "Trash"), "trash", False, "the Trash; emptying it is permanent")
    add(at(".npm", "_cacache"), "dev-cache", True, "npm download cache")
    add(at(".gradle", "caches"), "dev-cache", True, "Gradle downloads and build cache")
    add(at(".m2", "repository"), "dev-cache", True, "Maven downloads")
    add(at(".cargo", "registry"), "dev-cache", True, "Rust crate downloads")
    add(at("go", "pkg", "mod"), "dev-cache", True, "Go module downloads")
    add(at(".cache", "huggingface"), "ai-models", False, "downloaded AI models; slow to download again")
    add(at(".ollama", "models"), "ai-models", False, "Ollama models; remove one with `ollama rm`, never by moving files")
    add(at(".lmstudio", "models"), "ai-models", False, "LM Studio models")
    return out


@dataclass
class Ctx:
    home: str
    quarantine: str
    temp_dirs: list
    system: str
    known: list

    def check(self, path: str) -> str | None:
        return check_target(path, self.home, self.quarantine, self.temp_dirs, self.system)

    def show(self, path: str) -> str:
        """The path with the home folder written as ~."""
        if path == self.home:
            return "~"
        prefix = self.home.rstrip(os.sep) + os.sep
        return "~" + os.sep + path[len(prefix):] if path.startswith(prefix) else path


def make_ctx(quarantine: str | None = None, system: str = sys.platform, env=os.environ) -> Ctx:
    home = os.path.realpath(os.path.expanduser("~"))
    q = os.path.realpath(os.path.expanduser(quarantine)) if quarantine else os.path.join(home, QUARANTINE)
    temps = {os.path.realpath(t) for t in (tempfile.gettempdir(), env.get("TEMP"), env.get("TMP"), env.get("TMPDIR")) if t}
    return Ctx(home, q, sorted(temps), system, known_locations(home, system, env))


def _real(path: str) -> str:
    """Absolute path with the folders above it resolved; the last part stays as given, so a link moves as a link."""
    path = os.path.normpath(os.path.abspath(os.path.expanduser(path)))
    parent, name = os.path.split(path)
    return os.path.join(os.path.realpath(parent), name)


# ---------------------------------------------------------------- measuring

def _reparse(st) -> bool:
    return bool(getattr(st, "st_file_attributes", 0) & REPARSE_POINT)


def _junk_kind(path: str, name: str) -> str | None:
    """The kind of rebuildable project folder this is, or None."""
    parent = os.path.dirname(path)

    def beside(*names: str) -> bool:
        return any(os.path.exists(os.path.join(parent, n)) for n in names)

    if name in JUNK:
        return name
    if name == "target" and beside("Cargo.toml", "pom.xml"):
        return name
    if name == ".gradle" and beside("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"):
        return name
    if name in (".venv", "venv") and os.path.exists(os.path.join(path, "pyvenv.cfg")):
        return name
    return None


class Walker:
    """One pass over a tree: folder sizes, dev junk, large files, same-size files, one watched folder's entries."""

    def __init__(self, deadline: float = math.inf, large_min: float = math.inf, dup_min: float = math.inf,
                 top: int = 0, watch=(), skip=(), record=()):
        self.deadline, self.large_min, self.dup_min, self.top = deadline, large_min, dup_min, top
        self.watch, self.skip, self.record = set(watch), set(skip), set(record)
        self.sizes: dict[str, tuple] = {}  # path -> (bytes, files, newest mtime, depth)
        self.junk: list[dict] = []
        self.large: list[tuple] = []  # min-heap of (bytes, path, mtime), at most `top`
        self.same_size: dict[int, list[str]] = {}
        self.children: dict[str, list[dict]] = {}
        self.errors = 0
        self.partial = False

    def walk(self, path: str, depth: int = 0, in_junk: bool = False) -> tuple[int, int, float]:
        if time.monotonic() > self.deadline:
            self.partial = True
            return 0, 0, 0.0
        try:
            with os.scandir(path) as it:
                entries = list(it)
        except OSError:
            self.errors += 1
            return 0, 0, 0.0
        total = count = 0
        newest = 0.0
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
                if entry.is_symlink() or _reparse(st) or entry.path in self.skip:
                    continue
                folder = stat.S_ISDIR(st.st_mode)
                if folder:
                    kind = None if in_junk else _junk_kind(entry.path, entry.name)
                    size, n, mtime = self.walk(entry.path, depth + 1, in_junk or kind is not None)
                    mtime = max(mtime, st.st_mtime)
                    if kind:
                        self.junk.append({"path": entry.path, "kind": kind, "bytes": size, "newest": mtime})
                else:
                    size, n, mtime = st.st_size, 1, st.st_mtime
                    self._file(entry.path, size, mtime, in_junk)
            except OSError:
                self.errors += 1
                continue
            total += size
            count += n
            newest = max(newest, mtime)
            if path in self.watch:
                self.children.setdefault(path, []).append(
                    {"path": entry.path, "bytes": size, "newest": mtime, "folder": folder})
        if depth <= 2 or path in self.record:
            self.sizes[path] = (total, count, newest, depth)
        return total, count, newest

    def _file(self, path: str, size: int, mtime: float, in_junk: bool) -> None:
        if size >= self.large_min:
            item = (size, path, mtime)
            if len(self.large) < self.top:
                heapq.heappush(self.large, item)
            else:
                heapq.heappushpop(self.large, item)
        if size >= self.dup_min and not in_junk:
            self.same_size.setdefault(size, []).append(path)


def measure(path: str) -> int:
    try:
        st = os.lstat(path)
    except OSError:
        return 0
    if stat.S_ISDIR(st.st_mode) and not _reparse(st):
        return Walker().walk(path, 3, True)[0]
    return st.st_size


def _digest(path: str, limit: float = math.inf) -> str | None:
    h = hashlib.sha256()
    left = limit
    try:
        with open(path, "rb") as fh:
            while left > 0:
                chunk = fh.read(int(min(MB, left)))
                if not chunk:
                    break
                h.update(chunk)
                left -= len(chunk)
    except OSError:
        return None
    return h.hexdigest()


def _groups(paths: list[str], digest) -> list[list[str]]:
    by: dict[str, list[str]] = {}
    for p in paths:
        d = digest(p)
        if d is not None:
            by.setdefault(d, []).append(p)
    return [g for g in by.values() if len(g) > 1]


def find_duplicates(same_size: dict[int, list[str]], deadline: float, limit: int) -> tuple[list[dict], bool]:
    """Groups of identical files, the most space wasted first. Hashes the first MB, then whole files that still match."""
    groups: list[dict] = []
    partial = False
    for size in sorted(same_size, reverse=True):
        if len(same_size[size]) < 2:
            continue
        if time.monotonic() > deadline:
            partial = True
            break
        for head in _groups(same_size[size], lambda p: _digest(p, MB)):
            for same in (_groups(head, _digest) if size > MB else [head]):
                groups.append({"bytes_each": size, "copies": len(same), "wasted": size * (len(same) - 1),
                               "paths": sorted(same)[:10]})
    groups.sort(key=lambda g: -g["wasted"])
    return groups[:limit], partial


def _disk(path: str) -> dict:
    u = shutil.disk_usage(path)
    return {"total": u.total, "used": u.used, "free": u.free}


def _kind(entry: dict) -> str:
    if entry["folder"]:
        return "folder"
    ext = os.path.splitext(entry["path"])[1].lower()
    return "installer" if ext in INSTALLER else "archive" if ext in ARCHIVE else "file"


def scan(roots: list[str], ctx: Ctx, top: int = 25, large_mb: float = 500, old_days: int = 90,
         dup_min_mb: float = 10, duplicates: bool = True, time_limit: float = 480) -> dict:
    started = time.monotonic()
    deadline = started + time_limit
    now = time.time()
    pm = _pm(ctx.system)
    downloads = os.path.join(ctx.home, "Downloads")
    known = [k for k in ctx.known if os.path.isdir(k["path"])]
    skip = {ctx.quarantine} | {os.path.join(ctx.home, *c) for c in CLOUD}
    w = Walker(deadline, large_mb * MB, dup_min_mb * MB if duplicates else math.inf, top,
               watch={downloads}, skip=skip, record={k["path"] for k in known})
    scanned = [0, 0]
    for root in roots:
        b, n, _ = w.walk(root)
        scanned[0] += b
        scanned[1] += n
    for k in known:
        if k["path"] not in w.sizes:  # outside the roots
            w.walk(k["path"], 3)
    dups, dup_partial = find_duplicates(w.same_size, deadline, top)

    def age(mtime: float) -> int | None:
        return int((now - mtime) // DAY) if mtime else None

    folders = sorted(((b, p, n, m) for p, (b, n, m, d) in w.sizes.items() if 1 <= d <= 2), reverse=True)
    places = []
    for k in known:
        b, n, m, _ = w.sizes.get(k["path"], (0, 0, 0.0, 0))
        place = {**k, "path": ctx.show(k["path"]), "bytes": b, "files": n, "age_days": age(m)}
        outer = [o["path"] for o in known if _inside(_key(k["path"], ctx.system), _key(o["path"], ctx.system), pm)]
        if outer:
            place["inside"] = ctx.show(outer[0])
        places.append(place)
    by_kind: dict[str, dict] = {}
    for j in w.junk:
        agg = by_kind.setdefault(j["kind"], {"bytes": 0, "count": 0})
        agg["bytes"] += j["bytes"]
        agg["count"] += 1
    old = [c for c in w.children.get(downloads, []) if now - c["newest"] >= old_days * DAY]
    return {
        "platform": ctx.system,
        "home": ctx.home,
        "roots": [ctx.show(r) for r in roots],
        "generated": datetime.now().isoformat(timespec="seconds"),
        "seconds": round(time.monotonic() - started, 1),
        "partial": w.partial or dup_partial,
        "unreadable": w.errors,
        "disk": [{"path": ctx.show(r), **_disk(r)} for r in roots],
        "scanned": {"bytes": scanned[0], "files": scanned[1]},
        "biggest_folders": [{"path": ctx.show(p), "bytes": b, "files": n, "age_days": age(m)}
                            for b, p, n, m in folders[:top]],
        "known_locations": sorted(places, key=lambda p: -p["bytes"]),
        "dev_junk": {"by_kind": by_kind,
                     "items": [{"path": ctx.show(j["path"]), "kind": j["kind"], "bytes": j["bytes"],
                                "age_days": age(j["newest"])}
                               for j in sorted(w.junk, key=lambda j: -j["bytes"])[:top]]},
        "large_files": [{"path": ctx.show(p), "bytes": b, "age_days": age(m)} for b, p, m in sorted(w.large, reverse=True)],
        "old_downloads": [{"path": ctx.show(c["path"]), "kind": _kind(c), "bytes": c["bytes"], "age_days": age(c["newest"])}
                          for c in sorted(old, key=lambda c: -c["bytes"])[:top]],
        "duplicates": [{**g, "paths": [ctx.show(p) for p in g["paths"]]} for g in dups],
        "quarantine": quarantine_summary(ctx),
        "skipped": [ctx.show(s) for s in sorted(skip) if os.path.exists(s)],
    }


# ---------------------------------------------------------------- quarantine

def list_batches(ctx: Ctx) -> list[dict]:
    out: list[dict] = []
    if not os.path.isdir(ctx.quarantine):
        return out
    now = time.time()
    for name in sorted(os.listdir(ctx.quarantine)):
        folder = os.path.join(ctx.quarantine, name)
        manifest = os.path.join(folder, "manifest.json")
        if not os.path.isfile(manifest):
            continue
        try:
            with open(manifest, encoding="utf-8") as fh:
                data = json.load(fh)
        except ValueError:
            data = {}
        created = data.get("created_ts", os.path.getmtime(folder))
        out.append({"batch": name, "note": data.get("note", ""), "created": data.get("created"),
                    "age_days": int((now - created) // DAY),
                    "items": sum(1 for i in data.get("items", []) if i.get("status") in ("moved", "partial")),
                    "bytes": measure(folder)})
    return out


def quarantine_summary(ctx: Ctx) -> dict:
    batches = list_batches(ctx)
    return {"path": ctx.show(ctx.quarantine), "batches": len(batches), "bytes": sum(b["bytes"] for b in batches),
            "oldest_days": max((b["age_days"] for b in batches), default=None)}


def _new_batch(quarantine: str) -> tuple[str, str]:
    os.makedirs(quarantine, exist_ok=True)
    base = datetime.now().strftime("%Y%m%d-%H%M%S")
    name, n = base, 1
    while True:
        folder = os.path.join(quarantine, name)
        try:
            os.mkdir(folder)
            return name, folder
        except FileExistsError:
            n += 1
            name = f"{base}-{n}"


def _write_manifest(folder: str, manifest: dict) -> None:
    with open(os.path.join(folder, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=1)


def _force(func, path: str, _exc) -> None:
    """rmtree's error hook: make the path and its folder writable, then try once more."""
    for p in (os.path.dirname(path), path):
        try:
            os.chmod(p, stat.S_IRWXU)
        except OSError:
            continue
    func(path)


def _rmtree(path: str) -> None:
    hook = "onexc" if sys.version_info >= (3, 12) else "onerror"
    shutil.rmtree(path, **{hook: _force})


def expand(lines: list[str], ctx: Ctx) -> tuple[list[str], list[dict], list[str]]:
    """The paths to move, the refused ones with a reason, and the missing ones."""
    pm = _pm(ctx.system)
    keep = {_key(k["path"], ctx.system) for k in ctx.known} | {_key(t, ctx.system) for t in ctx.temp_dirs}
    targets: list[str] = []
    refused: list[dict] = []
    missing: list[str] = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        contents = line.endswith(("/*", "\\*"))
        path = _real(line[:-1] if contents else line)  # "/*" keeps its "/", so it names the root, not ""
        if not os.path.lexists(path):
            missing.append(line)
            continue
        reason = ctx.check(path)
        if reason is None and not contents and _key(path, ctx.system) in keep:
            reason = "a folder apps expect to exist; move what is inside it with <folder>/*"
        if reason is None and contents and not os.path.isdir(path):
            reason = "not a folder, so it has nothing inside"
        if reason:
            refused.append({"path": line, "reason": reason})
            continue
        if not contents:
            targets.append(path)
            continue
        try:
            names = sorted(os.listdir(path))
        except OSError as exc:
            refused.append({"path": line, "reason": f"cannot list it: {exc.strerror or exc}"})
            continue
        for name in names:
            child = os.path.join(path, name)
            why = ctx.check(child)
            if why is None and _key(child, ctx.system) in keep:  # e.g. AI models inside ~/.cache
                why = "listed on its own in the scan; name it on its own line, as <folder>/*"
            if why:
                refused.append({"path": ctx.show(child), "reason": why})
            else:
                targets.append(child)
    out: list[str] = []
    seen: list[str] = []
    for p in sorted(set(targets), key=lambda p: _key(p, ctx.system)):
        k = _key(p, ctx.system)
        if not any(k == s or _inside(k, s, pm) for s in seen):  # moves with a folder already on the list
            seen.append(k)
            out.append(p)
    return out, refused, missing


def _read_list(source: str) -> list[str]:
    if source == "-":
        data = sys.stdin.buffer.read()
    else:
        with open(source, "rb") as fh:
            data = fh.read()
    return data.decode("utf-8-sig").splitlines()


def _move_items(items: list[tuple[str, int]], ctx: Ctx, note: str) -> dict:
    batch, folder = _new_batch(ctx.quarantine)
    manifest = {"batch": batch, "created": datetime.now().isoformat(timespec="seconds"), "created_ts": time.time(),
                "note": note, "items": []}
    failed: list[dict] = []
    moved = moved_bytes = 0
    for i, (src, size) in enumerate(items):
        name = os.path.basename(src)
        dest = os.path.join(folder, "items", str(i), name)
        entry = {"original": src, "stored": f"items/{i}/{name}", "bytes": size, "status": "moved"}
        try:
            os.makedirs(os.path.dirname(dest))
            shutil.move(src, dest)
            moved += 1
            moved_bytes += size
        except OSError as exc:
            entry["status"] = "partial" if os.path.lexists(dest) else "failed"
            entry["error"] = str(exc)
            failed.append({"path": ctx.show(src), "status": entry["status"], "error": exc.strerror or str(exc)})
        if entry["status"] != "failed":
            manifest["items"].append(entry)
            _write_manifest(folder, manifest)
    if not manifest["items"]:
        _rmtree(folder)
        batch = None
    return {"batch": batch, "moved": moved, "bytes": moved_bytes, "failed": failed[:20], "failed_count": len(failed),
            "quarantine": ctx.show(ctx.quarantine), "disk_free": _disk(ctx.home)["free"]}


# ---------------------------------------------------------------- commands

def cmd_scan(args, ctx: Ctx) -> int:
    roots = [os.path.realpath(os.path.expanduser(r)) for r in (args.root or [ctx.home])]
    missing = [r for r in roots if not os.path.isdir(r)]
    if missing:
        print(f"not a folder: {', '.join(missing)}", file=sys.stderr)
        return 2
    report = scan(roots, ctx, args.top, args.large_mb, args.old_days, args.dup_min_mb, not args.no_duplicates,
                  args.time_limit)
    text = json.dumps(report, indent=1 if args.out else None)  # compact on stdout, so a tool's output limit is not hit
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text)
        print(f"report written to {args.out}")
    else:
        print(text)
    return 0


def cmd_move(args, ctx: Ctx) -> int:
    lines = list(args.paths) + (_read_list(args.source) if args.source else [])
    targets, refused, missing = expand(lines, ctx)
    if not (targets or refused or missing):
        print("nothing to move: give paths, or --from FILE (- for stdin), one per line", file=sys.stderr)
        return 2
    items = [(t, measure(t)) for t in targets]
    out = {"dry_run": args.dry_run, "count": len(items), "bytes": sum(b for _, b in items),
           "refused": refused, "missing": missing}
    if args.dry_run:
        out["items"] = [{"path": ctx.show(t), "bytes": b} for t, b in items[:100]]
        out["more"] = max(0, len(items) - 100)
    else:
        out.update(_move_items(items, ctx, args.note))
    print(json.dumps(out, indent=1))
    return 1 if refused or out.get("failed") else 0


def cmd_list(args, ctx: Ctx) -> int:
    batches = list_batches(ctx)
    print(json.dumps({"quarantine": ctx.show(ctx.quarantine), "batches": batches,
                      "bytes": sum(b["bytes"] for b in batches)}, indent=1))
    return 0


def cmd_restore(args, ctx: Ctx) -> int:
    if args.batch not in {b["batch"] for b in list_batches(ctx)}:
        print(f"no batch {args.batch!r} in {ctx.quarantine}; run `list`", file=sys.stderr)
        return 2
    folder = os.path.join(ctx.quarantine, args.batch)
    with open(os.path.join(folder, "manifest.json"), encoding="utf-8") as fh:
        manifest = json.load(fh)
    wanted = {_key(_real(p), ctx.system) for p in args.item}
    restored: list[str] = []
    skipped: list[dict] = []
    for item in manifest["items"]:
        if item["status"] != "moved" or (wanted and _key(item["original"], ctx.system) not in wanted):
            continue
        original = item["original"]
        if os.path.lexists(original):
            skipped.append({"path": ctx.show(original), "reason": "something already exists there"})
            continue
        try:
            os.makedirs(os.path.dirname(original), exist_ok=True)
            shutil.move(os.path.join(folder, *item["stored"].split("/")), original)
        except OSError as exc:
            skipped.append({"path": ctx.show(original), "reason": exc.strerror or str(exc)})
            continue
        item["status"] = "restored"
        restored.append(ctx.show(original))
    _write_manifest(folder, manifest)
    emptied = all(i["status"] == "restored" for i in manifest["items"])
    if emptied:
        _rmtree(folder)
    print(json.dumps({"batch": args.batch, "restored": restored, "skipped": skipped, "batch_removed": emptied}, indent=1))
    return 1 if skipped else 0


def cmd_purge(args, ctx: Ctx) -> int:
    if not args.yes:
        print("purge deletes for good: pass --yes once the human has said yes to these batches", file=sys.stderr)
        return 2
    if not args.batches and args.older_than is None:
        print("name the batches to purge, or --older-than DAYS", file=sys.stderr)
        return 2
    batches = list_batches(ctx)
    names = {b["batch"] for b in batches}
    chosen = [b for b in batches
              if b["batch"] in args.batches or (args.older_than is not None and b["age_days"] >= args.older_than)]
    for b in chosen:
        _rmtree(os.path.join(ctx.quarantine, b["batch"]))
    unknown = [n for n in args.batches if n not in names]
    print(json.dumps({"purged": [b["batch"] for b in chosen], "bytes": sum(b["bytes"] for b in chosen),
                      "unknown": unknown, "disk_free": _disk(ctx.home)["free"]}, indent=1))
    return 1 if unknown else 0


COMMANDS = {"scan": cmd_scan, "move": cmd_move, "list": cmd_list, "restore": cmd_restore, "purge": cmd_purge}


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--quarantine", help=f"where moved items wait (default ~/{QUARANTINE})")
    ap = argparse.ArgumentParser(prog="cleanup.py", description="Measure, move to a restorable quarantine, purge.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan", parents=[common], help="read-only JSON report")
    s.add_argument("--root", action="append", help="folder to scan; repeat for more (default: the home folder)")
    s.add_argument("--top", type=int, default=25, help="entries per list (default 25)")
    s.add_argument("--large-mb", type=float, default=500, help="a large file is at least this many MB (default 500)")
    s.add_argument("--old-days", type=int, default=90, help="a download is old after this many days (default 90)")
    s.add_argument("--dup-min-mb", type=float, default=10, help="look for duplicates of at least this many MB (default 10)")
    s.add_argument("--no-duplicates", action="store_true", help="skip the duplicate search (it reads file contents)")
    s.add_argument("--time-limit", type=float, default=480, help="stop after this many seconds (default 480)")
    s.add_argument("--out", help="write the report to this file instead of stdout")
    m = sub.add_parser("move", parents=[common], help="move paths into a new quarantine batch")
    m.add_argument("paths", nargs="*", help="paths; <folder>/* means what is inside the folder")
    m.add_argument("--from", dest="source", help="read paths from this file, one per line; - for stdin")
    m.add_argument("--note", default="", help="what this batch is, for the human")
    m.add_argument("--dry-run", action="store_true", help="check and measure, move nothing")
    sub.add_parser("list", parents=[common], help="the batches waiting in the quarantine")
    r = sub.add_parser("restore", parents=[common], help="put a batch, or some of its items, back")
    r.add_argument("batch")
    r.add_argument("--item", action="append", default=[], help="original path of one item; repeat for more")
    p = sub.add_parser("purge", parents=[common], help="delete batches for good")
    p.add_argument("batches", nargs="*")
    p.add_argument("--older-than", type=float, help="every batch at least this many days old")
    p.add_argument("--yes", action="store_true", help="the human said yes to deleting these batches")
    return ap


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # a path the console cannot print must not crash a command
        getattr(stream, "reconfigure", lambda **_: None)(errors="backslashreplace")
    args = build_parser().parse_args(argv)
    return COMMANDS[args.cmd](args, make_ctx(args.quarantine))


if __name__ == "__main__":
    sys.exit(main())
