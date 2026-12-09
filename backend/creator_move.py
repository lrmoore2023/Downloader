"""Move a creator's folder (everything in it) to another location.

Two ways a folder moves:

* **Same drive/share** — one rename of the whole folder, instant whatever its
  size. If that fails (Explorer or an antivirus holds a handle inside it), each
  file is renamed on its own instead, still instant per file; a file that is
  locked is copied, and its original is left behind to delete later.
* **Different drive/share** — copy-then-delete. Every file is copied to a
  ``.moving`` temp name, size-checked and only then given its real name; the
  source is untouched until *every* file has arrived, so a failure or a cancel
  part-way leaves the original folder whole (and removes the partial copy if the
  target folder was ours). Only then are the originals deleted.

The target may already exist (say, a copy the user started by hand): folders
merge, a file already at the target with the same size counts as moved, and a
file with the same name but a different size is a *conflict* — it stays where
it was and is reported, never overwritten.

Nothing here touches the creator index; ``Api`` re-points the record once
:func:`move_folder` says the folder's contents are at the new place.
"""

import errno
import os
import shutil
import time

TMP_SUFFIX = ".moving"
CHUNK = 8 * 1024 * 1024

# Explorer's thumbnail cache: often held open by Explorer itself, regenerated on
# demand, never worth failing (or reporting) a move over.
_DISPOSABLE = {"thumbs.db"}

# Windows: ERROR_NOT_SAME_DEVICE (17). POSIX: EXDEV.
_CROSS_DEVICE_WINERRORS = {17}


class Cancelled(Exception):
    pass


def norm(path):
    return os.path.normcase(os.path.normpath(path or ""))


def target_for(src, target_parent):
    """Where `src` lands when moved into `target_parent` (its folder name kept)."""
    name = os.path.basename(os.path.normpath(src))
    return os.path.join(os.path.normpath(target_parent), name)


def is_inside(path, folder):
    """True when `path` is `folder` or somewhere beneath it."""
    p, f = norm(path), norm(folder)
    return p == f or p.startswith(f.rstrip("\\/") + os.sep)


def _cross_device(err):
    return (getattr(err, "winerror", None) in _CROSS_DEVICE_WINERRORS
            or err.errno == errno.EXDEV)


def _walk_files(root):
    """[(relpath, size)] for every file under `root`, folders first-to-last."""
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for fn in sorted(filenames):
            full = os.path.join(dirpath, fn)
            try:
                size = os.path.getsize(full)
            except OSError:
                size = 0
            out.append((os.path.relpath(full, root), size))
    return out


def _remove_empty_dirs(root, keep_root=False):
    """Delete every empty folder under `root` (deepest first), then `root`."""
    if not os.path.isdir(root):
        return
    for dirpath, _dirs, _files in os.walk(root, topdown=False):
        if keep_root and norm(dirpath) == norm(root):
            continue
        try:
            os.rmdir(dirpath)
        except OSError:
            pass


def _retry(fn, attempts=3, delay=0.4):
    """Call fn, retrying a few times on PermissionError (a scanner or Explorer
    holding a file for a moment is the usual cause on Windows)."""
    for i in range(attempts):
        try:
            return fn()
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(delay)


def _copy_file(src, dst, on_bytes, should_cancel):
    """Copy src → dst via dst+.moving, size-checked, then renamed into place."""
    tmp = dst + TMP_SUFFIX
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    try:
        with open(src, "rb") as fi, open(tmp, "wb") as fo:
            while True:
                if should_cancel():
                    raise Cancelled()
                buf = fi.read(CHUNK)
                if not buf:
                    break
                fo.write(buf)
                on_bytes(len(buf))
        try:
            shutil.copystat(src, tmp)
        except OSError:
            pass
        want, got = os.path.getsize(src), os.path.getsize(tmp)
        if want != got:
            raise OSError(f"size mismatch after copy ({got} of {want} bytes)")
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


class MoveResult(dict):
    """status: moved | partial | failed | cancelled | missing.

    moved      — everything is at `dst` (originals deleted).
    partial    — the folder is at `dst`, but `leftover` files are still in `src`
                 (locked copies whose originals couldn't be deleted, or
                 conflicts); the creator should still point at `dst`.
    failed / cancelled — nothing usable moved; the creator stays at `src`.
    missing    — `src` doesn't exist (nothing to move).
    """


def move_folder(src, dst, progress=None, should_cancel=None):
    """Move everything in `src` to `dst` (see the module docstring).

    progress(dict) is called with {phase, files_done, files_total, bytes_done,
    bytes_total, current}. Returns a MoveResult.
    """
    progress = progress or (lambda d: None)
    should_cancel = should_cancel or (lambda: False)
    src, dst = os.path.normpath(src), os.path.normpath(dst)
    res = MoveResult(src=src, dst=dst, method="", files=0, bytes=0,
                     leftover=[], conflicts=[], error="")

    if norm(src) == norm(dst):
        res.update(status="failed", error="It's already in that folder.")
        return res
    if is_inside(dst, src):
        res.update(status="failed", error="Can't move a folder inside itself.")
        return res
    if not os.path.isdir(src):
        res.update(status="missing")
        return res

    os.makedirs(os.path.dirname(dst), exist_ok=True)

    # 1. The whole folder in one rename (same drive, target free).
    if not os.path.exists(dst):
        try:
            _retry(lambda: os.rename(src, dst))
            files = _walk_files(dst)
            res.update(status="moved", method="rename", files=len(files),
                       bytes=sum(s for _, s in files))
            progress({"phase": "done", "files_done": len(files),
                      "files_total": len(files), "bytes_done": res["bytes"],
                      "bytes_total": res["bytes"], "current": ""})
            return res
        except OSError as e:
            cross = _cross_device(e)
    else:
        cross = None   # unknown yet: find out on the first file

    files = _walk_files(src)
    total_bytes = sum(s for _, s in files)
    state = {"files_done": 0, "bytes_done": 0, "last": 0.0}

    def report(phase, current="", force=False):
        now = time.monotonic()
        if not force and now - state["last"] < 0.25:
            return
        state["last"] = now
        progress({"phase": phase, "files_done": state["files_done"],
                  "files_total": len(files), "bytes_done": state["bytes_done"],
                  "bytes_total": total_bytes, "current": current})

    def add_bytes(n):
        state["bytes_done"] += n
        report("copy" if cross else "move")

    if cross is None:
        try:
            cross = os.stat(src).st_dev != os.stat(os.path.dirname(dst)).st_dev
        except OSError:
            cross = False

    if cross:
        free = shutil.disk_usage(os.path.dirname(dst)).free
        if free < total_bytes:
            res.update(status="failed", error=(
                f"Not enough free space at the new location "
                f"({total_bytes / 1e9:.1f} GB needed, {free / 1e9:.1f} GB free)."))
            return res
        return _copy_then_delete(src, dst, files, res, state, report, add_bytes,
                                 should_cancel)
    return _rename_each(src, dst, files, res, state, report, add_bytes)


def _same_file_there(s, d):
    try:
        return os.path.getsize(s) == os.path.getsize(d)
    except OSError:
        return False


def _rename_each(src, dst, files, res, state, report, add_bytes):
    """Same drive: rename file by file; copy any that are locked (their
    originals become leftovers). Always ends with the folder at `dst`."""
    res["method"] = "rename-each"
    for rel, size in files:
        s, d = os.path.join(src, rel), os.path.join(dst, rel)
        report("move", rel)
        if os.path.basename(rel).lower() in _DISPOSABLE:
            try:
                os.remove(s)
            except OSError:
                pass
            continue
        if os.path.exists(d):
            if _same_file_there(s, d):
                try:
                    os.remove(s)
                except OSError:
                    res["leftover"].append(rel)
            else:
                res["conflicts"].append(rel)
            state["files_done"] += 1
            continue
        os.makedirs(os.path.dirname(d), exist_ok=True)
        try:
            _retry(lambda: os.rename(s, d))
            state["bytes_done"] += size
        except OSError:
            try:
                _copy_file(s, d, add_bytes, lambda: False)
            except OSError:
                res["leftover"].append(rel)
                state["files_done"] += 1
                continue
            try:
                os.remove(s)
            except OSError:
                res["leftover"].append(rel)
        state["files_done"] += 1
        res["files"] += 1
        res["bytes"] += size
    report("done", force=True)
    _remove_empty_dirs(src)
    res["status"] = "partial" if (res["leftover"] or res["conflicts"]) else "moved"
    return res


def _copy_then_delete(src, dst, files, res, state, report, add_bytes, should_cancel):
    """Different drive: copy everything first; delete originals only once all
    of it is safely there."""
    res["method"] = "copy"
    dst_existed = os.path.exists(dst)
    created = []   # files this run wrote (removed again on failure/cancel)
    try:
        for rel, size in files:
            if should_cancel():
                raise Cancelled()
            s, d = os.path.join(src, rel), os.path.join(dst, rel)
            report("copy", rel)
            if os.path.basename(rel).lower() in _DISPOSABLE:
                continue
            if os.path.exists(d):
                if _same_file_there(s, d):
                    state["bytes_done"] += size
                else:
                    res["conflicts"].append(rel)
                state["files_done"] += 1
                continue
            _copy_file(s, d, add_bytes, should_cancel)
            created.append(d)
            state["files_done"] += 1
            res["files"] += 1
            res["bytes"] += size
    except Cancelled:
        _undo_copy(dst, created, dst_existed)
        res.update(status="cancelled", files=0, bytes=0)
        return res
    except OSError as e:
        _undo_copy(dst, created, dst_existed)
        res.update(status="failed", files=0, bytes=0,
                   error=f"Copy failed, nothing was moved: {e}")
        return res

    # Everything is there: now the originals can go.
    conflicts = set(res["conflicts"])
    for i, (rel, _size) in enumerate(files):
        if rel in conflicts:
            continue
        report("cleanup", rel)
        try:
            _retry(lambda: os.remove(os.path.join(src, rel)))
        except OSError:
            if os.path.basename(rel).lower() not in _DISPOSABLE:
                res["leftover"].append(rel)
    report("done", force=True)
    _remove_empty_dirs(src)
    res["status"] = "partial" if (res["leftover"] or res["conflicts"]) else "moved"
    return res


def _undo_copy(dst, created, dst_existed):
    for p in created:
        try:
            os.remove(p)
        except OSError:
            pass
    if dst_existed:
        return
    _remove_empty_dirs(dst)
