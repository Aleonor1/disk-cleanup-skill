"""disk-cleanup/cleanup.py: scan, the refusal rules, move, list, restore, purge.

The rules of every platform are checked through the pure functions (ntpath on any
machine); the commands run end to end against a fake home folder on the machine
the tests run on, so CI runs them on Windows, macOS, and Linux.
"""
from __future__ import annotations

import io
import json
import math
import os
import stat
import sys
import tempfile
import time
from types import SimpleNamespace

import pytest

from conftest import CLEANUP, load
OLD = time.time() - 200 * 86400


@pytest.fixture
def mod():
    return load(CLEANUP)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A fake home folder, with its own temp folder beside it."""
    h = tmp_path / "home"
    t = tmp_path / "tmp"
    h.mkdir()
    t.mkdir()
    h, t = h.resolve(), t.resolve()  # the script resolves links (macOS: /var is /private/var)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("USERPROFILE", str(h))
    monkeypatch.setenv("LOCALAPPDATA", str(h / "AppData" / "Local"))
    for var in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(var, str(t))
    monkeypatch.setattr(tempfile, "tempdir", str(t))
    return h


def put(path, data=b"x", mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime:
        os.utime(path, (mtime, mtime))
    return path


def run(run_main, *argv):
    code, out, err = run_main(CLEANUP, *argv)
    return code, (json.loads(out) if out.strip().startswith("{") else out), err


def stdin(monkeypatch, text):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(text.encode("utf-8"))))


# ---------------------------------------------------------------- refusal rules

POSIX = [
    ("relative/x", "not an absolute path"),
    ("/home/ana", "the home folder"),
    ("/", "the home folder"),
    ("/home/ana/.disk-cleanup-quarantine", "the quarantine"),
    ("/home/ana/.disk-cleanup-quarantine/b1/items", "the quarantine"),
    ("/etc/hosts", "outside the home and temp folders"),
    ("/home/ana/Documents", "top-level personal folder"),
    ("/home/ana/Documents/old.iso", None),
    ("/home/ana/code/app/.git/objects", "git repository's history"),
    ("/home/ana/.ssh/id_ed25519", "must not move"),
    ("/home/ana/.claude/projects", "must not move"),
    ("/home/ana/.cache/pip", None),
    ("/tmp", None),
    ("/tmp/build-123", None),
    ("/home/ana/documents", None),  # case matters on Linux
]


@pytest.mark.parametrize("path, why", POSIX)
def test_check_target_linux(mod, path, why):
    got = mod.check_target(path, "/home/ana", "/home/ana/.disk-cleanup-quarantine", ["/tmp"], "linux")
    assert (got is None) if why is None else (why in got)


def test_check_target_macos_ignores_case(mod):
    def check(p):
        return mod.check_target(p, "/Users/ana", "/Users/ana/.disk-cleanup-quarantine", [], "darwin")
    assert "personal" in check("/Users/ana/documents")
    assert "must not move" in check("/users/ana/library/keychains/login.keychain-db")
    assert "must not move" in check("/Users/ana/Library/Containers/com.docker.docker/Data/vms")
    assert check("/Users/ana/Library/Caches/com.spotify.client") is None


def test_check_target_quarantine_elsewhere(mod):
    got = mod.check_target("/data", "/home/ana", "/data/q", ["/tmp"], "linux")
    assert "the quarantine" in got


WINDOWS = [
    ("C:\\Users\\Ana\\AppData", "top-level personal folder"),
    ("C:/Users/Ana/Desktop", "top-level personal folder"),
    ("c:\\users\\ana\\appdata\\local\\temp\\x.tmp", None),
    ("C:\\Users\\Ana\\AppData\\Roaming\\Microsoft\\Credentials\\x", "must not move"),
    ("C:\\Users\\Ana\\AppData\\Local\\Docker\\wsl\\disk.vhdx", "must not move"),
    ("C:\\Windows\\Temp\\x", "outside the home and temp folders"),
    ("D:\\Games\\x", "outside the home and temp folders"),
    ("D:\\Temp\\x", None),
    ("C:\\Users", "the home folder"),
    ("Users\\Ana\\x", "not an absolute path"),
]


@pytest.mark.parametrize("path, why", WINDOWS)
def test_check_target_windows(mod, path, why):
    got = mod.check_target(path, "C:\\Users\\Ana", "C:\\Users\\Ana\\.disk-cleanup-quarantine", ["D:\\Temp"], "win32")
    assert (got is None) if why is None else (why in got)


def test_known_locations_per_platform(mod):
    mac = {k["path"]: k for k in mod.known_locations("/Users/ana", "darwin", {})}
    assert mac["/Users/ana/Library/Caches"]["regenerable"] is True
    assert mac["/Users/ana/.Trash"]["category"] == "trash"
    assert mac["/Users/ana/.ollama/models"]["regenerable"] is False

    win = {k["path"]: k for k in mod.known_locations(
        "C:\\Users\\Ana", "win32", {"LOCALAPPDATA": "E:\\Local", "TEMP": "E:\\T"})}
    assert win["E:\\T"]["category"] == "temp"
    assert "E:\\Local\\npm-cache" in win
    fallback = {k["path"] for k in mod.known_locations("C:\\Users\\Ana", "win32", {})}
    assert "C:\\Users\\Ana\\AppData\\Local\\Temp" in fallback

    linux = {k["path"]: k for k in mod.known_locations("/home/ana", "linux", {})}
    assert linux["/home/ana/.cache"]["category"] == "cache"
    assert "/home/ana/go/pkg/mod" in linux


def test_show_writes_home_as_tilde(mod, home):
    ctx = mod.make_ctx()
    assert ctx.show(str(home)) == "~"
    assert ctx.show(str(home / "a" / "b")) == os.path.join("~", "a", "b")
    assert ctx.show("/elsewhere") == "/elsewhere"


# ---------------------------------------------------------------- measuring

def test_reparse_points_are_links(mod):
    assert mod._reparse(SimpleNamespace(st_file_attributes=0x400)) is True
    assert mod._reparse(SimpleNamespace(st_file_attributes=0x10)) is False
    assert mod._reparse(SimpleNamespace()) is False


def test_measure(mod, tmp_path):
    put(tmp_path / "d" / "a", b"12345")
    put(tmp_path / "d" / "sub" / "b", b"123")
    os.symlink(tmp_path / "d", tmp_path / "link", target_is_directory=True)
    assert mod.measure(str(tmp_path / "d")) == 8
    assert mod.measure(str(tmp_path / "d" / "a")) == 5
    assert mod.measure(str(tmp_path / "link")) == os.lstat(tmp_path / "link").st_size  # the link, not its target
    assert mod.measure(str(tmp_path / "missing")) == 0


def test_digest_reads_up_to_the_limit(mod, tmp_path):
    a = put(tmp_path / "a", b"x" * (mod.MB + 10))
    b = put(tmp_path / "b", b"x" * mod.MB + b"y" * 10)
    assert mod._digest(str(a), mod.MB) == mod._digest(str(b), mod.MB)
    assert mod._digest(str(a)) != mod._digest(str(b))
    assert mod._digest(str(tmp_path / "missing")) is None


def test_walker_counts_errors_and_skips_reparse_points(mod, monkeypatch):
    class Entry:
        def __init__(self, name, st=None):
            self.name, self.path, self._st = name, "/fake/" + name, st

        def stat(self, follow_symlinks=True):
            if self._st is None:
                raise PermissionError("denied")
            return self._st

        def is_symlink(self):
            return False

    class Listing(list):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    junction = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400, st_size=0, st_mtime=1.0)
    plain = SimpleNamespace(st_mode=stat.S_IFREG, st_size=7, st_mtime=2.0)
    monkeypatch.setattr(os, "scandir", lambda p: Listing([Entry("locked"), Entry("junction", junction), Entry("f", plain)]))
    w = mod.Walker()
    assert w.walk("/fake") == (7, 1, 2.0)
    assert w.errors == 1


def test_walker_counts_an_unreadable_folder(mod, tmp_path):
    w = mod.Walker()
    assert w.walk(str(tmp_path / "missing")) == (0, 0, 0.0)
    assert w.errors == 1


def test_find_duplicates_stops_at_the_deadline(mod):
    groups, partial = mod.find_duplicates({10: ["/a", "/b"]}, time.monotonic() - 1, 5)
    assert (groups, partial) == ([], True)


def test_find_duplicates_ignores_lone_and_vanished_files(mod, tmp_path):
    a = put(tmp_path / "a", b"same")
    groups, partial = mod.find_duplicates({4: [str(a), str(tmp_path / "gone")], 9: [str(a)]}, math.inf, 5)
    assert (groups, partial) == ([], False)


def test_large_files_keep_only_the_top(mod, tmp_path):
    for i in range(4):
        put(tmp_path / f"f{i}", b"x" * (i + 1))
    w = mod.Walker(large_min=1, top=2)
    w.walk(str(tmp_path))
    assert sorted(b for b, _, _ in w.large) == [3, 4]


# ---------------------------------------------------------------- scan

def fake_home(home):
    put(home / "code" / "web" / "package.json", b"{}")
    put(home / "code" / "web" / "node_modules" / "left-pad" / "index.js", b"x" * 100, OLD)
    put(home / "code" / "web" / "node_modules" / "a" / "node_modules" / "b" / "i.js", b"y")
    put(home / "code" / "rs" / "Cargo.toml", b"")
    put(home / "code" / "rs" / "target" / "debug" / "app", b"z" * 50)
    put(home / "code" / "docs" / "target" / "notes.md", b"mine")  # no Cargo.toml: not junk
    put(home / "code" / "py" / ".venv" / "pyvenv.cfg", b"home = /usr")
    put(home / "code" / "py" / "venv" / "notes.txt", b"not a venv")
    put(home / "code" / "jv" / "build.gradle", b"")
    put(home / "code" / "jv" / ".gradle" / "x", b"g")
    put(home / ".gradle" / "gradle.properties", b"token=secret")  # the Gradle home: not junk
    put(home / "Downloads" / "setup.dmg", b"i" * 300, OLD)
    put(home / "Downloads" / "photos.zip", b"z" * 200, OLD)
    put(home / "Downloads" / "letter.pdf", b"p" * 100, OLD)
    put(home / "Downloads" / "today.pdf", b"t" * 400)
    put(home / "Downloads" / "old-folder" / "f", b"f" * 10, OLD)
    os.utime(home / "Downloads" / "old-folder", (OLD, OLD))
    put(home / "Movies" / "trip.mov", b"m" * 5000)
    put(home / "Desktop" / "trip copy.mov", b"m" * 5000)
    put(home / "Desktop" / "other.mov", b"n" * 5000)
    put(home / "Library" / "Mobile Documents" / "icloud.mov", b"c" * 9000)
    put(home / ".disk-cleanup-quarantine" / "b1" / "items" / "0" / "x", b"q" * 9000)
    (home / ".disk-cleanup-quarantine" / "b1" / "manifest.json").write_text(json.dumps({"created_ts": OLD, "items": []}))
    put(home.parent / "outside" / "big", b"b" * 9000)
    os.symlink(home.parent / "outside", home / "elsewhere", target_is_directory=True)


def test_scan_reports_every_list(run_main, home):
    fake_home(home)
    code, report, _ = run(run_main, "scan", "--large-mb", "0.004", "--dup-min-mb", "0.004", "--top", "10")
    assert code == 0
    assert report["roots"] == ["~"] and report["partial"] is False
    junk = {i["path"]: i for i in report["dev_junk"]["items"]}
    assert set(junk) == {os.path.join("~", *p) for p in (("code", "web", "node_modules"), ("code", "rs", "target"),
                                                          ("code", "py", ".venv"), ("code", "jv", ".gradle"))}
    assert report["dev_junk"]["by_kind"]["node_modules"]["count"] == 1
    assert {f["path"] for f in report["large_files"]} == {
        os.path.join("~", "Movies", "trip.mov"), os.path.join("~", "Desktop", "trip copy.mov"),
        os.path.join("~", "Desktop", "other.mov")}
    kinds = {os.path.basename(d["path"]): d["kind"] for d in report["old_downloads"]}
    assert kinds == {"setup.dmg": "installer", "photos.zip": "archive", "letter.pdf": "file", "old-folder": "folder"}
    [dup] = report["duplicates"]
    assert dup["copies"] == 2 and dup["wasted"] == 5000
    assert report["quarantine"]["batches"] == 1 and report["quarantine"]["oldest_days"] >= 199
    assert os.path.join("~", "Library", "Mobile Documents") in report["skipped"]
    assert report["scanned"]["bytes"] < 20000  # not the 9000-byte files in iCloud, the quarantine, or behind the link
    assert any(f["path"] == os.path.join("~", "Downloads") for f in report["biggest_folders"])


def test_scan_finds_known_locations_outside_the_roots(mod, home):
    put(home / ".npm" / "_cacache" / "index" / "c", b"c" * 10)
    put(home / ".ollama" / "models" / "blob", b"o" * 20)
    put(home / "code" / "f", b"f")
    report = mod.scan([str(home / "code")], mod.make_ctx())
    places = {p["path"]: p for p in report["known_locations"]}
    assert places[os.path.join("~", ".npm", "_cacache")]["bytes"] == 10
    assert places[os.path.join("~", ".ollama", "models")]["category"] == "ai-models"


def nested_ctx(mod, home):
    """A context whose known locations nest, as ~/.cache and ~/.cache/huggingface do on Linux."""
    ctx = mod.make_ctx()
    ctx.known = [{"path": str(home / "cache"), "category": "cache", "regenerable": True, "note": ""},
                 {"path": str(home / "cache" / "models"), "category": "ai-models", "regenerable": False, "note": ""}]
    return ctx


def test_scan_marks_a_location_inside_another(mod, home):
    put(home / "cache" / "models" / "m", b"h" * 20)
    report = mod.scan([str(home)], nested_ctx(mod, home))
    places = {p["path"]: p for p in report["known_locations"]}
    assert places[os.path.join("~", "cache", "models")]["inside"] == os.path.join("~", "cache")
    assert "inside" not in places[os.path.join("~", "cache")]


def test_contents_leave_out_a_location_listed_on_its_own(mod, home):
    put(home / "cache" / "pip" / "w", b"w")
    put(home / "cache" / "models" / "m", b"m")
    targets, refused, _ = mod.expand(["~/cache/*"], nested_ctx(mod, home))
    assert targets == [str(home / "cache" / "pip")]
    assert "on its own line" in refused[0]["reason"]


def test_scan_compares_whole_files_above_one_mb(mod, home):
    head = b"h" * mod.MB
    put(home / "a.bin", head + b"1" * 100)
    put(home / "b.bin", head + b"1" * 100)
    put(home / "c.bin", head + b"2" * 100)
    report = mod.scan([str(home)], mod.make_ctx(system="linux"), dup_min_mb=1)
    [dup] = report["duplicates"]
    assert [os.path.basename(p) for p in dup["paths"]] == ["a.bin", "b.bin"]


def test_scan_without_duplicates_and_out_of_time(run_main, home, tmp_path):
    put(home / "a", b"same")
    put(home / "b", b"same")
    out = tmp_path / "report.json"
    code, text, _ = run(run_main, "scan", "--no-duplicates", "--dup-min-mb", "0", "--out", str(out))
    assert code == 0 and "report written" in text
    assert json.loads(out.read_text())["duplicates"] == []
    code, report, _ = run(run_main, "scan", "--time-limit", "-1")
    assert report["partial"] is True and report["scanned"]["files"] == 0


def test_scan_refuses_a_missing_root(run_main, home):
    code, _, err = run(run_main, "scan", "--root", str(home / "nope"))
    assert code == 2 and "not a folder" in err


# ---------------------------------------------------------------- move

def test_dry_run_moves_nothing_and_reports_refusals(run_main, home, monkeypatch):
    put(home / ".npm" / "_cacache" / "index" / "w", b"w" * 30)
    put(home / "Documents" / "cv.pdf", b"cv")
    put(home / "notes.txt", b"n")
    stdin(monkeypatch, "# approved: A\n\n~/.npm/_cacache/*\n~/.npm/_cacache\n~/Documents\n~/notes.txt/*\n/*\n~/gone.txt\n")
    code, out, _ = run(run_main, "move", "--dry-run", "--from", "-")
    assert code == 1
    assert out["count"] == 1 and out["bytes"] == 30
    assert out["items"] == [{"path": os.path.join("~", ".npm", "_cacache", "index"), "bytes": 30}] and out["more"] == 0
    reasons = {r["path"]: r["reason"] for r in out["refused"]}
    assert "apps expect" in reasons["~/.npm/_cacache"]
    assert "personal" in reasons["~/Documents"]
    assert "nothing inside" in reasons["~/notes.txt/*"]
    assert "/*" in reasons  # the root of the drive: holds the home folder, or is outside it
    assert out["missing"] == ["~/gone.txt"]
    assert (home / ".npm" / "_cacache" / "index" / "w").exists()
    assert not (home / ".disk-cleanup-quarantine").exists()


def test_dry_run_lists_at_most_100(run_main, home):
    for i in range(101):
        put(home / "logs" / f"{i:03}.log", b"l")
    code, out, _ = run(run_main, "move", "--dry-run", str(home / "logs") + "/*")
    assert code == 0 and out["count"] == 101 and len(out["items"]) == 100 and out["more"] == 1


def test_move_list_restore_round_trip(run_main, home, tmp_path):
    put(home / "code" / "web" / "node_modules" / "x.js", b"x" * 10)
    put(home / "Downloads" / "fișier vechi.dmg", b"d" * 20)
    plan = put(tmp_path / "plan.txt", "~/code/web/node_modules\n~/code/web/node_modules/x.js\n~/Downloads/fișier vechi.dmg\n"
               .encode("utf-8"))
    code, out, _ = run(run_main, "move", "--from", str(plan), "--note", "B: old stuff")
    assert code == 0 and out["moved"] == 2 and out["bytes"] == 30  # x.js moves with its folder
    assert not (home / "code" / "web" / "node_modules").exists()
    batch = out["batch"]

    code, listed, _ = run(run_main, "list")
    [b] = listed["batches"]
    assert (b["batch"], b["note"], b["items"], b["age_days"]) == (batch, "B: old stuff", 2, 0)

    code, out, _ = run(run_main, "restore", batch, "--item", "~/Downloads/fișier vechi.dmg")
    assert code == 0 and out["restored"] == [os.path.join("~", "Downloads", "fișier vechi.dmg")]
    assert out["batch_removed"] is False
    assert (home / "Downloads" / "fișier vechi.dmg").read_bytes() == b"d" * 20

    put(home / "code" / "web" / "node_modules" / "new.js", b"n")  # reinstalled meanwhile
    code, out, _ = run(run_main, "restore", batch)
    assert code == 1 and "already exists" in out["skipped"][0]["reason"]
    (home / "code" / "web" / "node_modules" / "new.js").unlink()
    (home / "code" / "web" / "node_modules").rmdir()
    code, out, _ = run(run_main, "restore", batch)
    assert code == 0 and out["batch_removed"] is True
    assert (home / "code" / "web" / "node_modules" / "x.js").exists()
    assert run(run_main, "list")[1]["batches"] == []


def test_restore_reports_a_move_that_fails(run_main, home, monkeypatch, mod):
    put(home / "a.txt")
    batch = run(run_main, "move", str(home / "a.txt"))[1]["batch"]
    real_move = mod.shutil.move

    def broken(src, dst):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(mod.shutil, "move", broken)
    code, out, _ = run(run_main, "restore", batch)
    monkeypatch.setattr(mod.shutil, "move", real_move)
    assert code == 1 and out["skipped"][0]["reason"] == "Permission denied"


def test_restore_unknown_batch(run_main, home):
    code, _, err = run(run_main, "restore", "../etc")
    assert code == 2 and "no batch" in err


def test_move_temp_contents_but_not_the_folder(run_main, home):
    tmp = home.parent / "tmp"
    put(tmp / "build-1" / "o", b"o")
    code, out, _ = run(run_main, "move", str(tmp) + "/*", str(tmp), sys.executable, "--quarantine", str(home / "q"))
    assert code == 1 and out["moved"] == 1
    reasons = [r["reason"] for r in out["refused"]]
    assert any("apps expect" in r for r in reasons) and any("outside" in r for r in reasons)
    assert tmp.exists() and not (tmp / "build-1").exists()
    assert (home / "q").is_dir()


def test_move_refuses_children_it_must_not_move(run_main, home, monkeypatch):
    put(home / "proj" / ".git" / "HEAD", b"ref")
    code, out, _ = run(run_main, "move", "--dry-run", str(home / "proj" / ".git") + "/*")
    assert code == 1 and "git repository" in out["refused"][0]["reason"]
    put(home / "box" / "f")
    real = os.listdir

    def listdir(p):
        if str(p).endswith("box"):
            raise PermissionError(13, "Permission denied")
        return real(p)
    monkeypatch.setattr(os, "listdir", listdir)
    code, out, _ = run(run_main, "move", "--dry-run", "~/box/*")
    assert "cannot list it: Permission denied" in out["refused"][0]["reason"]


def test_move_with_nothing_to_move(run_main, home):
    code, _, err = run(run_main, "move")
    assert code == 2 and "nothing to move" in err


def test_move_records_failed_and_partial_items(run_main, home, monkeypatch, mod):
    put(home / "ok.txt", b"ok")
    put(home / "locked.txt", b"l")
    put(home / "half" / "f", b"h")
    real_move = mod.shutil.move

    def flaky(src, dst):
        name = os.path.basename(src)
        if name == "locked.txt":
            raise PermissionError(13, "in use")
        if name == "half":
            os.makedirs(dst)
            raise OSError(28, "No space left on device")
        return real_move(src, dst)
    monkeypatch.setattr(mod.shutil, "move", flaky)
    code, out, _ = run(run_main, "move", "~/ok.txt", "~/locked.txt", "~/half")
    assert code == 1 and out["moved"] == 1 and out["failed_count"] == 2
    assert {f["status"] for f in out["failed"]} == {"failed", "partial"}
    manifest = json.loads((home / ".disk-cleanup-quarantine" / out["batch"] / "manifest.json").read_text())
    assert sorted(i["status"] for i in manifest["items"]) == ["moved", "partial"]


def test_move_that_lands_nothing_leaves_no_batch(run_main, home, monkeypatch, mod):
    put(home / "locked.txt", b"l")

    def locked(src, dst):
        raise PermissionError(13, "in use")
    monkeypatch.setattr(mod.shutil, "move", locked)
    code, out, _ = run(run_main, "move", "~/locked.txt")
    assert code == 1 and out["batch"] is None
    assert os.listdir(home / ".disk-cleanup-quarantine") == []


def test_batch_names_never_collide(mod, tmp_path, monkeypatch):
    class Fixed:
        @staticmethod
        def now():
            from datetime import datetime
            return datetime(2026, 12, 14, 9, 0, 0)
    monkeypatch.setattr(mod, "datetime", Fixed)
    assert mod._new_batch(str(tmp_path / "q"))[0] == "20261214-090000"
    assert mod._new_batch(str(tmp_path / "q"))[0] == "20261214-090000-2"


def test_list_with_a_broken_manifest_and_stray_files(run_main, home):
    q = home / ".disk-cleanup-quarantine"
    put(q / "broken" / "manifest.json", b"{not json")
    put(q / "no-manifest" / "x")
    put(q / "last-scan.json", b"{}")
    code, out, _ = run(run_main, "list")
    assert [b["batch"] for b in out["batches"]] == ["broken"] and out["batches"][0]["items"] == 0


# ---------------------------------------------------------------- purge

def test_purge_needs_yes_and_a_choice(run_main, home):
    assert run(run_main, "purge", "b1")[0] == 2
    code, _, err = run(run_main, "purge", "--yes")
    assert code == 2 and "--older-than" in err


def test_purge_by_name_by_age_and_unknown(run_main, home):
    q = home / ".disk-cleanup-quarantine"
    put(q / "old" / "items" / "0" / "f", b"o" * 100)
    (q / "old" / "manifest.json").write_text(json.dumps({"created_ts": OLD, "items": []}))
    put(q / "new" / "items" / "0" / "f", b"n" * 10)
    (q / "new" / "manifest.json").write_text(json.dumps({"created_ts": time.time(), "items": []}))
    code, out, _ = run(run_main, "purge", "--older-than", "7", "--yes")
    assert code == 0 and out["purged"] == ["old"] and out["bytes"] >= 100
    code, out, _ = run(run_main, "purge", "new", "ghost", "--yes")
    assert code == 1 and out["purged"] == ["new"] and out["unknown"] == ["ghost"]
    assert os.listdir(q) == []


def test_purge_removes_read_only_folders(run_main, home):
    q = home / ".disk-cleanup-quarantine"
    locked = put(q / "b" / "items" / "0" / "mod" / "f.go", b"package x")
    (q / "b" / "manifest.json").write_text("{}")
    os.chmod(locked, stat.S_IREAD)
    os.chmod(locked.parent, stat.S_IREAD | stat.S_IEXEC)
    code, out, _ = run(run_main, "purge", "b", "--yes")
    assert code == 0 and not (q / "b").exists()


def test_force_retries_after_making_the_path_writable(mod, tmp_path):
    f = put(tmp_path / "ro" / "f")
    os.chmod(f, stat.S_IREAD)
    mod._force(os.unlink, str(f), None)
    assert not f.exists()
    called = []
    mod._force(called.append, str(tmp_path / "missing" / "x"), None)  # chmod fails, the retry still runs
    assert called == [str(tmp_path / "missing" / "x")]


def test_main_help_lists_the_commands(run_main):
    code, out, _ = run_main(CLEANUP, "--help")
    assert code == 0 and all(c in out for c in ("scan", "move", "restore", "purge"))
