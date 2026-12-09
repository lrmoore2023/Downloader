"""Moving a creator's folder (and everything in it) to another location.

Same drive: one rename. Locked folder: file-by-file renames. Other drive:
copy everything first, delete the originals only once all of it arrived, so a
failure or cancel leaves the original folder whole. Existing targets merge and
never overwrite. The creator record is re-keyed to the new folder with every
other field kept.
"""

import errno
import os
import threading

import pytest

from backend import api, creator_move


def _make(root, files):
    for rel, data in files.items():
        p = os.path.join(root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)


def _tree(root):
    out = {}
    for dp, _d, fns in os.walk(root):
        for fn in fns:
            p = os.path.join(dp, fn)
            with open(p, "rb") as f:
                out[os.path.relpath(p, root).replace("\\", "/")] = f.read()
    return out


FILES = {
    "2026/2026.01.01 - Fanbox - a.mp4": b"v" * 1000,
    "Images/2026/2026.01.01 - Fanbox - a_1.png": b"i" * 300,
    "Subscribestar/Images/2025/x.jpg": b"s" * 50,
    "_pawchive_links.json": b"{}",
    ".pawchive-archive.db": b"db",
}


def _no_rename(monkeypatch):
    """Simulate a different drive: every rename is cross-device."""
    def boom(a, b):
        raise OSError(errno.EXDEV, "cross-device")
    monkeypatch.setattr(creator_move.os, "rename", boom)


def test_same_drive_renames_whole_folder(tmp_path):
    src, dst = tmp_path / "A" / "Artist", tmp_path / "B" / "Artist"
    _make(src, FILES)
    res = creator_move.move_folder(str(src), str(dst))
    assert res["status"] == "moved" and res["method"] == "rename"
    assert _tree(dst) == {k: v for k, v in FILES.items()}
    assert not src.exists()


def test_other_drive_copies_then_deletes(tmp_path, monkeypatch):
    _no_rename(monkeypatch)
    src, dst = tmp_path / "A" / "Artist", tmp_path / "B" / "Artist"
    _make(src, FILES)
    seen = []
    res = creator_move.move_folder(str(src), str(dst), progress=seen.append)
    assert res["status"] == "moved" and res["method"] == "copy"
    assert res["files"] == len(FILES)
    assert _tree(dst) == FILES
    assert not src.exists()
    assert seen and seen[-1]["phase"] == "done"
    assert not any(n.endswith(creator_move.TMP_SUFFIX) for n in _tree(dst))


def test_copy_cancel_leaves_original_whole_and_cleans_target(tmp_path, monkeypatch):
    _no_rename(monkeypatch)
    src, dst = tmp_path / "A" / "Artist", tmp_path / "B" / "Artist"
    _make(src, FILES)
    calls = {"n": 0}

    def cancel_later():
        calls["n"] += 1
        return calls["n"] > 3
    res = creator_move.move_folder(str(src), str(dst), should_cancel=cancel_later)
    assert res["status"] == "cancelled"
    assert _tree(src) == FILES
    assert not dst.exists()


def test_copy_failure_moves_nothing(tmp_path, monkeypatch):
    _no_rename(monkeypatch)
    src, dst = tmp_path / "A" / "Artist", tmp_path / "B" / "Artist"
    _make(src, FILES)
    real = creator_move._copy_file
    count = {"n": 0}

    def flaky(s, d, on_bytes, cancel):
        count["n"] += 1
        if count["n"] == 3:
            raise OSError("disk error")
        return real(s, d, on_bytes, cancel)
    monkeypatch.setattr(creator_move, "_copy_file", flaky)
    res = creator_move.move_folder(str(src), str(dst))
    assert res["status"] == "failed" and "nothing was moved" in res["error"]
    assert _tree(src) == FILES
    assert not dst.exists()


def test_merge_into_existing_folder_never_overwrites(tmp_path):
    src, dst = tmp_path / "A" / "Artist", tmp_path / "B" / "Artist"
    _make(src, FILES)
    _make(dst, {"2026/2026.01.01 - Fanbox - a.mp4": b"v" * 1000,     # same file
                "_pawchive_links.json": b'{"other": 1}',             # different
                "keep.txt": b"mine"})
    res = creator_move.move_folder(str(src), str(dst))
    assert res["status"] == "partial"
    assert res["conflicts"] == ["_pawchive_links.json"]
    got = _tree(dst)
    assert got["_pawchive_links.json"] == b'{"other": 1}'
    assert got["keep.txt"] == b"mine"
    assert got["Images/2026/2026.01.01 - Fanbox - a_1.png"] == b"i" * 300
    # Only the conflicting file stays behind.
    assert _tree(src) == {"_pawchive_links.json": b"{}"}


def test_locked_folder_falls_back_to_each_file(tmp_path, monkeypatch):
    src, dst = tmp_path / "A" / "Artist", tmp_path / "B" / "Artist"
    _make(src, FILES)
    real = os.rename

    def no_dir_rename(a, b):
        if os.path.isdir(a):
            raise PermissionError(13, "in use")
        return real(a, b)
    monkeypatch.setattr(creator_move.os, "rename", no_dir_rename)
    monkeypatch.setattr(creator_move.time, "sleep", lambda s: None)
    res = creator_move.move_folder(str(src), str(dst))
    assert res["status"] == "moved" and res["method"] == "rename-each"
    assert _tree(dst) == FILES
    assert not src.exists()


def test_refuses_same_and_inside(tmp_path):
    src = tmp_path / "A" / "Artist"
    _make(src, FILES)
    assert creator_move.move_folder(str(src), str(src))["status"] == "failed"
    assert creator_move.move_folder(str(src), str(src / "Artist"))["status"] == "failed"
    assert _tree(src) == FILES


# ── Api ─────────────────────────────────────────────────────────────

@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "STATE_FILE", str(tmp_path / "app_state.json"))
    monkeypatch.setattr(api, "STATE_BACKUP_DIR", str(tmp_path / "app_state.backups"))
    monkeypatch.setattr(api, "APP_DIR", str(tmp_path))
    a = api.Api.__new__(api.Api)
    a._state_lock = threading.Lock()
    a._aux_cancel = threading.Event()
    a._creator_runner = None
    a._creator_aux_thread = None
    a._pushed = []
    a._push_js = lambda name, data: a._pushed.append((name, data))
    a._configure_media = lambda state: None
    return a


def _creator(app, dest, **extra):
    res = app.save_creator({"destination": str(dest),
                            "links": [{"url": "https://pawchive.pw/fanbox/user/1"}],
                            **extra})
    return res["id"]


def test_move_repoints_record_and_keeps_fields(app, tmp_path):
    old = tmp_path / "Furry" / "Furry" / "Artist"
    cid = _creator(app, old, latest_range={"start": 2024, "end": None})
    _make(old, FILES)
    app.save_state({"last_creator": cid})
    target = tmp_path / "Hentai" / "2D"

    plans = app.preview_move([cid], str(target))["plans"]
    assert plans[0]["status"] == "ok"
    assert plans[0]["dst"].endswith("Hentai/2D/Artist")

    app._run_move([cid], str(target))
    name, done = app._pushed[-1]
    assert name == "onMoveComplete"
    r = done["results"][0]
    assert r["status"] == "moved"
    state = app.load_state()
    assert cid not in state["creators"]
    rec = state["creators"][r["new_id"]]
    assert rec["destination"] == app._fwd(str(target / "Artist"))
    assert (rec["category"], rec["subcategory"]) == ("Hentai", "2D")
    assert rec["latest_range"] == {"start": 2024, "end": None}
    assert len(rec["links"]) == 1
    assert state["last_creator"] == r["new_id"]
    assert _tree(target / "Artist") == FILES


def test_move_blocked_when_another_creator_has_the_folder(app, tmp_path):
    a = _creator(app, tmp_path / "X" / "Artist")
    _creator(app, tmp_path / "Y" / "Artist")
    plan = app.preview_move([a], str(tmp_path / "Y"))["plans"][0]
    assert plan["status"] == "error" and "already uses" in plan["note"]


def test_move_targets_list_parents_with_counts(app, tmp_path):
    _creator(app, tmp_path / "Furry" / "Furry" / "A")
    _creator(app, tmp_path / "Furry" / "Furry" / "B")
    _creator(app, tmp_path / "Real" / "Creators" / "C")
    targets = {t["label"]: t["count"] for t in app.list_move_targets()}
    assert targets == {"Furry · Furry": 2, "Real · Real": 1}


def test_failed_move_leaves_record(app, tmp_path, monkeypatch):
    old = tmp_path / "A" / "Artist"
    cid = _creator(app, old)
    _make(old, FILES)
    monkeypatch.setattr(creator_move, "move_folder",
                        lambda *a, **k: {"status": "failed", "error": "nope"})
    app._run_move([cid], str(tmp_path / "B"))
    r = app._pushed[-1][1]["results"][0]
    assert r["status"] == "failed" and r["note"] == "nope"
    assert cid in app.load_state()["creators"]
