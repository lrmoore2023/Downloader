import base64
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone

import webview

from backend.cookie_manager import validate_cookies_file, extract_from_browser, get_available_browsers
from backend.coomerfans_runner import CoomerfansRunner
from backend.coomerfans_scraper import parse_creator_url, make_session, BASE
from backend.coomerfans_verify import find_broken, repair_broken
from backend.coomerfans_archive import Archive as CfArchive
from backend.pawchive_scraper import (
    parse_creator_url as pw_parse_creator_url, make_session as pw_make_session,
    fetch_profile as pw_fetch_profile, creator_url as pw_creator_url,
    link_is_filtered, DEFAULT_LINK_FILTERS,
    BASE as PW_BASE, MIRROR_BASE as PW_MIRROR_BASE,
)
from backend.pawchive_links import PawchiveLinks
from backend import pawchive_cf
from backend import site_login
from backend.ext_bridge import ExtBridge
from backend.derpibooru_scraper import (
    parse_creator_url as db_parse_creator_url, query_label as db_query_label,
    search_url as db_search_url,
)
from backend.discord_scraper import (
    parse_creator_url as dc_parse_creator_url, channel_url as dc_channel_url,
    channel_name as dc_channel_name, make_session as dc_make_session,
    whoami as dc_whoami,
)
from backend.creator_runner import (
    CreatorRunner, filter_links, link_label, cf_archive_path,
    pawchive_archive_path, twitter_archive_path, derpibooru_archive_path,
    discord_archive_path, errors_db_path, extract_into_folders, fetch_prefs, is_track_only,
    simpcity_archive_path, bluesky_archive_path, LINK_COLLECTING,
)
from backend import bluesky as bsky
from backend import site_layout
from backend import creator_move
from backend import album_track_runner as album_track
from backend import simpcity_scraper as simpcity
from backend.download_errors import open_readonly as open_errors_store
from backend import album_sites
from backend.album_runner import AlbumRunner, album_state_dir, album_errors_db
from backend import pmv_tracker as pt
from backend.pmv_runner import PmvRunner
from backend import pmv_check as pmvc
from backend import pmv_feeds as pmvf
from backend import r34video_scraper as r34
from backend import iwara_scraper as iw
from backend import hmvmania_scraper as hmv
from backend import pmvhaven_scraper as pmvh
from backend import twitter_pmv as twp
from backend.site_health import SiteHealth
from backend.library_import import scan_library
from backend.media_library import scan_creator_media
from backend.media_server import MediaServer
from backend import dedupe, dedupe_apply
from backend import media_hash
from backend.media_sig_cache import SigCache, cache_path

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_FILE = os.path.join(APP_DIR, "app_state.json")
# Rolling, timestamped snapshots of the state so no single file is a point of
# failure. Written whenever the creator index changes; pruned to the last N.
STATE_BACKUP_DIR = os.path.join(APP_DIR, "app_state.backups")
STATE_BACKUP_KEEP = 40
# A second, off-machine copy of the creator index, written into the NAS archive
# dir beside the archive DBs. app_state.json lived only on the app's own drive;
# when that drive died the whole index went with it while every archive DB
# survived on the NAS. These snapshots carry NO credentials (see
# _nas_backup_payload) because the archive dir is a shared network location.
NAS_BACKUP_DIRNAME = ".state-backups"
NAS_BACKUP_KEEP = 20
# The API keys/tokens, kept apart from the index snapshots in one plain file in
# the same NAS folder so a clean install gets them back too. The user chose an
# unencrypted file (2026-11-02) knowing the archive dir is a shared share.
# Cookie jars are left out: they are session-bound and expire anyway.
NAS_KEYS_FILENAME = "api_keys.json"
NAS_KEY_FIELDS = ("derpibooru_api_key", "pmvhaven_api_key", "discord_token",
                  "discord_token_type", "iwara_email", "iwara_password",
                  "iwara_token", "bluesky_username", "bluesky_app_password",
                  "bluesky_pds")
AVATAR_DIR = os.path.join(APP_DIR, ".avatars")


def _sniff_image_mime(data):
    """Image MIME from magic bytes (gif/png/jpeg/webp), or None if not an image.
    Pawchive serves icons as 'application/octet-stream', so the header can't be
    trusted — and the real type must ride along in the data URI so GIFs animate."""
    if not data or len(data) < 12:
        return None
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _replace_with_retry(src, dst, attempts=10, delay=0.1):
    """os.replace(src, dst) hardened against transient Windows locks.

    On Windows the destination can be momentarily held open by antivirus
    real-time scanning, the Search indexer, or a cloud-sync/backup agent
    (E:\\Photos is exactly the kind of folder those watch). MoveFileEx then
    fails with WinError 5 (access denied) even though nothing is permanently
    wrong, so retry a few times with a short backoff before giving up.
    """
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            # If the destination picked up a read-only attribute, clear it.
            try:
                if os.path.exists(dst):
                    os.chmod(dst, stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass
            time.sleep(delay)


class Api:

    # Class-level: serializes the off-machine index mirror across every Api
    # instance, and exists even on instances built with __new__ (the tests do
    # that to skip MediaServer/window setup).
    _nas_backup_lock = threading.Lock()
    def __init__(self):
        self._window = None
        self._creator_runner = None          # active download orchestrator
        self._creator_thread = None
        self._creator_aux_thread = None       # verify/repair worker
        self._aux_cancel = threading.Event()  # cancel for verify/repair
        self._album_runner = None             # active Albums-tab download
        self._album_thread = None
        self._verify_broken = []              # [{link, broken:[...]}] from last verify
        self._state_lock = threading.Lock()   # serialize app_state.json writes
        self._media = MediaServer()           # local streaming/thumbnail server
        # Duplicates panel: last scan (groups keyed by id) + extra thumbnail roots
        # (arbitrary ref/check folders) + apply result.
        self._dupe_result = None
        self._dupe_groups = {}
        self._dupe_ctx = {}
        self._dupe_extra_roots = []
        self._dupe_apply = None
        # PMV tracker fetch job (metadata only). Its own slot: it never blocks,
        # and is never blocked by, a creator download.
        self._pmv_runner = None
        self._pmv_thread = None
        self._pmv_cancel = threading.Event()
        # Localhost receiver for the Chrome extension's "send sign-in" button.
        self._ext_bridge = ExtBridge(self._on_ext_session)

    def set_window(self, window):
        self._window = window
        try:
            self._media.start()
        except Exception:
            pass
        try:
            self._ext_bridge.start()
        except Exception:
            pass
        self._ensure_backup_seed()

    # ── path helpers ───────────────────────────────────────────────

    @staticmethod
    def _fwd(path):
        """Forward-slashed, trailing-slash-trimmed path (for storage/display)."""
        return (path or "").replace("\\", "/").rstrip("/")

    @staticmethod
    def _norm_dest(path):
        """Stable creator key: forward-slashed, trimmed, lowercased."""
        return (path or "").replace("\\", "/").rstrip("/").lower()

    @staticmethod
    def _basename(path):
        return ((path or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1])

    @staticmethod
    def _extract_username(url):
        """Extract the Twitter/X username from a URL (or None)."""
        m = re.search(r"(?:x\.com|twitter\.com)/([A-Za-z0-9_]+)", url or "")
        return m.group(1).lower() if m else None

    # ── State persistence ──────────────────────────────────────────

    def _default_state(self):
        return {
            "creators": {},
            "archive_dir": "",
            "library_root": "",
            "cf_concurrency": 5,
            "pawchive_concurrency": 6,
            # Cloudflare access for pawchive.pw: a cookies.txt (with cf_clearance) and
            # the exact UA that earned it, captured by connect_pawchive(). See
            # pawchive_cf / pawchive_scraper.make_session.
            "pawchive_cookies_path": "",
            "pawchive_user_agent": "",
            "pawchive_cf_captured_at": "",
            "cookies_path": "",
            "cookies_browser": "",
            "auth_method": "file",
            "derpibooru_api_key": "",
            "derpibooru_filter_id": "56027",
            "discord_token": "",
            "discord_token_type": "user",
            # Bluesky sign-in (optional): handle + app password, and the
            # account's PDS (only used for self-hosted accounts). Credentials.
            "bluesky_username": "",
            "bluesky_app_password": "",
            "bluesky_pds": "",
            "last_creator": "",
            # Albums tab — a registry isolated from the regular downloader's
            # `creators`. Each: {id, name, root_dir, links:[{url, site, password,
            # title, subfolder, file_count, first_downloaded, last_run}]}.
            "album_creators": {},
            "last_album_creator": "",
            # PMV tab — tracked PMV creators (metadata only, never downloads).
            # Each: {id, name, notes, tags, links:[{platform, url, user_id, username,
            # display_name, service?, site_code}], created}. Per-video manifests live
            # under <archive_dir>/pmv/<pc_id>/ (see pmv_tracker).
            "pmv_creators": {},
            "pmv_last_fetch": {},        # {pc_id: iso} — kept out of pmv_creators so a
                                         # fetch doesn't roll a new index snapshot
            "last_pmv_creator": "",
            "pmv_sort": "name",
            # iwara login (optional; some uploads are hidden from guests). Stored
            # locally like discord_token; the NAS mirror never carries it.
            "iwara_email": "",
            "iwara_password": "",
            "iwara_token": "",
            # Signed-in sessions for the PMV "Check for new" feeds (site_login).
            # Credentials: local only, never in the NAS payload (whitelisted).
            "r34video_cookies_path": "",
            "r34video_signed_in_at": "",
            "pawchive_signed_in_at": "",
            "pmvhaven_api_key": "",
            # SimpCity sign-in (Creator tab thread tracking). Local only.
            "simpcity_cookies_path": "",
            "simpcity_signed_in_at": "",
            "simpcity_user_agent": "",
            "window": {},
        }

    @staticmethod
    def _backup_stamp():
        return datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]

    @staticmethod
    def _parse_state_file(path):
        """Parse a state file → dict, or None if missing/unreadable/unparseable.
        Tolerates a partially-written file by salvaging the leading JSON object."""
        try:
            with open(path, "r", encoding="utf-8") as f:
                txt = f.read()
        except OSError:
            return None
        if not txt.strip():
            return None
        try:
            obj = json.loads(txt)
        except json.JSONDecodeError:
            try:
                obj, _ = json.JSONDecoder().raw_decode(txt.lstrip())
            except Exception:
                return None
        return obj if isinstance(obj, dict) else None

    def _newest_backup_state(self):
        """Newest rolling backup that has a non-empty creator index, or None."""
        try:
            names = sorted(
                (n for n in os.listdir(STATE_BACKUP_DIR)
                 if n.startswith("app_state-") and n.endswith(".json")),
                reverse=True)
        except OSError:
            return None
        for name in names:
            obj = self._parse_state_file(os.path.join(STATE_BACKUP_DIR, name))
            if isinstance(obj, dict) and obj.get("creators"):
                return obj
        return None

    def _read_state_unlocked(self):
        """Load the live state, hardened against transient read failures.

        Crucially it NEVER discards the live file just because a single read
        failed: a concurrent atomic replace (or AV/indexer lock) can make one
        read come back empty/partial, and the old code treated that as
        corruption — renaming the (perfectly good) file to .corrupt and
        returning an empty state, which then got persisted and wiped the whole
        creator index. Instead we retry, and only if the file is *genuinely*
        unparsable do we quarantine it (under a unique name, never clobbering a
        prior copy) and self-heal from the newest good backup rather than
        returning blank. Callers that mutate state already hold _state_lock."""
        if not os.path.exists(STATE_FILE):
            restored = self._newest_backup_state()
            return restored if restored is not None else self._default_state()

        for attempt in range(5):
            obj = self._parse_state_file(STATE_FILE)
            if isinstance(obj, dict):
                return obj
            if attempt < 4:
                time.sleep(0.1)   # let a concurrent replace settle, then retry

        # Genuinely damaged after retries. Preserve it for inspection without
        # overwriting any earlier copy, then recover — never return empty when
        # a backup exists.
        try:
            os.replace(STATE_FILE, STATE_FILE + ".corrupt-" + self._backup_stamp())
        except OSError:
            pass
        restored = self._newest_backup_state()
        return restored if restored is not None else self._default_state()

    def load_state(self):
        with self._state_lock:
            return self._read_state_unlocked()

    def _backup_state(self, state):
        """Snapshot state to a rolling, timestamped backup so the live file is
        never a single point of failure. Never snapshots an empty creator index
        (that is the failure state we must not propagate) and prunes to the last
        STATE_BACKUP_KEEP. Any failure here is swallowed — a backup problem must
        never break a save."""
        if not (state.get("creators") or {}):
            return
        try:
            os.makedirs(STATE_BACKUP_DIR, exist_ok=True)
            path = os.path.join(STATE_BACKUP_DIR, f"app_state-{self._backup_stamp()}.json")
            fd, tmp = tempfile.mkstemp(dir=STATE_BACKUP_DIR, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(state, f, indent=2)
            _replace_with_retry(tmp, path)
            names = sorted(n for n in os.listdir(STATE_BACKUP_DIR)
                           if n.startswith("app_state-") and n.endswith(".json"))
            for stale in names[:-STATE_BACKUP_KEEP]:
                try:
                    os.remove(os.path.join(STATE_BACKUP_DIR, stale))
                except OSError:
                    pass
        except Exception:
            pass
        # Separate try: a NAS problem must not cost us the local snapshot.
        try:
            self._backup_state_nas(state)
        except Exception:
            pass

    def _nas_backup_dir(self, state):
        """<archive_dir>/.state-backups, or None when no archive dir is set."""
        d = (state.get("archive_dir") or "").strip()
        if not d:
            return None
        return os.path.join(d, NAS_BACKUP_DIRNAME)

    @staticmethod
    def _nas_backup_payload(state):
        """What goes off-machine: the creator index and the two path settings
        needed to make sense of it — deliberately NOT the whole state.

        app_state.json also holds a Discord token, a derpibooru API key and
        cookie-file paths; the archive dir is a shared network share, so
        credentials must not be copied there.
        """
        return {
            "creators": state.get("creators") or {},
            "pmv_creators": state.get("pmv_creators") or {},
            "archive_dir": state.get("archive_dir", ""),
            "library_root": state.get("library_root", ""),
            "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    def _backup_state_nas(self, state):
        """Mirror the creator index to the NAS, off the main thread.

        Runs in a daemon thread because save_state holds the state lock while it
        backs up and the archive dir is a network share — a slow or offline NAS
        must never stall a save. Failures are swallowed for the same reason.
        """
        root = self._nas_backup_dir(state)
        if not root:
            return
        payload = self._nas_backup_payload(state)
        stamp = self._backup_stamp()

        def write():
            with self._nas_backup_lock:
                try:
                    os.makedirs(root, exist_ok=True)
                    path = os.path.join(root, f"app_state-{stamp}.json")
                    fd, tmp = tempfile.mkstemp(dir=root, suffix=".tmp")
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        json.dump(payload, f, indent=2)
                    _replace_with_retry(tmp, path)
                    names = sorted(n for n in os.listdir(root)
                                   if n.startswith("app_state-") and n.endswith(".json"))
                    for stale in names[:-NAS_BACKUP_KEEP]:
                        try:
                            os.remove(os.path.join(root, stale))
                        except OSError:
                            pass
                except Exception:
                    pass

        threading.Thread(target=write, daemon=True).start()

    @staticmethod
    def _key_values(state):
        return {k: state.get(k, "") or "" for k in NAS_KEY_FIELDS}

    def _backup_keys_nas(self, state):
        """Update <archive_dir>/.state-backups/api_keys.json with the current
        keys, off the main thread for the same reason as the index mirror.

        Only non-empty values are written over what is there: a fresh install
        pointing at the archive dir (keys still blank) must not wipe the very
        copy it is about to recover from."""
        root = self._nas_backup_dir(state)
        if not root:
            return
        current = {k: v for k, v in self._key_values(state).items() if v}
        if not current:
            return

        def write():
            with self._nas_backup_lock:
                try:
                    path = os.path.join(root, NAS_KEYS_FILENAME)
                    payload = self._parse_state_file(path) if os.path.isfile(path) else None
                    payload = payload if isinstance(payload, dict) else {}
                    payload.update(current)
                    payload["saved_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    os.makedirs(root, exist_ok=True)
                    fd, tmp = tempfile.mkstemp(dir=root, suffix=".tmp")
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        json.dump(payload, f, indent=2)
                    _replace_with_retry(tmp, path)
                except Exception:
                    pass

        threading.Thread(target=write, daemon=True).start()

    def _ensure_backup_seed(self):
        """At startup, guarantee at least one recovery point exists for the
        current (healthy) state, so even a session that never edits anything
        still has a snapshot to fall back on."""
        try:
            has_any = os.path.isdir(STATE_BACKUP_DIR) and any(
                n.startswith("app_state-") and n.endswith(".json")
                for n in os.listdir(STATE_BACKUP_DIR))
        except OSError:
            has_any = False
        if not has_any:
            self._backup_state(self.load_state())
        # Keys saved before the NAS copy existed would otherwise only reach it
        # the next time one of them changes.
        try:
            state = self.load_state()
            root = self._nas_backup_dir(state)
            if (root and any(self._key_values(state).values())
                    and not os.path.isfile(os.path.join(root, NAS_KEYS_FILENAME))):
                self._backup_keys_nas(state)
        except Exception:
            pass

    def save_state(self, state):
        # Merge into existing state so partial updates from the UI (which omit
        # keys like creators / window) never clobber data managed elsewhere.
        # Locked + atomic (write temp, then os.replace) so concurrent saves from
        # the UI / download / window-geometry threads can't corrupt the file.
        with self._state_lock:
            merged = self._read_state_unlocked()
            prev_creators = json.dumps(merged.get("creators", {}), sort_keys=True)
            prev_pmv = json.dumps(merged.get("pmv_creators", {}), sort_keys=True)
            prev_keys = self._key_values(merged)
            prev_archive = merged.get("archive_dir", "")
            merged.update(state or {})
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(STATE_FILE), suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(merged, f, indent=2)
                _replace_with_retry(tmp, STATE_FILE)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            # Roll a backup only when a creator index actually changed (regular
            # or PMV), so frequent window-geometry saves don't churn the backup set.
            if (json.dumps(merged.get("creators", {}), sort_keys=True) != prev_creators
                    or json.dumps(merged.get("pmv_creators", {}), sort_keys=True) != prev_pmv):
                self._backup_state(merged)
            if (self._key_values(merged) != prev_keys
                    or merged.get("archive_dir", "") != prev_archive):
                try:
                    self._backup_keys_nas(merged)
                except Exception:
                    pass

    # ── Migration: legacy artist_map/cf_artist_map → creators ───────

    def migrate_state(self):
        """One-time consolidation of the old per-tab maps into the creator model.

        Groups links by their (shared) destination folder. Idempotent: if a
        `creators` map already exists it does nothing. Backs up app_state.json
        before writing so the original flat state is always recoverable.
        """
        state = self.load_state()
        if state.get("creators"):
            return {"migrated": False, "creators": len(state["creators"])}

        try:
            if os.path.exists(STATE_FILE):
                shutil.copy2(STATE_FILE, STATE_FILE + ".pre-migrate.bak")
        except Exception:
            pass

        creators = {}
        self._merge_legacy_maps(creators, state.get("artist_map"), state.get("cf_artist_map"))

        # Unify settings (single archive dir + library root for both platforms).
        if not (state.get("archive_dir") or "").strip():
            state["archive_dir"] = state.get("cf_archive_dir", "") or ""
        if not (state.get("library_root") or "").strip():
            state["library_root"] = state.get("cf_library_root", "") or ""
        if not state.get("cf_concurrency"):
            state["cf_concurrency"] = 5

        state["creators"] = creators
        self.save_state(state)
        return {"migrated": True, "creators": len(creators)}

    def _merge_legacy_maps(self, creators, artist_map, cf_artist_map,
                           pw_artist_map=None):
        """Fold legacy artist_map (twitter) + cf_artist_map (coomerfans) +
        pw_artist_map (pawchive) into a `creators` dict, grouping links by
        destination folder. Additive and deduped by URL, so it's safe to call
        across multiple legacy snapshots. Returns the number of links added."""
        added = 0

        def ensure(dest):
            key = self._norm_dest(dest)
            if key not in creators:
                creators[key] = {
                    "name": self._basename(dest),
                    "destination": self._fwd(dest),
                    "has_videos": False,
                    "links": [],
                    "last_used": "",
                }
            return creators[key]

        def add_link(c, link, last_used):
            nonlocal added
            url = (link.get("url") or "").lower()
            if not url or any((l.get("url") or "").lower() == url for l in c["links"]):
                return
            c["links"].append(link)
            added += 1
            if (last_used or "") > (c["last_used"] or ""):
                c["last_used"] = last_used

        for info in (cf_artist_map or {}).values():
            dest = info.get("destination")
            if not dest:
                continue
            add_link(ensure(dest), {
                "platform": "coomerfans",
                "service": info.get("service"),
                "user_id": info.get("user_id"),
                "name": info.get("name"),
                "url": info.get("url"),
            }, info.get("last_used", ""))

        # pawchive writes into the creator folder itself (same target_path as
        # coomerfans), so it groups at the same root — no subfolder adjustment.
        for info in (pw_artist_map or {}).values():
            dest = info.get("destination")
            if not dest:
                continue
            add_link(ensure(dest), {
                "platform": "pawchive",
                "service": info.get("service"),
                "user_id": info.get("user_id"),
                "name": info.get("name"),
                "url": info.get("url"),
            }, info.get("last_used", ""))

        for username, info in (artist_map or {}).items():
            dest = info.get("destination")
            if not dest:
                continue
            d = self._fwd(dest)
            # Twitter content nests under <creator>/twitter — group at the root.
            root = d[: -len("/twitter")] if d.lower().endswith("/twitter") else d
            add_link(ensure(root), {
                "platform": "twitter",
                "username": username,
                "url": info.get("url") or f"https://x.com/{username}",
            }, info.get("last_used", ""))

        return added

    def _backup_sources(self):
        """Every place a prior state could hide, newest first: rolling snapshots,
        quarantined corrupt copies, then the legacy pre-migrate backup."""
        paths = []
        try:
            for name in sorted(os.listdir(STATE_BACKUP_DIR), reverse=True):
                if name.startswith("app_state-") and name.endswith(".json"):
                    paths.append(os.path.join(STATE_BACKUP_DIR, name))
        except OSError:
            pass
        d, base = os.path.dirname(STATE_FILE), os.path.basename(STATE_FILE)
        try:
            for name in sorted(os.listdir(d), reverse=True):
                if name.startswith(base + ".corrupt"):
                    paths.append(os.path.join(d, name))
        except OSError:
            pass
        # Off-machine copies last: they are the fallback when this machine's
        # own backups are gone (a fresh install, or a dead drive).
        nas = self._nas_backup_dir(self.load_state())
        if nas:
            try:
                for name in sorted(os.listdir(nas), reverse=True):
                    if name.startswith("app_state-") and name.endswith(".json"):
                        paths.append(os.path.join(nas, name))
            except OSError:
                pass
        paths.append(STATE_FILE + ".pre-migrate.bak")
        return paths

    def recover_from_backup(self):
        """Restore creators lost from the live state, pulling from every backup:
        rolling snapshots (app_state.backups/), quarantined corrupt copies, and
        legacy pre-migrate maps. Restores whole modern creator records as well as
        folding old flat artist maps. Additive and non-destructive — a creator
        already present in the live state is never overwritten."""
        state = self.load_state()
        creators = state.get("creators", {})
        pmv = state.get("pmv_creators") or {}
        before = len(creators)
        pmv_before = len(pmv)
        added_links, used = 0, []

        for path in self._backup_sources():
            if not os.path.isfile(path):
                continue
            data = self._parse_state_file(path)
            if not isinstance(data, dict):
                continue
            touched = 0
            # Modern: restore whole creator records missing from the live index.
            for cid, rec in (data.get("creators") or {}).items():
                if cid not in creators and isinstance(rec, dict) and rec.get("links"):
                    creators[cid] = rec
                    touched += 1
            # PMV tracker creators travel in the same snapshots.
            for cid, rec in (data.get("pmv_creators") or {}).items():
                if cid not in pmv and isinstance(rec, dict) and rec.get("links"):
                    pmv[cid] = rec
                    touched += 1
            # Legacy: fold old flat artist maps for anything still missing.
            links = self._merge_legacy_maps(
                creators, data.get("artist_map"), data.get("cf_artist_map"))
            added_links += links
            if touched or links:
                used.append(os.path.basename(path))

        # API keys from the NAS copy — only into blanks, so a key entered on
        # this install is never replaced by an older one.
        keys_restored = []
        nas = self._nas_backup_dir(state)
        keys = self._parse_state_file(os.path.join(nas, NAS_KEYS_FILENAME)) if nas else None
        for k in NAS_KEY_FIELDS:
            v = (keys or {}).get(k)
            if v and isinstance(v, str) and not (state.get(k) or ""):
                state[k] = v
                keys_restored.append(k)
        if keys_restored:
            used.append(NAS_KEYS_FILENAME)

        state["creators"] = creators
        state["pmv_creators"] = pmv
        self.save_state(state)
        return {
            "links_added": added_links,
            "creators_added": len(creators) - before,
            "creators_total": len(creators),
            "pmv_added": len(pmv) - pmv_before,
            "keys_restored": len(keys_restored),
            "sources": used,
        }

    # ── Import from disk (rebuild index from NAS) ───────────────────

    def _creator_folder(self, destination):
        """A 'destination-ish' path → the creator root folder (strips /twitter)."""
        d = self._fwd(destination)
        return d[: -len("/twitter")] if d.lower().endswith("/twitter") else d

    def _derive_roots(self, state):
        """Library roots = parent folders of every destination we know about
        (current creators + the legacy/backup maps). Deduped case-insensitively
        so a root recorded with different casing isn't scanned twice."""
        roots = {}   # normalized(lower) -> original casing

        def add_from(dest):
            folder = self._creator_folder(dest)
            if folder and "/" in folder:
                root = folder.rsplit("/", 1)[0]
                roots.setdefault(root.lower(), root)

        for c in (state.get("creators") or {}).values():
            add_from(c.get("destination", ""))

        for path in (STATE_FILE + ".corrupt", STATE_FILE + ".pre-migrate.bak"):
            if not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            for info in (data.get("cf_artist_map") or {}).values():
                add_from(info.get("destination", ""))
            for info in (data.get("artist_map") or {}).values():
                add_from(info.get("destination", ""))

        return [r for r in roots.values() if os.path.isdir(r)]

    def _known_cf_index(self, state):
        """{(service, user_id): {name, url}} from creators we already have, so
        the importer skips the online name lookup where it can."""
        idx = {}
        for c in (state.get("creators") or {}).values():
            for l in c.get("links", []):
                if l.get("platform") == "coomerfans":
                    idx[(l.get("service"), l.get("user_id"))] = {
                        "name": l.get("name"), "url": l.get("url")}
        return idx

    def list_library_roots(self):
        """Roots the importer would scan by default (for display in the UI)."""
        return self._derive_roots(self.load_state())

    def import_from_disk(self, roots=None):
        """Scan library roots + archive DBs and rebuild creators from disk."""
        if self._aux_busy():
            return {"error": "An operation is already in progress"}
        state = self.load_state()
        archive_dir = (state.get("archive_dir") or "").strip()
        if not archive_dir or not os.path.isdir(archive_dir):
            return {"error": "Set a valid Archive Dir in Settings first."}
        roots = [r for r in (roots or []) if r] or self._derive_roots(state)
        if not roots:
            return {"error": "No library roots to scan — add a creator first, or browse to a folder."}

        self._aux_cancel.clear()
        self._creator_aux_thread = threading.Thread(
            target=self._run_import, args=(roots, archive_dir), daemon=True)
        self._creator_aux_thread.start()
        return {"status": "started", "roots": roots}

    def _run_import(self, roots, archive_dir):
        try:
            session = make_session()
            state = self.load_state()
            creators = state.get("creators", {})
            known = self._known_cf_index(state)
            log = lambda m: self._push_js("onImportProgress", {"type": "info", "message": m})
            cf_map, tw_map, pw_map, report = scan_library(
                roots, archive_dir, session, known_cf=known,
                log=log, should_cancel=self._aux_cancel.is_set,
            )
            added = self._merge_legacy_maps(creators, tw_map, cf_map, pw_map)
            state["creators"] = creators
            self.save_state(state)
            report.update({
                "links_added": added,
                "creators_total": len(creators),
                "cancelled": self._aux_cancel.is_set(),
            })
            self._push_js("onImportComplete", report)
        except Exception as e:
            self._push_js("onImportComplete", {"error": str(e)})

    # ── File/folder dialogs ────────────────────────────────────────

    def select_folder(self):
        result = self._window.create_file_dialog(webview.FileDialog.FOLDER)
        if result and len(result) > 0:
            return result[0]
        return None

    def select_cookies_file(self):
        file_types = ("Cookie Files (*.txt)",)
        result = self._window.create_file_dialog(
            webview.FileDialog.OPEN, file_types=file_types
        )
        if result and len(result) > 0:
            return result[0]
        return None

    def open_folder(self, path):
        """Open a folder in the system file explorer."""
        path = (path or "").strip()
        if not path or not os.path.isdir(path):
            return {"error": "Folder does not exist yet"}
        try:
            os.startfile(path)  # noqa: S606 - Windows only, intentional
            return {"ok": True}
        except Exception as e:
            return {"error": str(e)}

    def show_in_explorer(self, path):
        """Open the file's folder and select the file (Windows Explorer)."""
        path = (path or "").strip().replace("/", "\\")
        if not path or not os.path.exists(path):
            return {"error": "File not found (already moved?)"}
        try:
            if os.path.isdir(path):
                os.startfile(path)  # noqa: S606
            else:
                # /select, highlights the file inside its folder.
                subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
            return {"ok": True}
        except Exception as e:
            return {"error": str(e)}

    def open_url(self, url):
        """Open an external URL in the system default browser."""
        url = (url or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            return {"error": "Invalid URL"}
        try:
            import webbrowser
            webbrowser.open(url)
            return {"ok": True}
        except Exception as e:
            return {"error": str(e)}

    # ── Cookie management (Twitter auth) ────────────────────────────

    def validate_cookies(self, path):
        return validate_cookies_file(path)

    def get_browsers(self):
        return get_available_browsers()

    def extract_cookies(self, browser):
        return extract_from_browser(browser)

    # ── Pawchive Cloudflare access ──────────────────────────────────

    def pawchive_cf_status(self):
        """Current state of the captured Cloudflare clearance, for the settings
        badge. {connected: bool, message, captured_at}."""
        state = self.load_state()
        path = state.get("pawchive_cookies_path") or ""
        res = pawchive_cf.validate_cookies_file(path)
        return {
            "connected": bool(res.get("valid")),
            "message": res.get("message"),
            "captured_at": state.get("pawchive_cf_captured_at") or "",
        }

    def connect_pawchive(self):
        """Open pawchive in a short-lived embedded browser window, let Cloudflare's
        JS challenge pass, then capture the cf_clearance cookie + the browser's UA and
        persist them for the downloader. Runs on a js_api worker thread (safe to
        block); the webview window is created at runtime and closed when done."""
        if self._window is None:
            return {"ok": False, "message": "App window not ready"}

        def _status(msg):
            self._push_js("onPawchiveConnectStatus", {"message": msg})

        try:
            child = webview.create_window(
                "Connecting to pawchive…",
                url=pawchive_cf.CONNECT_URL,
                width=480,
                height=620,
            )
        except Exception as e:
            return {"ok": False, "message": f"Couldn't open browser window: {e}"}

        try:
            res = pawchive_cf.capture_via_window(child, timeout=60, on_status=_status)
        except Exception as e:
            res = {"ok": False, "message": f"Capture failed: {e}"}
        finally:
            try:
                child.destroy()
            except Exception:
                pass

        if res.get("ok"):
            self.save_state({
                "pawchive_cookies_path": res.get("cookies_path") or "",
                "pawchive_user_agent": res.get("user_agent") or "",
                "pawchive_cf_captured_at": datetime.now(timezone.utc)
                                            .isoformat(timespec="seconds"),
            })
        return res

    # ── PMV feed accounts (site_login) ──────────────────────────────

    def pmv_accounts_status(self):
        """Saved sign-in per feed site, for the Settings ▸ PMV accounts rows.
        Cheap (no network) — `pmv_account_test` does the live check."""
        state = self.load_state()
        r34_path = state.get("r34video_cookies_path") or ""
        paw_path = state.get("pawchive_cookies_path") or ""
        iw_status = self.iwara_login_status()
        return {
            "rule34video": {"signed_in": bool(r34_path and os.path.isfile(r34_path)
                                              and state.get("r34video_signed_in_at")),
                            "at": state.get("r34video_signed_in_at") or ""},
            "pawchive": {"signed_in": bool(paw_path and os.path.isfile(paw_path)
                                           and state.get("pawchive_signed_in_at")),
                         "at": state.get("pawchive_signed_in_at") or ""},
            "pmvhaven": {"signed_in": bool((state.get("pmvhaven_api_key") or "").strip()), "at": ""},
            "twitter": {"signed_in": not twp.auth_options(state)[2], "at": "",
                        "message": twp.auth_options(state)[2]},
            "simpcity": {"signed_in": bool(state.get("simpcity_cookies_path")
                                           and os.path.isfile(state.get("simpcity_cookies_path"))
                                           and state.get("simpcity_signed_in_at")),
                         "at": state.get("simpcity_signed_in_at") or ""},
            "iwara": {"signed_in": bool(iw_status.get("configured")), "at": ""},
        }

    def pmv_account_test(self, platform):
        """Live check of one site's saved sign-in. {ok: True|False|None, message}."""
        state = self.load_state()
        if platform == "pmvhaven":
            key = (state.get("pmvhaven_api_key") or "").strip()
            if not key:
                return {"ok": False, "message": "No API key saved"}
            try:
                r = pmvh.make_session(api_key=key).get(
                    pmvh.API + "/notifications", params={"page": 1, "limit": 1}, timeout=(15, 30))
            except Exception as e:
                return {"ok": None, "message": f"{e.__class__.__name__}: {e}"}
            if r.status_code == 200:
                return {"ok": True, "message": "API key works"}
            if r.status_code in (401, 403):
                return {"ok": False, "message": "API key rejected"}
            return {"ok": None, "message": f"HTTP {r.status_code}"}
        if platform == "iwara":
            return self.iwara_test_login()
        if platform not in site_login.SITES:
            return {"ok": False, "message": f"unknown site {platform!r}"}
        path = state.get(site_login.SITES[platform]["state_key"]) or ""
        if not (path and os.path.isfile(path)):
            return {"ok": False, "message": "Not signed in"}
        ua_key = site_login.SITES[platform].get("ua_key")
        ok, msg = site_login.verify(platform, path, (state.get(ua_key) or None) if ua_key else None)
        return {"ok": ok, "message": msg}

    def pmv_account_login(self, platform):
        """Open the site's login page in an embedded window; once the user is
        signed in (verified by a members-only request) keep the cookies. Runs on
        a js_api worker thread, like connect_pawchive."""
        if platform not in site_login.SITES:
            return {"ok": False, "message": f"unknown site {platform!r}"}
        if self._window is None:
            return {"ok": False, "message": "App window not ready"}
        cfg = site_login.SITES[platform]

        def _status(msg):
            self._push_js("onPmvAccountStatus", {"platform": platform, "message": msg})

        closed = threading.Event()
        try:
            child = webview.create_window(f"Sign in to {cfg['label']}", url=cfg["login_url"],
                                          width=520, height=720)
            try:
                child.events.closed += lambda *a: closed.set()
            except Exception:
                pass
        except Exception as e:
            return {"ok": False, "message": f"Couldn't open browser window: {e}"}
        try:
            res = site_login.capture_login(child, platform, on_status=_status,
                                           is_closed=closed.is_set)
        except Exception as e:
            res = {"ok": False, "message": f"Sign-in failed: {e}"}
        finally:
            if not closed.is_set():
                try:
                    child.destroy()
                except Exception:
                    pass
        if res.get("ok"):
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            upd = {cfg["state_key"]: res.get("cookies_path") or "", cfg["signed_in_key"]: now}
            # The login window also cleared the site's bot check (Cloudflare on
            # pawchive, DDoS-Guard on SimpCity), whose cookies are bound to the
            # browser UA — keep it so every later request replays it.
            if cfg.get("ua_key") and res.get("user_agent"):
                upd[cfg["ua_key"]] = res["user_agent"]
            if platform == "pawchive":
                upd["pawchive_cf_captured_at"] = now
            self.save_state(upd)
        return res

    def _on_ext_session(self, platform, payload):
        """The Chrome extension handed over the browser's own session for a site
        (rule34video: one session per account, so the app must share the
        browser's rather than log in itself). Kept only if a members-only request
        made with it is let in. Runs on the bridge's handler thread.

        discord: the payload is {"token"} — the Authorization header Chrome's
        Discord tab sends, so nobody has to dig it out of DevTools. Kept (as a
        user token) only if /users/@me accepts it."""
        if platform == "discord":
            return self._on_ext_discord_token(payload)
        if platform == "twitter":
            return self._on_ext_twitter_cookies(payload)
        if platform == "bluesky":
            return self._on_ext_bluesky_session(payload)
        if platform not in site_login.SITES:
            return {"ok": False, "message": f"unsupported site {platform!r}"}
        rows = site_login.site_cookies(payload.get("cookies") or [], platform)
        if not rows:
            return {"ok": False, "message": "No cookies for that site — are you signed in there?"}
        fd, tmp = tempfile.mkstemp(suffix=".txt")
        os.close(fd)
        try:
            site_login.write_cookies(rows, tmp)
            ok, msg = site_login.verify(platform, tmp)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        if not ok:
            return {"ok": False, "message": "The app couldn't use that session" + (f" ({msg})" if msg else "")}
        cfg = site_login.SITES[platform]
        path = site_login.write_cookies(rows, site_login.default_cookies_path(platform),
                                        f"— {platform} session from Chrome")
        self.save_state({cfg["state_key"]: path,
                         cfg["signed_in_key"]: datetime.now(timezone.utc).isoformat(timespec="seconds")})
        self._push_js("onPmvAccountStatus", {"platform": platform, "message": "Signed in (from Chrome)",
                                             "ok": True})
        return {"ok": True, "message": "Downloader now shares this sign-in"}

    def _on_ext_discord_token(self, payload):
        token = payload.get("token")
        token = token.strip() if isinstance(token, str) else ""
        if not token or token.lower().startswith("bot ") or len(token) > 512:
            return {"ok": False, "message": "No Discord token — open discord.com in Chrome first."}
        ok, who = dc_whoami(dc_make_session(token=token, token_type="user"))
        if not ok:
            return {"ok": False, "message": f"The app couldn't use that token ({who})"}
        self.save_state({"discord_token": token, "discord_token_type": "user"})
        self._push_js("onDiscordTokenFromExt", {"token": token, "token_type": "user", "account": who})
        return {"ok": True, "message": f"Downloader now uses Discord account {who}"}

    TWITTER_COOKIES_FILE = ".twitter_cookies.txt"

    def _on_ext_twitter_cookies(self, payload):
        """X/Twitter cookies from Chrome, written as the Settings ▸ Twitter cookie
        file, so there's no cookies.txt to export and browse to. Same check as
        a browsed file (`validate_cookies_file`: an auth_token must be there),
        plus ct0, which gallery-dl sends as the CSRF token on every API call."""
        rows = [c for c in site_login._normalize(payload.get("cookies") or [])
                if site_login._domain_ok(c["domain"], ("x.com", "twitter.com")) and c["value"]]
        names = {c["name"] for c in rows}
        if "auth_token" not in names or "ct0" not in names:
            return {"ok": False, "message": "Not signed in to x.com in Chrome (no auth_token/ct0 cookie)."}
        path = site_login.write_cookies(rows, os.path.join(site_login.APP_DIR, self.TWITTER_COOKIES_FILE),
                                        "— X/Twitter session from Chrome")
        check = validate_cookies_file(path)
        if not check.get("valid"):
            return {"ok": False, "message": check.get("message") or "Cookie file check failed"}
        self.save_state({"cookies_path": path, "auth_method": "file"})
        self._push_js("onTwitterCookiesFromExt", {"path": path, "message": check.get("message")})
        return {"ok": True, "message": "Downloader now uses Chrome's X sign-in"}

    def _on_ext_bluesky_session(self, payload):
        """bsky.app's session from Chrome ({did, handle, accessJwt, service}).

        Bluesky has no auth cookies, and gallery-dl signs in with a handle + app
        password, so the browser's short-lived access token is used once to mint
        the app's own app password (bluesky.APP_PASSWORD_NAME). If the saved one
        still logs in to the same account, it is kept, so a second click doesn't
        churn passwords. Chrome's refresh token is never sent or used."""
        state = self.load_state()
        did = (payload.get("did") or "").strip()
        user = (state.get("bluesky_username") or "").strip()
        pw = (state.get("bluesky_app_password") or "").strip()
        if user and pw and did:
            ok, _msg, who = bsky.verify_login(user, pw, state.get("bluesky_pds"))
            if ok and who and who.get("did") == did:
                return self._bluesky_signed_in(who.get("handle") or user, pw,
                                               state.get("bluesky_pds") or "",
                                               "Already signed in")
        try:
            res = bsky.app_password_from_session(payload.get("accessJwt"), payload.get("service"))
        except ValueError as e:
            return {"ok": False, "message": str(e)}
        except Exception as e:
            return {"ok": False, "message": f"{e.__class__.__name__}: {e}"}
        ok, msg, _who = bsky.verify_login(res["handle"], res["password"], res["pds"])
        if not ok:
            return {"ok": False, "message": f"The new app password didn't log in ({msg})"}
        return self._bluesky_signed_in(res["handle"], res["password"], res["pds"],
                                       f"Created app password '{bsky.APP_PASSWORD_NAME}'")

    def _bluesky_signed_in(self, handle, password, pds, note):
        self.save_state({"bluesky_username": handle, "bluesky_app_password": password,
                         "bluesky_pds": pds})
        self._push_js("onBlueskyFromExt", {"username": handle, "password": password,
                                           "pds": pds})
        return {"ok": True, "message": f"{note} — Downloader signs in to Bluesky as @{handle}"}

    def bluesky_test_login(self):
        """Settings ▸ Bluesky ▸ Test: log in with the saved handle + app password."""
        state = self.load_state()
        user = (state.get("bluesky_username") or "").strip()
        pw = (state.get("bluesky_app_password") or "").strip()
        if not (user and pw):
            return {"ok": None, "message": "Not signed in — public profiles still download"}
        ok, msg, _who = bsky.verify_login(user, pw, state.get("bluesky_pds"))
        return {"ok": ok, "message": msg}

    def pmv_account_logout(self, platform):
        """Forget a site's sign-in. pawchive keeps its Cloudflare clearance."""
        state = self.load_state()
        if platform == "pmvhaven":
            self.save_state({"pmvhaven_api_key": ""})
            return {"ok": True}
        if platform not in site_login.SITES:
            return {"ok": False, "message": f"unknown site {platform!r}"}
        path = state.get(site_login.SITES[platform]["state_key"]) or ""
        if platform == "pawchive":
            if path and os.path.isfile(path):
                from http.cookiejar import MozillaCookieJar
                jar = MozillaCookieJar()
                try:
                    jar.load(path, ignore_discard=True, ignore_expires=True)
                    keep = [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path,
                             "secure": c.secure, "expires": ""}
                            for c in jar if c.name.startswith(("cf_", "__cf", "__ddg"))]
                    site_login.write_cookies(keep, path, "— pawchive (signed out)")
                except Exception:
                    pass
            self.save_state({"pawchive_signed_in_at": ""})
            return {"ok": True}
        if path and os.path.isfile(path):
            try:
                os.remove(path)
            except OSError:
                pass
        cfg = site_login.SITES[platform]
        self.save_state({cfg["state_key"]: "", cfg["signed_in_key"]: ""})
        return {"ok": True}

    # ── Window geometry ─────────────────────────────────────────────

    def save_window_geometry(self, width, height, x=None, y=None):
        """Persist the window size/position so it can be restored next launch."""
        try:
            state = self.load_state()
            window = state.get("window", {}) or {}
            if width:
                window["width"] = int(width)
            if height:
                window["height"] = int(height)
            # When the window is minimized (or mid-close) Windows reports a
            # large-negative sentinel position (~-32000). Don't persist that,
            # or the window restores off-screen and looks like it never opened.
            if x is not None and y is not None and int(x) > -10000 and int(y) > -10000:
                window["x"] = int(x)
                window["y"] = int(y)
            state["window"] = window
            self.save_state(state)
        except Exception:
            pass
        return {"ok": True}

    # ── Link parsing ────────────────────────────────────────────────

    # SimpCity threads (and the albums found in them) are only tracked for
    # creators filed under P:\Real — the user's call; other libraries never
    # see these link types.
    REAL_ONLY_PLATFORMS = ("simpcity", "album")
    REAL_ONLY_MSG = ("SimpCity threads and tracked albums are only available for "
                     "creators under P:\\Real (Real\\Creators, Real\\Furry).")

    def _is_real_dest(self, destination):
        return bool(destination) and self._derive_category_pair(destination)[0] == "Real"

    def resolve_link(self, url, destination=None):
        """Validate/parse a pasted link for the Configure Links overlay.

        Returns {valid, platform, ...platform fields, url} or {valid: False[, reason]}.
        `destination` (the creator's folder, when known) enforces the Real-only
        rule for SimpCity/album links so the overlay can explain a refusal.
        """
        url = (url or "").strip()
        info = self._resolve_link(url)
        if (info.get("valid") and destination is not None
                and info["platform"] in self.REAL_ONLY_PLATFORMS
                and not self._is_real_dest(self._fwd(destination))):
            return {"valid": False, "reason": self.REAL_ONLY_MSG}
        return info

    def _resolve_link(self, url):
        cf = parse_creator_url(url)
        if cf:
            return {"valid": True, "platform": "coomerfans", "service": cf["service"],
                    "user_id": cf["user_id"], "name": cf["name"], "url": url}
        if "pawchive" in url.lower():
            pw = pw_parse_creator_url(url)
            if pw:
                # Best-effort name lookup — the URL doesn't carry the artist name.
                name = ""
                try:
                    name = pw_fetch_profile(
                        pw_make_session(), pw["service"], pw["user_id"]).get("name") or ""
                except Exception:
                    pass
                return {"valid": True, "platform": "pawchive", "service": pw["service"],
                        "user_id": pw["user_id"], "name": name, "url": url}
        if "derpibooru.org" in url.lower():
            db = db_parse_creator_url(url)
            if db:
                return {"valid": True, "platform": "derpibooru", "query": db["query"],
                        "name": db_query_label(db["query"]), "url": url}
        if "/channels/" in url.lower() and (
                "discord.com" in url.lower() or "discordapp.com" in url.lower()):
            dc = dc_parse_creator_url(url)
            if dc:
                # Best-effort channel-name lookup using the saved token (the URL
                # doesn't carry the name); falls back to the channel id in the UI.
                name = ""
                state = self.load_state()
                token = (state.get("discord_token") or "").strip()
                if token:
                    try:
                        name = dc_channel_name(
                            dc_make_session(token=token,
                                            token_type=state.get("discord_token_type") or "user"),
                            dc["channel_id"]) or ""
                    except Exception:
                        pass
                return {"valid": True, "platform": "discord", "guild_id": dc["guild_id"],
                        "channel_id": dc["channel_id"], "name": name, "url": url}
        album = album_track.parse_album_url(url)
        if album:
            if album["kind"] != "album":
                return {"valid": False,
                        "reason": "That's a single file, not an album — it can't be tracked. "
                                  "Download it from the thread's review list instead."}
            return {"valid": True, "platform": "album", "site": album["site"],
                    "album_id": album["ref"], "name": "", "url": album["url"]}
        thread = simpcity.parse_thread_url(url)
        if thread:
            name = (thread["slug"] or thread["thread_id"]).replace("-", " ").strip()
            return {"valid": True, "platform": "simpcity", "thread_id": thread["thread_id"],
                    "name": name, "url": thread["canonical"]}
        actor = bsky.parse_profile_url(url)
        if actor:
            # Looked up now so the link (and its archive DB) is keyed by the
            # account's DID, which survives a handle change.
            try:
                prof = bsky.get_profile(actor)
            except Exception as e:
                return {"valid": False, "reason": f"Couldn't look up that Bluesky account ({e})"}
            return {"valid": True, "platform": "bluesky", "did": prof["did"],
                    "handle": prof["handle"], "name": prof["display_name"],
                    "url": bsky.profile_url(prof["handle"])}
        username = self._extract_username(url)
        if username:
            return {"valid": True, "platform": "twitter", "username": username, "url": url}
        return {"valid": False}

    def _link_from_url(self, url):
        """Build a normalized link record from a URL, or None if unrecognized."""
        info = self._resolve_link((url or "").strip())
        if not info.get("valid"):
            return None
        if info["platform"] == "coomerfans":
            return {"platform": "coomerfans", "service": info["service"],
                    "user_id": info["user_id"], "name": info["name"], "url": info["url"]}
        if info["platform"] == "pawchive":
            # Canonicalize to the .st domain so a .pw and a .st link for the same
            # creator dedupe to one (save_creator dedupes by URL). .pw/.st are
            # identical mirrors, so the host carries no information.
            return {"platform": "pawchive", "service": info["service"],
                    "user_id": info["user_id"], "name": info["name"],
                    "url": pw_creator_url(info["service"], info["user_id"])}
        if info["platform"] == "derpibooru":
            # Canonicalize to a normalized search URL so two links for the same
            # query dedupe to one (save_creator dedupes by URL).
            return {"platform": "derpibooru", "query": info["query"],
                    "name": info["name"], "url": db_search_url(info["query"])}
        if info["platform"] == "discord":
            # Canonicalize to the bare channel URL so a jump link (…/channel/msg)
            # and a channel link dedupe to one (save_creator dedupes by URL).
            return {"platform": "discord", "guild_id": info["guild_id"],
                    "channel_id": info["channel_id"], "name": info.get("name") or "",
                    "url": dc_channel_url(info["guild_id"], info["channel_id"])}
        if info["platform"] == "album":
            return {"platform": "album", "site": info["site"], "album_id": info["album_id"],
                    "name": info.get("name") or "", "url": info["url"]}
        if info["platform"] == "simpcity":
            # Canonical first-page URL, so any page/post link of a thread dedupes.
            return {"platform": "simpcity", "thread_id": info["thread_id"],
                    "name": info["name"], "url": info["url"]}
        if info["platform"] == "bluesky":
            return {"platform": "bluesky", "did": info["did"], "handle": info["handle"],
                    "name": info.get("name") or "", "url": info["url"]}
        return {"platform": "twitter", "username": info["username"], "url": info["url"]}

    # ── Creator CRUD ────────────────────────────────────────────────

    @staticmethod
    def _summary(links):
        s = {"onlyfans": 0, "fansly": 0, "twitter": 0, "patreon": 0, "fanbox": 0,
             "derpibooru": 0, "discord": 0, "simpcity": 0, "album": 0, "bluesky": 0}
        for l in links or []:
            if l.get("platform") in ("simpcity", "album", "bluesky"):
                s[l["platform"]] += 1
            elif l.get("platform") == "twitter":
                s["twitter"] += 1
            elif l.get("platform") == "derpibooru":
                s["derpibooru"] += 1
            elif l.get("platform") == "discord":
                s["discord"] += 1
            elif l.get("platform") in ("coomerfans", "pawchive"):
                svc = l.get("service")
                s[svc] = s.get(svc, 0) + 1
        return s

    # The three major library categories, keyed by their P:\ top-level folder.
    _CATEGORY_MAJORS = {"furry", "hentai", "real"}
    # Legacy single-level fallback for non-standard roots (parent folder → label).
    _CATEGORY_MAP = {"creators": "Real", "furry": "Furry"}

    def _derive_category_pair(self, destination):
        """(major, subcategory) from the folder layout ``P:\\{Major}\\{Sub}\\{Creator}``.
        The folder literally named ``Creators`` displays as the ``Real`` subcategory;
        ``2D``/``3D``/``Furry`` keep their casing via ``.title()``. Falls back to the
        legacy single-level derivation (flat major, no sub) for shallow paths or roots
        outside the Furry/Hentai/Real hierarchy, so non-P:\\ creators still categorize."""
        d = self._fwd(destination)
        parts = [p for p in d.split("/") if p]
        # Diaper artists live outside the Major/Sub layout, at
        # ...\Goon\Diaper\Artists\{Furry|Hentai}\{Creator}; they file under
        # that major as its "Diaper" subcategory (user's call, 2026-11-12).
        if (len(parts) >= 5
                and [p.lower() for p in parts[-5:-2]] == ["goon", "diaper", "artists"]
                and parts[-2].lower() in ("furry", "hentai")):
            return parts[-2].title(), "Diaper"
        if len(parts) >= 3:
            major_folder, sub_folder = parts[-3], parts[-2]
            if major_folder.lower() in self._CATEGORY_MAJORS:
                sub = "Real" if sub_folder.lower() == "creators" else sub_folder.title()
                return major_folder.title(), sub
        if "/" in d:
            parent = d.rsplit("/", 1)[0].rsplit("/", 1)[-1]   # basename of dirname
            return self._CATEGORY_MAP.get(parent.lower(), parent.title()), ""
        return "", ""

    def _category_of(self, c):
        # Folders are the source of truth: derive the major from the destination
        # first, only falling back to any stored (possibly stale/flat) category.
        # A folder-less (track-only) creator has no folder to derive from — it
        # lives in the fixed "Tracked" bucket.
        if not c.get("destination"):
            return "Tracked"
        major, _ = self._derive_category_pair(c.get("destination", ""))
        return major or c.get("category") or ""

    def _subcategory_of(self, c):
        _, sub = self._derive_category_pair(c.get("destination", ""))
        return sub

    def list_creators(self):
        """Recently used creators, most-recent first, with a platform summary."""
        creators = self.load_state().get("creators", {})
        out = []
        for cid, c in creators.items():
            out.append({
                "id": cid,
                "name": c.get("name") or self._basename(c.get("destination", "")),
                "destination": c.get("destination", ""),
                "category": self._category_of(c),
                "subcategory": self._subcategory_of(c),
                "summary": self._summary(c.get("links", [])),
                "link_count": len(c.get("links", [])),
                "last_used": c.get("last_used", ""),
                "fetch": fetch_prefs(c),
            })
        out.sort(key=lambda a: a["last_used"], reverse=True)
        return out

    def get_creator(self, creator_id):
        c = self.load_state().get("creators", {}).get(creator_id)
        if not c:
            return None
        return {
            "id": creator_id,
            "name": c.get("name") or self._basename(c.get("destination", "")),
            "destination": c.get("destination", ""),
            "category": self._category_of(c),
            "subcategory": self._subcategory_of(c),
            "avatar": c.get("avatar", ""),
            "has_videos": bool(c.get("has_videos")),
            "fetch": fetch_prefs(c),
            "extract_into_folders": extract_into_folders(c),
            "links": c.get("links", []),
            # Saved 'Fetch Latest' year range (pawchive/coomerfans), or None = all years.
            "latest_range": c.get("latest_range") or None,
            # Ranked library sites [{key, label, folder}] — folder '' = the main
            # year folders, else its own subfolder (see backend.site_layout).
            "sites": site_layout.resolve(c),
        }

    @staticmethod
    def _avatar_account(creator):
        """The coomerfans account whose avatar represents the creator. Honors a
        per-creator `avatar` override ("<service>_<user_id>") if it still matches
        a link, else falls back to priority OnlyFans → Fansly → other. Returns
        (service, user_id) or None (e.g. a twitter-only creator)."""
        cf = [l for l in creator.get("links", []) if l.get("platform") == "coomerfans"]
        if not cf:
            return None
        override = creator.get("avatar")
        if override:
            for l in cf:
                if f"{l.get('service')}_{l.get('user_id')}" == override:
                    return (l.get("service"), l.get("user_id"))
        priority = {"onlyfans": 0, "fansly": 1}
        cf.sort(key=lambda l: priority.get(l.get("service"), 2))
        return (cf[0].get("service"), cf[0].get("user_id"))

    def set_creator_avatar(self, creator_id, key):
        """Pick which coomerfans account's icon represents the creator.
        key = "<service>_<user_id>" (or "" to revert to the default)."""
        state = self.load_state()
        creators = state.get("creators", {})
        c = creators.get(creator_id)
        if not c:
            return {"error": "Creator not found"}
        valid = {f"{l.get('service')}_{l.get('user_id')}"
                 for l in c.get("links", []) if l.get("platform") == "coomerfans"}
        if key and key not in valid:
            return {"error": "Unknown account"}
        c["avatar"] = key or ""
        creators[creator_id] = c
        state["creators"] = creators
        self.save_state(state)
        return {"ok": True, "avatar": c["avatar"]}

    def get_creator_avatar(self, creator_id):
        """Return the creator's coomerfans profile image as a base64 data URI,
        or {"none": True}. Cached under .avatars/ after the first fetch."""
        c = self.load_state().get("creators", {}).get(creator_id)
        if not c:
            return {"none": True}
        acct = self._avatar_account(c)
        # Fall back to a pawchive account, then a twitter handle, so creators
        # without a coomerfans link still get an avatar.
        if not acct:
            pw = next((l for l in c.get("links", []) if l.get("platform") == "pawchive"), None)
            if pw:
                return self._pawchive_avatar(pw.get("service"), pw.get("user_id"))
            tw = next((l for l in c.get("links", []) if l.get("platform") == "twitter"), None)
            if tw:
                return self._twitter_avatar(tw.get("username"))
            bs = next((l for l in c.get("links", []) if l.get("platform") == "bluesky"), None)
            if bs:
                return self._bluesky_avatar(bs.get("did"))
            return {"none": True}
        service, user_id = acct
        cache = os.path.join(AVATAR_DIR, f"coomerfans_{service}_{user_id}.jpg")

        data = None
        try:
            if os.path.isfile(cache) and os.path.getsize(cache) > 0:
                with open(cache, "rb") as f:
                    data = f.read()
            else:
                r = make_session().get(f"{BASE}/istorage/{user_id}.jpg", timeout=(15, 30))
                ctype = (r.headers.get("Content-Type") or "").lower()
                if r.status_code == 200 and r.content and "image" in ctype:
                    data = r.content
                    try:
                        os.makedirs(AVATAR_DIR, exist_ok=True)
                        with open(cache, "wb") as f:
                            f.write(data)
                    except OSError:
                        pass
        except Exception:
            data = None

        if not data:
            return {"none": True}
        return {"data": "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")}

    def _pawchive_avatar(self, service, user_id):
        """A pawchive creator's icon (gif/png/jpeg/webp) as a base64 data URI,
        cached, or {none}. The icon endpoint serves 'application/octet-stream',
        so the image type is sniffed from the bytes, not the Content-Type — and
        the data URI carries the real type so animated GIFs still animate."""
        if not service or not user_id:
            return {"none": True}
        cache = os.path.join(AVATAR_DIR, f"pawchive_{service}_{user_id}.img")
        data = None
        try:
            if os.path.isfile(cache) and os.path.getsize(cache) > 0:
                with open(cache, "rb") as f:
                    data = f.read()
            else:
                data = self._fetch_pawchive_icon(service, user_id)
                if data:
                    try:
                        os.makedirs(AVATAR_DIR, exist_ok=True)
                        with open(cache, "wb") as f:
                            f.write(data)
                    except OSError:
                        pass
        except Exception:
            data = None
        mime = _sniff_image_mime(data)
        if not data or not mime:
            return {"none": True}
        return {"data": f"data:{mime};base64," + base64.b64encode(data).decode("ascii")}

    # MD5s of images that are NOT an avatar: X's generic "See what's happening"
    # share card, which unavatar.io began returning for every handle (2026-11).
    # A cached copy of one is treated as a miss so it gets replaced.
    _TWITTER_PLACEHOLDER_MD5 = {"66ec2f46e8396d328f1bd39a8b73afa9"}

    def _twitter_avatar(self, username):
        """A twitter/X creator's profile image, base64 data URI (cached), or {none}.

        X blocks direct avatar fetches without a session, so the image URL comes
        from gallery-dl's /info lookup with the Settings ▸ Twitter session
        (reliable), else the public api.fxtwitter.com profile (anonymous, but 404s
        some accounts). The image itself is a plain pbs.twimg.com fetch.
        Best-effort: the UI falls back to initials when nothing resolves."""
        if not username:
            return {"none": True}
        safe = re.sub(r"[^A-Za-z0-9_]", "", username)
        cache = os.path.join(AVATAR_DIR, f"twitter_{safe}.img")

        def real(blob):
            return bool(blob) and hashlib.md5(blob).hexdigest() not in self._TWITTER_PLACEHOLDER_MD5

        data = None
        try:
            if os.path.isfile(cache) and os.path.getsize(cache) > 0:
                with open(cache, "rb") as f:
                    data = f.read()
                if not real(data):
                    data = None
            if data is None:
                data = self._fetch_twitter_avatar(username)
                if data and real(data) and _sniff_image_mime(data):
                    try:
                        os.makedirs(AVATAR_DIR, exist_ok=True)
                        with open(cache, "wb") as f:
                            f.write(data)
                    except OSError:
                        pass
        except Exception:
            data = None
        mime = _sniff_image_mime(data)
        if not real(data) or not mime:
            return {"none": True}
        return {"data": f"data:{mime};base64," + base64.b64encode(data).decode("ascii")}

    def _fetch_twitter_avatar(self, username):
        """Raw avatar bytes for a handle, or None (see _twitter_avatar)."""
        url = ""
        cookies_path, cookies_browser, problem = twp.auth_options(self.load_state())
        if not problem:
            url = twp.profile_image(username, cookies_path=cookies_path,
                                    cookies_browser=cookies_browser)
        sess = pw_make_session()
        if not url:
            try:
                r = sess.get(f"https://api.fxtwitter.com/{username}", timeout=(15, 30))
                if r.status_code == 200:
                    url = ((r.json() or {}).get("user") or {}).get("avatar_url") or ""
                    # '_normal' is the 48 px thumbnail; without it pbs serves the original.
                    url = re.sub(r"_normal(\.\w+)$", r"\1", url)
            except Exception:
                url = ""
        if not url:
            return None
        r = sess.get(url, timeout=(15, 30))
        if r.status_code == 200 and r.content:
            return r.content
        return None

    def _bluesky_avatar(self, did):
        """A Bluesky creator's avatar (profile `avatar` CDN URL), cached, or {none}."""
        if not did:
            return {"none": True}
        cache = os.path.join(AVATAR_DIR, f"bluesky_{bsky.archive_slug(did)}.img")
        data = None
        try:
            if os.path.isfile(cache) and os.path.getsize(cache) > 0:
                with open(cache, "rb") as f:
                    data = f.read()
            else:
                url = bsky.get_profile(did).get("avatar")
                r = bsky.fetch(url) if url else None
                if r is not None and r.status_code == 200 and r.content:
                    data = r.content
                    try:
                        os.makedirs(AVATAR_DIR, exist_ok=True)
                        with open(cache, "wb") as f:
                            f.write(data)
                    except OSError:
                        pass
        except Exception:
            data = None
        mime = _sniff_image_mime(data)
        if not data or not mime:
            return {"none": True}
        return {"data": f"data:{mime};base64," + base64.b64encode(data).decode("ascii")}

    def _fetch_pawchive_icon(self, service, user_id):
        """Raw icon bytes from /icons/{service}/{user_id}. Uses .st, falling back
        to the .pw mirror only when the primary host can't be reached (a real HTTP
        answer like 404 means the icon is simply absent — the mirror won't differ)."""
        path = f"/icons/{service}/{user_id}"
        for base in (PW_BASE, PW_MIRROR_BASE):
            try:
                r = pw_make_session().get(base + path, timeout=(15, 30))
            except Exception:
                continue   # host unreachable — try the mirror
            return r.content if (r.status_code == 200 and r.content) else None
        return None

    # ── External-links manifest (pawchive + discord) ────────────────

    def _manifest_root(self, creator_id, creator, state=None):
        """Folder holding a creator's external-links manifests. The destination
        when it has one; a track-only (folder-less) creator keeps them under
        <archive_dir>/tracked/<creator_id> (app dir when archive_dir is unset)."""
        dest = (creator or {}).get("destination", "")
        if dest:
            return dest
        state = state or self.load_state()
        base = (state.get("archive_dir") or "").strip()
        if not (base and os.path.isdir(base)):
            base = APP_DIR
        return os.path.join(base, "tracked", creator_id or "unknown")

    def _link_manifest_paths(self, creator_id, creator, state=None):
        """Manifest JSON paths relevant to a creator: pawchive and/or discord,
        depending on which link platforms it has. Both stores share the same
        format (PawchiveLinks), so the panel aggregates across them."""
        root = self._manifest_root(creator_id, creator, state)
        platforms = {l.get("platform") for l in creator.get("links", [])}
        paths = []
        if "pawchive" in platforms:
            paths.append(os.path.join(root, "_pawchive_links.json"))
        if "discord" in platforms:
            paths.append(os.path.join(root, "_discord_links.json"))
        return paths

    def _pending_counts(self, creator_id, creator):
        """Filtered outstanding/failed counts aggregated across the creator's
        manifests (used for the button badge)."""
        filters = self._link_filters()
        items = []
        for p in self._link_manifest_paths(creator_id, creator):
            if not os.path.isfile(p):
                continue
            try:
                items.extend(i for i in PawchiveLinks(p).pending()
                             if not link_is_filtered(i.get("url", ""), filters))
            except Exception:
                pass
        return {"outstanding": len(items),
                "failed": sum(1 for i in items if i.get("status") == "failed")}

    _SOURCE_LABELS = {"twitter": "Twitter", "bluesky": "Bluesky", "simpcity": "SimpCity",
                      "album": "Albums"}

    @classmethod
    def _source(cls, platform, service=None):
        """(key, label) of the site an attention-panel item came from — the
        pawchive/coomerfans service (Fanbox, Subscribestar, OnlyFans…), else the
        platform — so the panels can show one site at a time."""
        key = ((service if platform in ("pawchive", "coomerfans") else platform)
               or platform or "").lower()
        return key, cls._SOURCE_LABELS.get(key) or site_layout.folder_name(key)

    @classmethod
    def _tag_source(cls, item, platform, service=None):
        item["site"], item["site_label"] = cls._source(platform, service)
        return item

    def list_pending_links(self, creator_id):
        """Outstanding external links (manual downloads + failed auto-grabs) for a
        creator's pawchive/discord posts. reachable:false when the destination
        folder can't be read (e.g. the NAS is offline)."""
        c = self.load_state().get("creators", {}).get(creator_id)
        if not c:
            return {"reachable": False, "items": [], "counts": {}, "error": "Creator not found"}
        paths = self._link_manifest_paths(creator_id, c)
        if not paths:
            return {"reachable": True, "items": [], "counts": {}, "pawchive": False}
        # Only a creator WITH a destination can have it offline (NAS down). A
        # track-only creator's manifests live under the archive dir; a missing
        # folder there just means nothing has been fetched yet.
        dest = c.get("destination", "")
        if dest and not os.path.isdir(dest):
            return {"reachable": False, "items": [], "counts": {}, "pawchive": True}
        try:
            filters = self._link_filters()
            # A post's video/archive is only worth flagging for a hand download
            # when this creator doesn't fetch them ('videos' covers archives too).
            # A creator that does downloads those files itself; flagging them
            # filled the panel with link-less posts that needed nothing.
            flag = not fetch_prefs(c)["videos"]
            items, flagged = [], []
            for p in paths:
                if not os.path.isfile(p):
                    continue
                links = PawchiveLinks(p)
                # Which site each post came from (pawchive's manifest holds every
                # pawchive service; discord's is its own), for the panel's site chips.
                plat = "discord" if os.path.basename(p) == "_discord_links.json" else "pawchive"
                items.extend(self._tag_source(i, plat, i.get("service"))
                             for i in links.pending()
                             if not link_is_filtered(i.get("url", ""), filters))
                if flag:
                    flagged.extend(self._tag_source(f, plat, f.get("service"))
                                   for f in links.flagged())
            # Posts holding a video/archive that have no outstanding links of
            # their own would never appear via pending() — the panel renders
            # these as their own group so the post page link is still reachable.
            linkless = [f for f in flagged if not f.get("outstanding")]
            counts = {"outstanding": len(items),
                      "failed": sum(1 for i in items if i.get("status") == "failed"),
                      "flagged": len(flagged)}
            return {"reachable": True, "pawchive": True,
                    "items": items, "flagged": flagged,
                    "linkless": linkless, "counts": counts}
        except Exception as e:
            return {"reachable": False, "items": [], "counts": {}, "error": str(e)}

    def list_creator_errors(self, creator_id, scope="everything"):
        """Persisted per-file download failures for a creator, across its links'
        failure stores. Drives the 'Redownload Errors' button + panel: `count` files
        that failed (retryable) and `gone` files confirmed missing upstream (manual
        grab only — the direct URL + post page are provided). `scope` narrows it to
        one platform/site/link (mirrors the fetch scope) so the panel shows only the
        errors for what's selected."""
        c = self.load_state().get("creators", {}).get(creator_id)
        if not c:
            return {"count": 0, "failed": 0, "gone": 0, "items": [],
                    "error": "Creator not found"}
        state = self.load_state()
        archive_dir = (state.get("archive_dir") or "").strip()
        # Archive-path fallback only; a folder-less creator's DBs live with its
        # manifests (mirrors the runner's links_root fallback).
        dest = c.get("destination", "") or self._manifest_root(creator_id, c, state)
        items, failed, gone = [], 0, 0
        for link in filter_links(c.get("links", []), scope):
            apath = self._archive_path_for_link(link, archive_dir, dest)
            if not apath:
                continue
            store = None
            try:
                store = open_errors_store(errors_db_path(apath))
                if store is None:
                    continue
                for f in store.list_failures():
                    st = f.get("state") or "failed"
                    if st == "dismissed":
                        continue                      # user checked it off — hidden
                    if st == "gone":
                        gone += 1
                    else:
                        failed += 1
                    items.append({
                        "entry": f.get("entry"),
                        "platform": f.get("platform"),
                        "post_id": f.get("post_id"),   # group a post's files together
                        "filename": f.get("filename"),
                        "prefix": self._name_prefix(f.get("filename")),
                        "url": f.get("url"),
                        "page_url": f.get("page_url"),
                        "media_kind": f.get("media_kind"),
                        "status": f.get("status"),
                        "reason": f.get("reason"),
                        "attempts": f.get("attempts"),
                        "state": st,
                        "link": link_label(link),
                    })
                    self._tag_source(items[-1], link.get("platform"), link.get("service"))
            except Exception:
                continue
            finally:
                if store is not None:
                    store.close()
        # failed first (actionable), then gone; each newest-looking last-attempt first
        items.sort(key=lambda i: (i["state"] == "gone", i.get("filename") or ""))
        return {"count": failed + gone, "failed": failed, "gone": gone, "items": items}

    _PREFIX_RE = re.compile(r"^(\d{4}\.\d{2}\.\d{2}(?: \d{2}\.\d{2})? - [^-]+ - )")

    @classmethod
    def _name_prefix(cls, filename):
        """The '<date> - SITE - ' prefix from a built filename, to copy in front of a
        manually-downloaded file's own name (mirrors the pending-links prefix)."""
        m = cls._PREFIX_RE.match(filename or "")
        return m.group(1) if m else ""

    def dismiss_creator_error(self, creator_id, entry):
        """Hide one error entry (the panel checkbox). Persisted so a later run that
        hits the same failure won't resurface it. Searches the creator's per-link
        stores for the entry and dismisses it wherever found."""
        c = self.load_state().get("creators", {}).get(creator_id)
        if not c:
            return {"error": "Creator not found"}
        archive_dir = (self.load_state().get("archive_dir") or "").strip()
        dest = c.get("destination", "") or self._manifest_root(creator_id, c)
        dismissed = False
        for link in c.get("links", []):
            apath = self._archive_path_for_link(link, archive_dir, dest)
            if not apath:
                continue
            store = open_errors_store(errors_db_path(apath))
            if store is None:
                continue
            try:
                if store.dismiss(entry):
                    dismissed = True
            except Exception:
                pass
            finally:
                store.close()
            if dismissed:
                break
        return {"ok": True, "dismissed": dismissed}

    def dismiss_creator_errors(self, creator_id, entries):
        """Dismiss a specific set of error entries at once — the post-level 'check
        all' checkbox in the errors panel (one post's files). Returns the entries
        actually dismissed so the UI can offer an undo via restore_creator_errors."""
        c = self.load_state().get("creators", {}).get(creator_id)
        if not c:
            return {"error": "Creator not found"}
        archive_dir = (self.load_state().get("archive_dir") or "").strip()
        dest = c.get("destination", "") or self._manifest_root(creator_id, c)
        wanted = set(entries or [])
        done = []
        for link in c.get("links", []):
            if not wanted:
                break
            apath = self._archive_path_for_link(link, archive_dir, dest)
            if not apath:
                continue
            store = open_errors_store(errors_db_path(apath))
            if store is None:
                continue
            try:
                for entry in list(wanted):
                    if store.dismiss(entry):
                        done.append(entry)
                        wanted.discard(entry)
            except Exception:
                pass
            finally:
                store.close()
        return {"ok": True, "dismissed": len(done), "entries": done}

    def dismiss_all_creator_errors(self, creator_id, scope="everything"):
        """Dismiss every visible (failed/gone) error in one go — the panel's 'Dismiss
        all'. Honors `scope` so it only clears what the panel is currently showing.
        Returns the dismissed entries so the UI can offer an undo."""
        c = self.load_state().get("creators", {}).get(creator_id)
        if not c:
            return {"error": "Creator not found"}
        archive_dir = (self.load_state().get("archive_dir") or "").strip()
        dest = c.get("destination", "") or self._manifest_root(creator_id, c)
        entries = []
        for link in filter_links(c.get("links", []), scope):
            apath = self._archive_path_for_link(link, archive_dir, dest)
            if not apath:
                continue
            store = open_errors_store(errors_db_path(apath))
            if store is None:
                continue
            try:
                for f in store.list_failures(state=("failed", "gone")):
                    entry = f.get("entry")
                    if entry and store.dismiss(entry):
                        entries.append(entry)
            except Exception:
                pass
            finally:
                store.close()
        return {"ok": True, "dismissed": len(entries), "entries": entries}

    def restore_creator_errors(self, creator_id, entries):
        """Un-dismiss entries back to 'failed' — the undo for Dismiss all. Searches
        the creator's per-link stores for each entry."""
        c = self.load_state().get("creators", {}).get(creator_id)
        if not c:
            return {"error": "Creator not found"}
        archive_dir = (self.load_state().get("archive_dir") or "").strip()
        dest = c.get("destination", "") or self._manifest_root(creator_id, c)
        wanted = set(entries or [])
        restored = 0
        for link in c.get("links", []):
            if not wanted:
                break
            apath = self._archive_path_for_link(link, archive_dir, dest)
            if not apath:
                continue
            store = open_errors_store(errors_db_path(apath))
            if store is None:
                continue
            try:
                for entry in list(wanted):
                    if store.restore(entry):
                        restored += 1
                        wanted.discard(entry)
            except Exception:
                pass
            finally:
                store.close()
        return {"ok": True, "restored": restored}

    def resolve_errors_from_disk(self, creator_id, entries=None):
        """Adopt files the user downloaded elsewhere and dropped into the year folder.

        For each recorded pawchive error (optionally restricted to `entries` — the
        panel's shown/filtered set), look in the media's year folder for a file named
        with the media's ORIGINAL name (the '?f=' name in the failure URL — i.e. what
        the off-site copy is named). If found, rename it to the archive name
        ('YYYY.MM.DD - SITE - …'), record it as downloaded, and clear the error. A file
        already correctly named is simply adopted (error cleared). Nothing is deleted,
        and a name collision (target already present under a different source) is left
        untouched. Returns {renamed, already_present, not_found}."""
        from urllib.parse import urlsplit, unquote
        c = self.load_state().get("creators", {}).get(creator_id)
        if not c:
            return {"error": "Creator not found"}
        if not c.get("destination"):
            # Track-only creator: no media folder to scan for stray files.
            return {"renamed": 0, "already_present": 0, "not_found": 0}
        archive_dir = (self.load_state().get("archive_dir") or "").strip()
        dest = c.get("destination", "")
        want = set(entries) if entries else None
        renamed = already = not_found = 0
        for link in c.get("links", []):
            if link.get("platform") != "pawchive":
                continue
            apath = self._archive_path_for_link(link, archive_dir, dest)
            if not apath:
                continue
            store = open_errors_store(errors_db_path(apath))
            if store is None:
                continue
            # The site's own folder first, then everywhere else its files may be
            # (main folders, the other site folder, _latest) — site_layout.roots.
            library, _latest, lookup = site_layout.roots(dest, c, link)
            site_roots = [library] + lookup
            archive = None
            try:
                archive = CfArchive(apath)
                for f in store.list_failures(state=("failed", "gone")):
                    entry = f.get("entry")
                    if want is not None and entry not in want:
                        continue
                    fn = f.get("filename")
                    if not fn:
                        continue
                    kind = f.get("media_kind") or "image"
                    year = fn[:4] if fn[:4].isdigit() else "unknown"
                    # Mirror target_path's layout: images → Images/<year>/, else <year>/.
                    def year_folder(root):
                        return (os.path.join(root, "Images", year) if kind == "image"
                                else os.path.join(root, year))
                    if any(os.path.isfile(os.path.join(year_folder(r), fn)) for r in site_roots):
                        self._adopt_error_file(archive, store, entry, f, fn, kind, year)
                        already += 1
                        continue
                    # Bare names the dropped file might carry: the original media name
                    # from the URL '?f=' first (what the off-site copy is named), then
                    # the archive name minus its 'date - SITE - ' prefix.
                    cands = []
                    if f.get("url"):
                        for part in urlsplit(f["url"]).query.split("&"):
                            if part.startswith("f="):
                                cands.append(unquote(part[2:]))
                    m = self._PREFIX_RE.match(fn)
                    if m:
                        cands.append(fn[len(m.group(1)):])
                    # Renamed in place, in whichever year folder it was dropped.
                    moved = False
                    for root in site_roots:
                        folder = year_folder(root)
                        target = os.path.join(folder, fn)
                        for name in cands:
                            if not name:
                                continue
                            src = os.path.join(folder, name)
                            if os.path.isfile(src) and os.path.abspath(src) != os.path.abspath(target):
                                try:
                                    os.rename(src, target)
                                    moved = True
                                    break
                                except OSError:
                                    pass
                        if moved:
                            break
                    if moved:
                        self._adopt_error_file(archive, store, entry, f, fn, kind, year)
                        renamed += 1
                    else:
                        not_found += 1
            except Exception:
                pass
            finally:
                if archive is not None:
                    archive.close()
                store.close()
        return {"ok": True, "renamed": renamed, "already_present": already,
                "not_found": not_found}

    @staticmethod
    def _adopt_error_file(archive, store, entry, f, filename, kind, year):
        """Record a now-present file in the archive (so future runs see it) and clear
        its error row."""
        try:
            archive.record(entry, f.get("post_id"), filename, kind, year, None, None)
        except Exception:
            pass
        try:
            store.clear_failure(entry)
        except Exception:
            pass

    # ── Link filters (user-editable "junk link" list) ───────────────
    def _link_filters(self, state=None):
        """The active filter patterns: the user's saved list, or the defaults when
        it has never been set."""
        state = state if state is not None else self.load_state()
        f = state.get("link_filters")
        return list(f) if isinstance(f, list) else list(DEFAULT_LINK_FILTERS)

    def get_link_filters(self):
        """Current filter patterns + the built-in defaults (so the UI can offer a
        'reset' / show which are standard)."""
        return {"filters": self._link_filters(),
                "defaults": list(DEFAULT_LINK_FILTERS)}

    def set_link_filters(self, patterns):
        """Replace the filter list (add/remove/edit from the Settings UI). Patterns
        are de-duplicated and trimmed; order is preserved."""
        seen, clean = set(), []
        for p in (patterns or []):
            p = (p or "").strip().lower()
            if p and p not in seen:
                seen.add(p)
                clean.append(p)
        state = self.load_state()
        state["link_filters"] = clean
        self.save_state(state)
        return {"ok": True, "filters": clean}

    # ── SimpCity review list + tracked albums (Real creators) ───────

    def _simpcity_ctx(self, creator_id):
        """(creator, archive_dir, dest) or (None, …) for a creator id."""
        state = self.load_state()
        c = state.get("creators", {}).get(creator_id)
        archive_dir = (state.get("archive_dir") or "").strip()
        dest = (c or {}).get("destination", "") or (
            self._manifest_root(creator_id, c, state) if c else "")
        return c, archive_dir, dest

    def _thread_db(self, creator, archive_dir, dest, thread_id, create=False):
        from backend.simpcity_archive import ThreadDB, open_readonly
        link = next((l for l in creator.get("links", [])
                     if l.get("platform") == "simpcity" and l.get("thread_id") == str(thread_id)),
                    {"platform": "simpcity", "thread_id": str(thread_id)})
        path = simpcity_archive_path(archive_dir, link, dest)
        return ThreadDB(path) if create else open_readonly(path)

    def list_simpcity(self, creator_id):
        """Everything the Creator view's SimpCity panel shows: each thread's walk
        summary, the review list (every link found in its posts, with the user's
        decision and liveness), and the creator's tracked albums."""
        c, archive_dir, dest = self._simpcity_ctx(creator_id)
        if not c:
            return {"threads": [], "review": [], "albums": []}
        links = c.get("links", [])
        tracked = {(l.get("site"), l.get("album_id")) for l in links if l.get("platform") == "album"}
        threads, review = [], []
        for l in links:
            if l.get("platform") != "simpcity":
                continue
            db = None
            try:
                db = self._thread_db(c, archive_dir, dest, l.get("thread_id"))
                if db is None:
                    threads.append({"url": l["url"], "thread_id": l.get("thread_id"),
                                    "name": l.get("name"), "walked": False})
                    continue
                st = db.state()
                threads.append({
                    "url": l["url"], "thread_id": l.get("thread_id"), "name": l.get("name"),
                    "walked": bool(st.get("last_walk")), "title": st.get("title") or l.get("name"),
                    "last_walk": st.get("last_walk"), "last_page": st.get("last_page"),
                    "pages_total": st.get("pages_total"), "posts": db.post_count(),
                    "media": db.media_counts(), "links": db.link_counts()})
                for r in db.links():
                    album = album_track.parse_album_url(r["url"])
                    is_tracked = bool(album) and (album["site"], album["ref"]) in tracked
                    review.append({
                        "thread_id": l.get("thread_id"), "url": r["url"], "host": r["host"],
                        "kind": r["kind"], "post_id": r["post_id"], "post_date": r["post_date"],
                        "post_url": r["post_url"],
                        "status": "tracked" if is_tracked else r["status"],
                        "alive": r["alive"], "last_checked": r["last_checked"],
                        "dead_since": r["dead_since"],
                        "can_download": bool(album),
                        "can_track": bool(album) and album["kind"] == "album"})
            except Exception:
                continue
            finally:
                if db is not None:
                    db.close()
        review.sort(key=lambda r: (r.get("post_date") or ""), reverse=True)
        albums = []
        for l in links:
            if l.get("platform") != "album":
                continue
            st = album_track.read_status(album_track.album_archive_path(
                archive_dir, l.get("site"), l.get("album_id"), dest)) or {}
            albums.append({"url": l["url"], "site": l.get("site"), "album_id": l.get("album_id"),
                           "label": album_track.site_label(l.get("site")),
                           "title": st.get("title") or l.get("name") or "",
                           "origin_date": l.get("origin_date"), **st})
        busy = bool(self._creator_runner and self._creator_runner.is_running)
        return {"threads": threads, "review": review, "albums": albums, "busy": busy}

    def set_simpcity_link_status(self, creator_id, thread_id, url, status):
        """Check off / restore one review-list link (sticky across re-walks)."""
        return self.set_simpcity_links_status(
            creator_id, [{"thread_id": thread_id, "url": url}], status)

    def set_simpcity_links_status(self, creator_id, items, status):
        """Check off ("dismissed") or restore ("pending") several review-list links
        at once — the post check-all, "Resolve all", and Ctrl+Z undo."""
        if status not in ("pending", "dismissed"):
            return {"error": "bad status"}
        c, archive_dir, dest = self._simpcity_ctx(creator_id)
        if not c:
            return {"error": "Creator not found"}
        by_thread = {}
        for it in items or []:
            by_thread.setdefault(str(it.get("thread_id")), []).append(it.get("url"))
        changed = 0
        for tid, urls in by_thread.items():
            db = self._thread_db(c, archive_dir, dest, tid)
            if db is None:
                continue
            try:
                for u in urls:
                    changed += bool(u) and db.set_link_status(u, status)
            finally:
                db.close()
        return {"ok": changed > 0, "changed": changed}

    def simpcity_download_links(self, creator_id, items):
        """Download several review-list links in ONE run ("Download all" / a post's
        "Download all"): each album/file is fetched once into
        <dest>/Unsorted/<year>/, one after another (bunkr only serves two
        downloads per node at once, so links never run in parallel with each other).
        Links the app can't download are skipped; each link is marked downloaded
        once the run actually reached it."""
        if self._creator_runner and self._creator_runner.is_running:
            return {"error": "A download is already in progress"}
        if self._creator_aux_thread and self._creator_aux_thread.is_alive():
            return {"error": "Another operation (verify/import/duplicates) is in progress"}
        state = self.load_state()
        c = state.get("creators", {}).get(creator_id)
        if not c:
            return {"error": "Creator not found"}
        if not self._is_real_dest(c.get("destination", "")):
            return {"error": self.REAL_ONLY_MSG}
        archive_dir = (state.get("archive_dir") or "").strip()
        dest = c.get("destination", "")
        links, origin = [], {}            # album url → (thread_id, review url)
        for it in items or []:
            url, tid = it.get("url"), str(it.get("thread_id"))
            album = album_track.parse_album_url(url or "")
            if not album or album["url"] in origin:
                continue
            post_date = None
            db = self._thread_db(c, archive_dir, dest, tid)
            if db is not None:
                post_date = (db.link(url) or {}).get("post_date")
                db.close()
            link = {"platform": "album", "site": album["site"], "album_id": album["ref"],
                    "kind": album["kind"], "name": "", "url": album["url"],
                    "origin_thread": tid}
            if post_date:
                link["origin_date"] = post_date
            links.append(link)
            origin[album["url"]] = (tid, url)
        if not links:
            return {"error": "None of those links can be downloaded by the app."}

        def after(runner, stats):
            for res in getattr(runner, "album_results", []):
                tid, review_url = origin.get(res.get("url"), (None, None))
                # Only a run that actually got the files counts: gone, failed,
                # or "reachable but nothing arrived" all stay on the list.
                if (not review_url or res.get("alive") is False or res.get("errors")
                        or not res.get("file_count")):
                    continue
                tdb = self._thread_db(c, archive_dir, dest, tid)
                if tdb is None:
                    continue
                try:
                    tdb.set_link_status(review_url, "downloaded")
                    tdb.set_link_alive(review_url, res.get("alive"), title=res.get("title"),
                                       file_count=res.get("file_count"))
                finally:
                    tdb.close()

        self._launch_creator_run(creator_id, dict(c, links=links), "everything", "full",
                                 after=after)
        return {"status": "started", "count": len(links)}

    def simpcity_link_action(self, creator_id, thread_id, url, action):
        """Review-list buttons. action "download": fetch the album/file once into
        <dest>/Unsorted/<year>/; "track": also add the album to the creator
        so every later run re-checks it for new files (and notices if it dies)."""
        if action not in ("download", "track"):
            return {"error": "bad action"}
        if action == "download":
            res = self.simpcity_download_links(creator_id, [{"thread_id": thread_id, "url": url}])
            if res.get("status") == "started":
                album = album_track.parse_album_url(url)
                res["url"] = album["url"] if album else url
            return res
        if self._creator_runner and self._creator_runner.is_running:
            return {"error": "A download is already in progress"}
        if self._creator_aux_thread and self._creator_aux_thread.is_alive():
            return {"error": "Another operation (verify/import/duplicates) is in progress"}
        state = self.load_state()
        creators = state.get("creators", {})
        c = creators.get(creator_id)
        if not c:
            return {"error": "Creator not found"}
        if not self._is_real_dest(c.get("destination", "")):
            return {"error": self.REAL_ONLY_MSG}
        album = album_track.parse_album_url(url)
        if not album:
            return {"error": "The app can't download from that site — open it in the browser."}
        if action == "track" and album["kind"] != "album":
            return {"error": "That's a single file — use Download."}
        archive_dir = (state.get("archive_dir") or "").strip()
        dest = c.get("destination", "")
        post_date = None
        db = self._thread_db(c, archive_dir, dest, thread_id)
        if db is not None:
            row = db.link(url) or {}
            post_date = row.get("post_date")
            db.close()
        link = {"platform": "album", "site": album["site"], "album_id": album["ref"],
                "kind": album["kind"], "name": "", "url": album["url"]}
        if post_date:
            link["origin_date"] = post_date
        link["origin_thread"] = str(thread_id)

        if action == "track":
            existing = next((l for l in c.get("links", []) if l.get("platform") == "album"
                             and l.get("site") == album["site"]
                             and l.get("album_id") == album["ref"]), None)
            if existing is None:
                stored = {k: v for k, v in link.items() if k != "kind"}
                c.setdefault("links", []).append(stored)
                self.save_state({"creators": creators})
            run_creator = dict(c)
            scope = "link:" + (existing or link)["url"]
        else:
            run_creator = dict(c, links=[link])
            scope = "everything"

        def after(runner, stats):
            # Record the decision on the thread's link once the run says the
            # album was actually reached (a dead album stays actionable).
            res = next((r for r in getattr(runner, "album_results", [])
                        if r.get("url") == album["url"]), None)
            if res is None or res.get("alive") is False:
                return
            tdb = self._thread_db(c, archive_dir, dest, thread_id)
            if tdb is None:
                return
            try:
                tdb.set_link_status(url, "tracked" if action == "track" else "downloaded")
                tdb.set_link_alive(url, res.get("alive"), title=res.get("title"),
                                   file_count=res.get("file_count"))
            finally:
                tdb.close()

        self._launch_creator_run(creator_id, run_creator, scope, "full", after=after)
        return {"status": "started", "url": album["url"]}

    def untrack_album(self, creator_id, url):
        """Stop tracking an album. Its files and record stay; re-adding resumes."""
        state = self.load_state()
        creators = state.get("creators", {})
        c = creators.get(creator_id)
        if not c:
            return {"error": "Creator not found"}
        before = len(c.get("links", []))
        c["links"] = [l for l in c.get("links", [])
                      if not (l.get("platform") == "album" and l.get("url") == url)]
        if len(c["links"]) == before:
            return {"ok": False}
        self.save_state({"creators": creators})
        return {"ok": True}

    def check_simpcity_links(self, creator_id, urls=None, limit=25):
        """Re-check whether review-list links still exist (one light request each,
        paced). Without `urls`: the never-checked links first, then the oldest
        checks. Blocks the calling js_api worker; returns {checked, dead}."""
        c, archive_dir, dest = self._simpcity_ctx(creator_id)
        if not c:
            return {"error": "Creator not found"}
        todo = []
        for l in c.get("links", []):
            if l.get("platform") != "simpcity":
                continue
            db = self._thread_db(c, archive_dir, dest, l.get("thread_id"))
            if db is None:
                continue
            try:
                for r in db.links(statuses=("pending", "downloaded", "tracked")):
                    if r["kind"] in ("album", "file", "other") and (not urls or r["url"] in urls):
                        todo.append((r.get("last_checked") or "", l.get("thread_id"), r["url"]))
            finally:
                db.close()
        todo.sort()
        todo = todo[:max(1, int(limit or 25))]
        checked = dead = 0
        for _, tid, u in todo:
            alive = album_track.probe_alive(u)
            db = self._thread_db(c, archive_dir, dest, tid)
            if db is None:
                continue
            try:
                db.set_link_alive(u, alive)
            finally:
                db.close()
            checked += 1
            dead += alive is False
            time.sleep(0.5)
        return {"checked": checked, "dead": dead}

    def _launch_creator_run(self, creator_id, creator, scope, mode, after=None):
        """Start a CreatorRunner for an ad-hoc creator view (review-list actions)."""
        state = self.load_state()
        try:
            workers = max(3, min(10, int(state.get("cf_concurrency") or 5)))
        except (TypeError, ValueError):
            workers = 5
        self._creator_runner = CreatorRunner(workers=workers)
        self._creator_thread = threading.Thread(
            target=self._run_creator_download,
            args=(creator_id, creator, scope, mode, None, True, None, None, after),
            daemon=True)
        self._creator_thread.start()

    def set_link_resolved(self, creator_id, key, resolved=True):
        """Mark a pending external link resolved (the UI checkbox) so it stops
        appearing; persisted so re-scans never resurrect it."""
        c = self.load_state().get("creators", {}).get(creator_id)
        if not c:
            return {"error": "Creator not found"}
        dest = c.get("destination", "")
        if dest and not os.path.isdir(dest):
            return {"error": "Destination folder is not reachable"}
        try:
            for p in self._link_manifest_paths(creator_id, c):
                if not os.path.isfile(p):
                    continue
                if PawchiveLinks(p).mark_resolved(key, bool(resolved)):
                    return {"ok": True, "resolved": bool(resolved),
                            "counts": self._pending_counts(creator_id, c)}
            return {"error": "Link not found"}
        except Exception as e:
            return {"error": str(e)}

    def set_links_resolved(self, creator_id, keys, resolved=True):
        """Resolve/unresolve several pending links at once (post-level checkbox
        and Ctrl-Z undo), with a single manifest write for the whole batch."""
        c = self.load_state().get("creators", {}).get(creator_id)
        if not c:
            return {"error": "Creator not found"}
        dest = c.get("destination", "")
        if dest and not os.path.isdir(dest):
            return {"error": "Destination folder is not reachable"}
        try:
            n = 0
            for p in self._link_manifest_paths(creator_id, c):
                if not os.path.isfile(p):
                    continue
                n += PawchiveLinks(p).mark_many_resolved(keys or [], bool(resolved))
            return {"ok": True, "updated": n, "resolved": bool(resolved),
                    "counts": self._pending_counts(creator_id, c)}
        except Exception as e:
            return {"error": str(e)}

    @staticmethod
    def _clean_year_range(v):
        """Normalise a saved 'Fetch Latest' range to {"start": int|None, "end": int|None},
        or None when empty. Bounds are ordered (start <= end). Non-dict / blank → None."""
        if not isinstance(v, dict):
            return None

        def _i(x):
            if x in (None, "", "null"):
                return None
            try:
                return int(x)
            except (TypeError, ValueError):
                return None

        s, e = _i(v.get("start")), _i(v.get("end"))
        if s is None and e is None:
            return None
        if s is not None and e is not None and s > e:
            s, e = e, s
        return {"start": s, "end": e}

    @staticmethod
    def _clean_fetch(v):
        """Normalise a what-to-fetch payload to the 3-bool dict (absent/malformed
        → all-true, matching fetch_prefs' reading of stored records)."""
        return fetch_prefs({"fetch": v})

    def _gen_tracked_id(self):
        """Stable random id for a creator without a destination folder (mirrors
        _gen_album_id; the 'tc_' prefix marks it as a tracked creator)."""
        return "tc_" + base64.urlsafe_b64encode(os.urandom(6)).decode("ascii").rstrip("=")

    @staticmethod
    def _migrate_manifests(old_root, new_root):
        """Best-effort move of the external-links manifests (+ .md rollups) when a
        creator's manifest home changes (folder added/removed/renamed), so resolved
        checkmarks survive the transition. Never overwrites an existing file."""
        if not old_root or not new_root:
            return
        if os.path.normpath(old_root) == os.path.normpath(new_root):
            return
        for base in ("_pawchive_links", "_discord_links"):
            for ext in (".json", ".md"):
                src = os.path.join(old_root, base + ext)
                dst = os.path.join(new_root, base + ext)
                try:
                    if os.path.isfile(src) and not os.path.exists(dst):
                        os.makedirs(new_root, exist_ok=True)
                        os.replace(src, dst)
                except OSError:
                    pass
        try:
            os.rmdir(old_root)   # only succeeds if we emptied it
        except OSError:
            pass

    def save_creator(self, creator):
        """Create or update a creator (from the Configure Links overlay).

        Re-parses each link's URL so platform/service/user_id/username are
        authoritative, dedupes, re-keys by normalized destination, and creates
        the folder. Does not touch downloaded files or archive DBs.

        A destination is optional when the creator downloads nothing (its
        `fetch` prefs have Images and Videos both off) — such a "track-only"
        creator is keyed by a generated 'tc_' id instead of its folder.
        """
        creator = creator or {}
        destination = self._fwd(creator.get("destination"))

        state = self.load_state()
        creators = state.get("creators", {})
        old_id = creator.get("id")
        prior = creators.get(old_id) if old_id else None
        # What-to-fetch checkboxes: take them from the payload when the overlay
        # sent them; otherwise carry the stored value forward (legacy callers).
        fetch = self._clean_fetch(
            creator["fetch"] if "fetch" in creator
            else (prior or {}).get("fetch"))
        track_only = not (fetch["images"] or fetch["videos"])

        if not destination and not track_only:
            return {"error": "Destination folder is required (uncheck Images and "
                             "Videos to track links without downloading)"}
        if not destination and not (creator.get("name") or "").strip():
            return {"error": "A name is required for a creator without a folder"}

        prior_links = {(pl.get("url") or "").lower(): pl for pl in (prior or {}).get("links", [])}
        links, seen = [], set()
        for l in creator.get("links", []):
            built = self._link_from_url((l or {}).get("url", ""))
            if not built:
                continue
            key = built["url"].lower()
            if key in seen:
                continue
            seen.add(key)
            if built["platform"] in self.REAL_ONLY_PLATFORMS and not self._is_real_dest(destination):
                return {"error": self.REAL_ONLY_MSG}
            # Fields only the app sets (an album tracked from a thread's review
            # list remembers the post it came from) survive a plain edit.
            for k in ("origin_date", "origin_thread"):
                v = (l or {}).get(k) or prior_links.get(key, {}).get(k)
                if v:
                    built[k] = v
            # A discord link can carry a filename tag ("patreon"/"fanbox"/…) so
            # its downloads blend with the creator's other-platform files. Only
            # persist a recognized value; anything else means the default (Discord).
            if built.get("platform") == "discord":
                tag = ((l or {}).get("tag") or "").lower()
                if tag in ("patreon", "fanbox", "onlyfans", "fansly"):
                    built["tag"] = tag
            links.append(built)

        name = (creator.get("name") or "").strip() or self._basename(destination)
        if destination:
            # Category follows the destination folder — derive both fields from it.
            major, subcategory = self._derive_category_pair(destination)
            category = major or (creator.get("category") or "").strip()
            new_id = self._norm_dest(destination)
            try:
                os.makedirs(destination, exist_ok=True)
            except OSError:
                pass
        else:
            # Track-only: no folder to key by — keep the record's generated id
            # across edits so archives/manifests stay attached.
            category, subcategory = "Tracked", ""
            new_id = (old_id if (old_id or "").startswith("tc_")
                      else self._gen_tracked_id())

        if old_id and old_id != new_id:
            creators.pop(old_id, None)
        existing = creators.get(new_id) or prior or {}
        # Preserve a chosen icon if that account still has a link.
        avatar = creator.get("avatar") or existing.get("avatar") or ""
        valid_accts = {f"{l['service']}_{l['user_id']}" for l in links if l["platform"] == "coomerfans"}
        if avatar not in valid_accts:
            avatar = ""
        creators[new_id] = {
            "name": name,
            "destination": destination,
            "category": category,
            "subcategory": subcategory,
            "avatar": avatar,
            "has_videos": bool(creator.get("has_videos")),
            "fetch": fetch,
            # "Put Extracted Files in Artist Folders" (pawchive archives). Carried
            # forward when the payload omits it, like latest_range below.
            "extract_into_folders": (bool(creator["extract_into_folders"])
                                     if "extract_into_folders" in creator
                                     else extract_into_folders(existing)),
            "links": links,
            "last_used": existing.get("last_used") or datetime.now(timezone.utc).isoformat(),
            # Saved 'Fetch Latest' year range. Take it from the incoming payload when the
            # Configure overlay sent one; otherwise carry the existing value forward so a
            # plain edit (links/name) never wipes it (the rebuild drops unlisted keys).
            "latest_range": self._clean_year_range(
                creator["latest_range"] if "latest_range" in creator
                else existing.get("latest_range")),
        }
        # Site ranking: which site owns the main year folders and which get a
        # subfolder of their own (backend.site_layout). The Configure overlay
        # always sends it; other callers carry the stored ranking forward. A
        # creator that never had one keeps none — all its sites share the main
        # folders, as they always did.
        if "site_order" in creator:
            ranking = site_layout.clean(creator.get("site_order"),
                                        creator.get("site_shared"), links)
        elif not site_layout.is_legacy(existing):
            ranking = site_layout.clean(existing.get("site_order"),
                                        existing.get("site_shared"), links)
        else:
            ranking = None
        if ranking is not None:
            creators[new_id]["site_order"], creators[new_id]["site_shared"] = ranking
        # A changed manifest home (folder added, removed, or renamed) moves the
        # links manifests along so resolved checkmarks survive.
        if prior is not None:
            old_root = self._manifest_root(old_id, prior, state)
            new_root = self._manifest_root(new_id, creators[new_id], state)
            self._migrate_manifests(old_root, new_root)
        state["creators"] = creators
        self.save_state(state)
        return {"id": new_id, "name": name}

    def delete_creator(self, creator_id, delete_archives=False):
        """Forget a creator's mapping. Optionally also delete its per-link archive
        DB(s) so a future re-download starts completely fresh (re-downloads
        everything under the current naming scheme). Downloaded media files are
        never touched."""
        state = self.load_state()
        creators = state.get("creators", {})
        c = creators.get(creator_id)
        if c is None:
            return {"ok": False}
        if delete_archives:
            deleted = self._delete_creator_archives(creator_id, c, state)   # archives + errors + manifest
        else:
            # Keep the archive (a re-add resumes), but still forget "errors needing
            # attention" — deleting a creator should reset its errors to none.
            self._delete_creator_error_dbs(creator_id, c, state)
            deleted = []
        creators.pop(creator_id, None)
        state["creators"] = creators
        self.save_state(state)
        return {"ok": True, "deleted_archives": deleted}

    # ── Move creators to another folder ─────────────────────────────

    def list_move_targets(self):
        """Folders creators live in (the parent of every destination), each with
        its category label and how many creators are there — the one-click
        targets of the Move dialog."""
        state = self.load_state()
        targets = {}
        for c in (state.get("creators") or {}).values():
            d = self._fwd(c.get("destination", ""))
            if "/" not in d:
                continue
            parent = d.rsplit("/", 1)[0]
            t = targets.setdefault(parent.lower(), {"path": parent, "count": 0})
            t["count"] += 1
        out = []
        for t in targets.values():
            major, sub = self._derive_category_pair(t["path"] + "/x")
            t["label"] = " · ".join(p for p in (major, sub) if p) or t["path"]
            t["exists"] = os.path.isdir(t["path"])
            out.append(t)
        out.sort(key=lambda t: t["path"].lower())
        return out

    def _plan_move(self, state, creator_id, target):
        """What moving one creator into `target` would do: {id, name, src, dst,
        new_id, status, note}. status ok/merge can go; anything else is skipped."""
        creators = state.get("creators") or {}
        c = creators.get(creator_id)
        plan = {"id": creator_id, "name": "", "src": "", "dst": "", "new_id": "",
                "status": "ok", "note": ""}
        if not c:
            plan.update(status="error", note="Creator not found.")
            return plan
        src = self._fwd(c.get("destination", ""))
        plan["name"] = c.get("name") or self._basename(src)
        if not src:
            plan.update(status="error", note="Track-only creator — it has no folder to move.")
            return plan
        dst = self._fwd(creator_move.target_for(src, target))
        new_id = self._norm_dest(dst)
        plan.update(src=src, dst=dst, new_id=new_id)
        if new_id == self._norm_dest(src):
            plan.update(status="same", note="Already in this folder.")
        elif creator_move.is_inside(dst, src):
            plan.update(status="error", note="Can't move a folder inside itself.")
        elif new_id in creators:
            other = creators[new_id]
            plan.update(status="error", note=(
                f"“{other.get('name') or self._basename(dst)}” already uses that folder."))
        elif (any(l.get("platform") in self.REAL_ONLY_PLATFORMS for l in c.get("links", []))
                and not self._is_real_dest(dst)):
            plan.update(status="error", note=(
                "Has SimpCity/album links, which only work under P:\\Real."))
        elif not os.path.isdir(src):
            plan.update(status="ok", note=(
                "Folder not found (NAS offline, or already moved by hand) — "
                "only the record will point at the new place."
                if os.path.isdir(dst) else
                "Folder not found — is the drive connected?"))
            if not os.path.isdir(dst):
                plan["status"] = "error"
        elif os.path.isdir(dst) and os.listdir(dst):
            plan.update(status="merge", note=(
                "A folder with this name is already there — contents will be merged "
                "(nothing is overwritten)."))
        return plan

    def preview_move(self, creator_ids, target):
        """Per-creator plan for the Move dialog (nothing is changed)."""
        target = (target or "").strip()
        if not target:
            return {"error": "Pick where to move to."}
        state = self.load_state()
        return {"target": self._fwd(target),
                "target_exists": os.path.isdir(target),
                "plans": [self._plan_move(state, cid, target)
                          for cid in (creator_ids or [])]}

    def start_move_creators(self, creator_ids, target):
        """Move creators' folders (with everything in them) into `target`, one at
        a time, on the aux thread (so no download can run meanwhile). Pushes
        onMoveProgress / onMoveComplete."""
        if self._aux_busy():
            return {"error": "Wait for the current download/operation to finish first."}
        target = (target or "").strip()
        ids = [i for i in (creator_ids or []) if i]
        if not target or not ids:
            return {"error": "Pick creators and where to move them."}
        self._aux_cancel.clear()
        self._creator_aux_thread = threading.Thread(
            target=self._run_move, args=(ids, target), daemon=True)
        self._creator_aux_thread.start()
        return {"status": "started"}

    def cancel_move(self):
        self._aux_cancel.set()
        return {"status": "cancelling"}

    def _run_move(self, ids, target):
        results = []
        try:
            for n, cid in enumerate(ids):
                state = self.load_state()
                plan = self._plan_move(state, cid, target)
                base = {"index": n, "total": len(ids), "id": cid, "name": plan["name"]}
                if self._aux_cancel.is_set():
                    results.append({**plan, "status": "cancelled", "note": "Not started."})
                    continue
                if plan["status"] not in ("ok", "merge"):
                    results.append({**plan, "status": "skipped" if plan["status"] == "same"
                                    else "failed"})
                    continue
                self._push_js("onMoveProgress", {**base, "phase": "start",
                                                 "src": plan["src"], "dst": plan["dst"]})
                try:
                    os.makedirs(os.path.dirname(plan["dst"]), exist_ok=True)
                    res = creator_move.move_folder(
                        plan["src"], plan["dst"],
                        progress=lambda d, b=base: self._push_js(
                            "onMoveProgress", {**b, **d}),
                        should_cancel=self._aux_cancel.is_set)
                except Exception as e:
                    res = {"status": "failed", "error": str(e), "leftover": [],
                           "conflicts": [], "files": 0, "bytes": 0}
                status = res.get("status")
                if status == "missing":
                    # Nothing at the old place but the folder is at the new one
                    # (moved by hand): just follow it.
                    status = "moved"
                if status in ("moved", "partial"):
                    try:
                        new_id = self._repoint_creator(cid, plan["dst"])
                    except Exception as e:
                        # Files moved but the record didn't: say exactly where
                        # they are so nothing is lost.
                        status, new_id = "failed", cid
                        res["error"] = (f"Files are now in {plan['dst']}, but the "
                                        f"creator couldn't be updated: {e}")
                else:
                    new_id = cid
                results.append({
                    **plan, "status": status, "new_id": new_id,
                    "note": res.get("error") or "",
                    "files": res.get("files", 0), "bytes": res.get("bytes", 0),
                    "method": res.get("method", ""),
                    "leftover": res.get("leftover", [])[:50],
                    "leftover_count": len(res.get("leftover", [])),
                    "conflicts": res.get("conflicts", [])[:50],
                    "conflict_count": len(res.get("conflicts", [])),
                })
            try:
                self._configure_media(self.load_state())
            except Exception:
                pass
            self._push_js("onMoveComplete", {"results": results,
                                             "cancelled": self._aux_cancel.is_set()})
        except Exception as e:
            self._push_js("onMoveComplete", {"results": results, "error": str(e)})

    def _repoint_creator(self, old_id, new_dest):
        """Point a creator record at its moved folder: re-keyed by the new path,
        category re-derived, every other field kept. Everything else a creator
        owns is keyed by its links (archive DBs, error stores, avatars) or lives
        inside the folder (link manifests, fallback archives), so it follows."""
        new_dest = self._fwd(new_dest)
        new_id = self._norm_dest(new_dest)
        with self._state_lock:
            state = self._read_state_unlocked()
        creators = state.get("creators") or {}
        c = creators.pop(old_id, None)
        if c is None:
            raise RuntimeError("the creator was removed meanwhile")
        major, sub = self._derive_category_pair(new_dest)
        c = {**c, "destination": new_dest, "subcategory": sub,
             "category": major or c.get("category", "")}
        creators[new_id] = c
        update = {"creators": creators}
        if state.get("last_creator") == old_id:
            update["last_creator"] = new_id
        self.save_state(update)
        return new_id

    def reset_link_archive(self, creator_id, link_url):
        """Clear one link's download history so its next download re-fetches
        everything for that site. Deletes only the per-link archive DB (+ sqlite
        side files); downloaded media files are never touched. Use this when files
        were removed on disk outside the app and the archive still thinks they're
        present."""
        if self._creator_runner and self._creator_runner.is_running:
            return {"error": "A download is in progress — wait for it to finish."}
        state = self.load_state()
        c = state.get("creators", {}).get(creator_id)
        if not c:
            return {"error": "Creator not found"}
        link = next((l for l in c.get("links", [])
                     if (l.get("url") or "") == link_url), None)
        if not link:
            return {"error": "Link not found"}
        path = self._archive_path_for_link(
            link, (state.get("archive_dir") or "").strip(),
            c.get("destination", "") or self._manifest_root(creator_id, c, state))
        if not path:
            return {"error": "This platform keeps no clearable history."}
        existed = os.path.isfile(path)
        try:
            self._delete_archive_db(path)
        except OSError as e:
            return {"error": f"Couldn't clear history: {e}"}
        return {"ok": True, "label": link_label(link), "existed": existed}

    @staticmethod
    def _archive_path_for_link(link, archive_dir, dest):
        """Absolute path of a single link's per-link archive DB, or None if the
        platform keeps no per-link archive. Mirrors the paths the runners use."""
        platform = link.get("platform")
        try:
            if platform == "coomerfans":
                return cf_archive_path(archive_dir, link, dest)
            if platform == "pawchive":
                return pawchive_archive_path(archive_dir, link, dest)
            if platform == "twitter":
                return twitter_archive_path(
                    archive_dir, link.get("username"), os.path.join(dest, "Twitter"))
            if platform == "bluesky":
                return bluesky_archive_path(archive_dir, link, os.path.join(dest, "Bluesky"))
            if platform == "derpibooru":
                return derpibooru_archive_path(archive_dir, link, dest)
            if platform == "discord":
                return discord_archive_path(archive_dir, link, dest)
            if platform == "simpcity":
                return simpcity_archive_path(archive_dir, link, dest)
            if platform == "album":
                return album_track.album_archive_path(
                    archive_dir, link.get("site"), link.get("album_id"), dest)
        except Exception:
            return None
        return None

    @staticmethod
    def _delete_db_and_sidecars(base):
        """Delete a sqlite DB and its -wal/-shm/-journal side files. Returns True if
        the main file was removed."""
        removed = False
        for p in (base, base + "-wal", base + "-shm", base + "-journal"):
            try:
                if p and os.path.isfile(p):
                    os.remove(p)
                    if p == base:
                        removed = True
            except OSError:
                pass
        return removed

    @classmethod
    def _delete_archive_db(cls, path):
        """Delete an archive DB, its per-link error store (the sibling .errors.db —
        so 'errors needing attention' resets), and all their sqlite side files.
        Returns True if the main archive .db was actually removed."""
        main_deleted = cls._delete_db_and_sidecars(path)
        try:
            cls._delete_db_and_sidecars(errors_db_path(path))
        except Exception:
            pass
        return main_deleted

    def _delete_creator_archives(self, creator_id, creator, state):
        """Remove each of a creator's per-link archive DBs (+ sqlite side files).
        Returns the basenames of the main .db files actually deleted."""
        archive_dir = (state.get("archive_dir") or "").strip()
        dest = creator.get("destination", "") or self._manifest_root(
            creator_id, creator, state)
        removed = []
        for link in creator.get("links", []):
            path = self._archive_path_for_link(link, archive_dir, dest)
            if not path:
                continue
            if self._delete_archive_db(path):
                removed.append(os.path.basename(path))

        # A pawchive/discord creator also keeps an external-links manifest (the
        # resolved checkmarks) at its destination. Clearing archives means "start
        # fresh", so drop the manifest too — otherwise a re-download keeps every
        # link you'd previously marked done hidden.
        for jp in self._link_manifest_paths(creator_id, creator, state):
            for p in (jp, os.path.splitext(jp)[0] + ".md"):
                try:
                    if os.path.isfile(p):
                        os.remove(p)
                        removed.append(os.path.basename(p))
                except OSError:
                    pass
        # A track-only creator's manifests live in a per-creator folder we own —
        # remove it once emptied (best-effort; ignored when files remain).
        if not creator.get("destination"):
            try:
                os.rmdir(self._manifest_root(creator_id, creator, state))
            except OSError:
                pass
        return removed

    def _delete_creator_error_dbs(self, creator_id, creator, state):
        """Delete each of a creator's per-link error stores (+ side files) so its
        'errors needing attention' resets to none. Archives and media are untouched."""
        archive_dir = (state.get("archive_dir") or "").strip()
        dest = creator.get("destination", "") or self._manifest_root(
            creator_id, creator, state)
        for link in creator.get("links", []):
            path = self._archive_path_for_link(link, archive_dir, dest)
            if path:
                self._delete_db_and_sidecars(errors_db_path(path))

    def _touch_creator(self, creator_id):
        try:
            state = self.load_state()
            creators = state.get("creators", {})
            if creator_id in creators:
                creators[creator_id]["last_used"] = datetime.now(timezone.utc).isoformat()
                state["creators"] = creators
                self.save_state(state)
        except Exception:
            pass

    @staticmethod
    def _years_in(base, images_name):
        """4-digit year folders directly under `base` and under base/<images_name>."""
        years = set()
        year_re = re.compile(r"^\d{4}$")

        def scan(d):
            try:
                for e in os.listdir(d):
                    if year_re.match(e) and os.path.isdir(os.path.join(d, e)):
                        years.add(int(e))
            except OSError:
                pass

        if base and os.path.isdir(base):
            scan(base)
            sub = os.path.join(base, images_name)
            if os.path.isdir(sub):
                scan(sub)
        return years

    # Earliest year offered in the "Download Year" picker. Covers Twitter's
    # founding (2006); anything a creator has on disk is merged in on top, so
    # older content still appears once it's been downloaded.
    _EARLIEST_SELECTABLE_YEAR = 2006

    def get_creator_years(self, creator_id):
        """Years selectable for a single-year download. Always offers a recent
        range so a brand-new creator can pick a year *before* anything has been
        downloaded, merged with any years already present on disk (newest first)."""
        c = self.load_state().get("creators", {}).get(creator_id)
        if not c:
            return []
        dest = c.get("destination", "")
        years = self._years_in(dest, "Images")                       # coomerfans/pawchive/derpibooru
        years |= self._years_in(os.path.join(dest, "Twitter"), "Images")  # twitter
        years |= self._years_in(os.path.join(dest, "Bluesky"), "Images")  # bluesky
        for sub in site_layout.site_folders(c):                         # ranked-site subfolders
            years |= self._years_in(sub, "Images")
        current = datetime.now(timezone.utc).year
        years |= set(range(self._EARLIEST_SELECTABLE_YEAR, current + 1))
        return sorted(years, reverse=True)

    # ── In-app media browser/player ─────────────────────────────────

    def _thumbs_dir(self, state=None):
        state = state or self.load_state()
        ad = (state.get("archive_dir") or "").strip()
        return os.path.join(ad, ".thumbs") if ad else os.path.join(APP_DIR, ".thumbs")

    def _configure_media(self, state):
        roots = [c.get("destination", "") for c in (state.get("creators") or {}).values()
                 if c.get("destination")]
        # Arbitrary ref/check folders from an active Duplicates scan need thumbnail
        # allowlisting too (they aren't creator roots).
        roots += [r for r in self._dupe_extra_roots if r]
        self._media.configure(roots, self._thumbs_dir(state))

    def media_base_url(self):
        """Base URL + token the frontend uses to build /media and /thumb requests."""
        self._media.start()
        self._configure_media(self.load_state())
        return {"base": self._media.base_url(), "token": self._media.token}

    def list_creator_media(self, creator_id):
        """A creator's media items (newest first), or reachable:false if the
        destination folder can't be read (e.g. the NAS is offline)."""
        state = self.load_state()
        c = state.get("creators", {}).get(creator_id)
        if not c:
            return {"reachable": False, "items": [], "error": "Creator not found"}
        if not c.get("destination"):
            return {"reachable": False, "items": [],
                    "error": "Tracked creator — no local media"}
        self._media.start()
        self._configure_media(state)
        res = scan_creator_media(c.get("destination", ""),
                                 site_dirs=site_layout.site_folders(c))
        res["name"] = c.get("name") or self._basename(c.get("destination", ""))
        res["destination"] = c.get("destination", "")
        return res

    # ── Download orchestration ──────────────────────────────────────

    def start_creator_download(self, creator_id, scope="everything", mode="full",
                               year=None, refresh_links=True, error_entries=None,
                               year_range=None):
        """Run a download across a scope of the creator's links.

        scope ∈ {everything, twitter, coomerfans, onlyfans, fansly, pawchive,
                 patreon, fanbox, derpibooru}
        mode  ∈ {full, latest, redownload_year, errors}
                 'errors' re-attempts only the creator's recorded download failures
                 (pawchive refetches a fresh URL; coomerfans/twitter re-run and
                 retry anything missing), flipping anything still gone to a
                 manual-grab entry surfaced by list_creator_errors.
        refresh_links — for the two whole-library modes ('full'/'redownload_year'),
                 whether to also re-scan pawchive/discord posts for external links
                 and rebuild the "Links needing attention" manifest. False leaves
                 that manifest untouched (redownload media only); ignored by the
                 other modes and by platforms without a links manifest.
        error_entries — (mode 'errors' only) a list of specific failure entry keys to
                 recheck — the panel's per-file / per-post / per-year retry. Restricts
                 the run to pawchive links and to just those recorded failures. None
                 (the default) rechecks every recorded error, as before.
        """
        if self._creator_runner and self._creator_runner.is_running:
            return {"error": "A download is already in progress"}
        # A verify/repair/import OR a Duplicates apply is a file/DB mutation on the
        # same creator — never let a download race it.
        if self._creator_aux_thread and self._creator_aux_thread.is_alive():
            return {"error": "Another operation (verify/import/duplicates) is in progress"}

        state = self.load_state()
        c = state.get("creators", {}).get(creator_id)
        if not c:
            return {"error": "Creator not found"}
        if not c.get("links"):
            return {"error": "This creator has no links yet — add some in Configure Links."}
        if mode == "redownload_year" and not year:
            return {"error": "Select a year to download"}
        if not filter_links(c["links"], scope):
            return {"error": f"No '{scope}' links for this creator."}
        # A links-only creator downloads nothing, and only pawchive collects
        # external links without downloading — a scope with no pawchive link
        # would be a no-op, so say so instead of running an empty pass.
        if is_track_only(c) and not any(
                l.get("platform") in LINK_COLLECTING
                for l in filter_links(c["links"], scope)):
            return {"error": "This creator is links-only — only its pawchive/SimpCity "
                             "links collect external links, and this scope has none."}

        try:
            workers = max(3, min(10, int(state.get("cf_concurrency") or 5)))
        except (TypeError, ValueError):
            workers = 5
        # pawchive's own concurrency knob. Its CDN bandwidth-caps each connection to
        # ~1 MB/s, so throughput scales with parallel (independent) connections — ~6
        # is the sweet spot. Clamped to the runner's 1..10 range.
        try:
            pawchive_workers = max(1, min(10, int(state.get("pawchive_concurrency") or 6)))
        except (TypeError, ValueError):
            pawchive_workers = 6

        # Only a list of non-empty entry strings; anything else means "recheck all".
        entries = None
        if mode == "errors" and isinstance(error_entries, (list, tuple)):
            entries = [str(e) for e in error_entries if e]
            entries = entries or None

        # Effective year range for a 'Fetch Latest' run (pawchive/coomerfans only):
        # an explicit `year_range` is a ONE-OFF (not persisted); otherwise fall back to
        # the creator's saved default. Other modes carry `year` instead and ignore this.
        eff_range = None
        if mode == "latest":
            eff_range = year_range if year_range is not None else (c.get("latest_range") or None)

        self._touch_creator(creator_id)
        self._creator_runner = CreatorRunner(workers=workers,
                                             pawchive_workers=pawchive_workers)
        self._creator_thread = threading.Thread(
            target=self._run_creator_download,
            args=(creator_id, c, scope, mode, year, bool(refresh_links), entries,
                  eff_range),
            daemon=True,
        )
        self._creator_thread.start()
        return {"status": "started", "mode": mode, "scope": scope}

    def _run_creator_download(self, creator_id, creator, scope, mode, year,
                              refresh_links=True, error_entries=None,
                              year_range=None, after=None):
        state = self.load_state()
        runner = self._creator_runner

        def _complete(d):
            if after is not None:
                try:
                    after(runner, d)
                except Exception:
                    pass
            self._push_js("onCreatorComplete", d)

        self._creator_runner.run(
            creator=creator,
            scope=scope,
            mode=mode,
            year=year,
            year_range=year_range,
            refresh_links=refresh_links,
            error_entries=error_entries,
            links_root=self._manifest_root(creator_id, creator, state),
            archive_dir=(state.get("archive_dir") or "").strip(),
            cookies_path=state.get("cookies_path") or "",
            cookies_browser=state.get("cookies_browser") or "",
            pawchive_cookies_path=state.get("pawchive_cookies_path") or "",
            pawchive_user_agent=state.get("pawchive_user_agent") or "",
            simpcity_cookies_path=state.get("simpcity_cookies_path") or "",
            simpcity_user_agent=state.get("simpcity_user_agent") or "",
            derpibooru_api_key=state.get("derpibooru_api_key") or "",
            derpibooru_filter_id=state.get("derpibooru_filter_id") or "",
            discord_token=state.get("discord_token") or "",
            discord_token_type=state.get("discord_token_type") or "user",
            bluesky_username=(state.get("bluesky_username") or "").strip(),
            bluesky_password=(state.get("bluesky_app_password") or "").strip(),
            bluesky_pds=state.get("bluesky_pds") or "",
            on_progress=lambda d: self._push_js("onCreatorProgress", d),
            on_complete=_complete,
            on_error=lambda d: self._push_js("onCreatorError", d),
        )

    def cancel_creator_download(self):
        self._aux_cancel.set()   # stops a verify/repair in progress
        if self._creator_runner and self._creator_runner.is_running:
            self._creator_runner.cancel()
        return {"status": "cancelling"}

    def skip_download(self, entry_id):
        """Skip a single in-progress download (by its entry id) without cancelling
        the whole run. Remembered so future runs never re-fetch it (pawchive)."""
        if self._creator_runner and self._creator_runner.is_running:
            self._creator_runner.request_skip(entry_id)
        return {"status": "skipping", "id": entry_id}

    def get_creator_status(self):
        r = self._creator_runner
        if r:
            return {
                "running": r.is_running,
                "downloaded": r.downloaded_count,
                "skipped": r.skipped_count,
                "errors": r.error_count,
            }
        return {"running": False, "downloaded": 0, "skipped": 0, "errors": 0}

    def _aux_busy(self):
        return ((self._creator_runner and self._creator_runner.is_running)
                or (self._creator_aux_thread and self._creator_aux_thread.is_alive()))

    # ── Album downloader (Albums tab) ───────────────────────────────

    def _album_busy(self):
        return bool(self._album_runner and self._album_runner.is_running)

    def start_album_download(self, destination, links, retry=False,
                             creator_id=None, force_urls=None):
        """Download whole albums (bunkr/cyberdrop/filester) into `destination`.

        `links` is a list of pasted lines; each may carry an optional inline
        `<url> | <password>`. `creator_id` (Albums tab) ties the run to an album-
        creator so results are recorded to its ledger and `destination` defaults
        to its root_dir. `force_urls` is the subset to re-download whole (the
        "Redownload whole" choice); the rest scan for new only. Routed per-site
        to cyberdrop-dl or gallery-dl. Pushes onAlbum{Progress,Complete,Error}.
        """
        if self._album_busy():
            return {"error": "An album download is already in progress"}
        # Share the single-download-at-a-time invariant with creator downloads.
        if self._creator_runner and self._creator_runner.is_running:
            return {"error": "A download is already in progress"}
        if self._creator_aux_thread and self._creator_aux_thread.is_alive():
            return {"error": "Another operation (verify/import/duplicates) is in progress"}

        state = self.load_state()
        # In creator mode the destination is the album-creator's root_dir.
        if creator_id:
            ac = (state.get("album_creators") or {}).get(creator_id)
            if not ac:
                return {"error": "Album creator not found"}
            destination = ac.get("root_dir") or destination

        destination = (destination or "").strip()
        if not destination:
            return {"error": "Pick a destination folder first"}
        if not os.path.isdir(destination):
            return {"error": "That destination folder doesn't exist"}
        urls = [str(x) for x in (links or []) if str(x).strip()]
        if not urls:
            return {"error": "Paste at least one album link"}
        forced = [str(x) for x in (force_urls or []) if str(x).strip()]

        self._album_runner = AlbumRunner(
            APP_DIR,
            cookies_path=state.get("cookies_path") or "",
            cookies_browser=state.get("cookies_browser") or "",
        )
        self._album_thread = threading.Thread(
            target=self._run_album_download,
            args=(destination, urls, bool(retry), creator_id, forced),
            daemon=True,
        )
        self._album_thread.start()
        return {"status": "started"}

    def _run_album_download(self, destination, urls, retry, creator_id, force_urls):
        def _on_complete(summary):
            # Record per-link results to the album-creator's ledger before the UI
            # is notified, so a refresh shows updated counts/dates immediately.
            if creator_id:
                try:
                    self._record_album_results(creator_id, summary.get("results") or [])
                except Exception:
                    pass
            self._push_js("onAlbumComplete", summary)

        self._album_runner.run(
            destination=destination,
            links=urls,
            retry=retry,
            force_urls=force_urls,
            on_progress=lambda d: self._push_js("onAlbumProgress", d),
            on_complete=_on_complete,
            on_error=lambda d: self._push_js("onAlbumError", d),
        )

    def cancel_album_download(self):
        if self._album_runner and self._album_runner.is_running:
            self._album_runner.cancel()
        return {"status": "cancelling"}

    def list_album_errors(self, destination):
        """Recorded per-file failures for a destination (for the Retry panel).

        Returns {failures:[{url,filename,page_url,reason,attempts}]} — the
        retryable stragglers (state 'failed'), newest first."""
        destination = (destination or "").strip()
        if not destination:
            return {"failures": []}
        db_path = album_errors_db(album_state_dir(APP_DIR, destination))
        store = open_errors_store(db_path)
        if store is None:
            return {"failures": []}
        try:
            rows = store.list_failures(state="failed")
        finally:
            try:
                store.close()
            except Exception:
                pass
        rows.sort(key=lambda r: r.get("last_attempt") or "", reverse=True)
        return {"failures": [
            {
                "entry": r.get("entry"),
                "url": r.get("url"),
                "filename": r.get("filename"),
                "page_url": r.get("page_url"),
                "reason": r.get("reason"),
                "attempts": r.get("attempts"),
            }
            for r in rows
        ]}

    def dismiss_album_error(self, destination, entry):
        """Tick a failed file off the Albums retry panel (sticky — never re-shown
        or re-attempted unless the album is force-redownloaded)."""
        destination = (destination or "").strip()
        if not destination or not entry:
            return {"status": "noop"}
        db_path = album_errors_db(album_state_dir(APP_DIR, destination))
        store = open_errors_store(db_path)
        if store is None:
            return {"status": "noop"}
        try:
            store.dismiss(entry)
        finally:
            try:
                store.close()
            except Exception:
                pass
        return {"status": "dismissed"}

    # ── Album creators (Albums-tab registry, isolated from `creators`) ──

    @staticmethod
    def _album_norm_url(url):
        """Match key for an album link: host+path, lowercased, no trailing slash."""
        try:
            from urllib.parse import urlparse
            p = urlparse((url or "").strip())
            host = (p.hostname or "").lower()
            path = (p.path or "").rstrip("/")
            return f"{host}{path}" if host else (url or "").strip().lower()
        except Exception:
            return (url or "").strip().lower()

    def _gen_album_id(self):
        return "ac_" + base64.urlsafe_b64encode(os.urandom(6)).decode("ascii").rstrip("=")

    def list_album_creators(self):
        """All album creators (name + root + link count), newest-used first."""
        state = self.load_state()
        acs = state.get("album_creators") or {}
        out = [
            {
                "id": ac.get("id", cid),
                "name": ac.get("name") or self._basename(ac.get("root_dir", "")),
                "root_dir": ac.get("root_dir", ""),
                "link_count": len(ac.get("links") or []),
                "last_used": ac.get("last_used") or "",
            }
            for cid, ac in acs.items()
        ]
        out.sort(key=lambda a: a.get("last_used") or "", reverse=True)
        return out

    def get_album_creator(self, creator_id):
        state = self.load_state()
        return (state.get("album_creators") or {}).get(creator_id)

    def save_album_creator(self, payload):
        """Create or update an album creator. Requires name + root_dir; makes the
        folder. Returns {id}. Never touches the regular `creators` map."""
        payload = payload or {}
        name = (payload.get("name") or "").strip()
        root = self._fwd(payload.get("root_dir"))
        if not root:
            return {"error": "Root folder is required"}
        if not name:
            name = self._basename(root)
        try:
            os.makedirs(root, exist_ok=True)
        except OSError:
            pass
        state = self.load_state()
        acs = state.get("album_creators") or {}
        cid = payload.get("id") or self._gen_album_id()
        existing = acs.get(cid, {})
        acs[cid] = {
            "id": cid,
            "name": name,
            "root_dir": root,
            "links": existing.get("links") or [],
            "created": existing.get("created") or self._now_iso(),
            "last_used": existing.get("last_used") or "",
        }
        self.save_state({"album_creators": acs, "last_album_creator": cid})
        return {"id": cid}

    def delete_album_creator(self, creator_id):
        state = self.load_state()
        acs = state.get("album_creators") or {}
        if creator_id in acs:
            acs.pop(creator_id, None)
            self.save_state({"album_creators": acs})
        return {"status": "deleted"}

    def add_album_link(self, creator_id, url, password=None):
        """Add a bunkr/cyberdrop/filester link to an album creator (deduped)."""
        url = (url or "").strip()
        site = album_sites.detect_site(url)
        if not site:
            return {"error": "Not a supported album link (bunkr / cyberdrop / filester)"}
        state = self.load_state()
        acs = state.get("album_creators") or {}
        ac = acs.get(creator_id)
        if not ac:
            return {"error": "Album creator not found"}
        links = ac.get("links") or []
        key = self._album_norm_url(url)
        if any(self._album_norm_url(l.get("url")) == key for l in links):
            return {"error": "That link is already in this creator"}
        links.append({
            "url": url, "site": site["key"],
            "password": (password or "").strip() or None,
            "title": None, "subfolder": None, "file_count": 0,
            "first_downloaded": None, "last_run": None,
        })
        ac["links"] = links
        self.save_state({"album_creators": acs})
        return {"status": "added", "site": site["key"]}

    def remove_album_link(self, creator_id, url):
        state = self.load_state()
        acs = state.get("album_creators") or {}
        ac = acs.get(creator_id)
        if not ac:
            return {"error": "Album creator not found"}
        key = self._album_norm_url(url)
        ac["links"] = [l for l in (ac.get("links") or [])
                       if self._album_norm_url(l.get("url")) != key]
        self.save_state({"album_creators": acs})
        return {"status": "removed"}

    def check_album_links(self, urls):
        """For each url, whether it's already recorded in some album creator.

        Returns {results:[{url, known, creator_id, creator_name, root_dir, title,
        file_count, last_run}]} so the UI can offer Redownload/Scan-new/Skip."""
        state = self.load_state()
        acs = state.get("album_creators") or {}
        # Index every downloaded link by normalized url.
        index = {}
        for cid, ac in acs.items():
            for l in ac.get("links") or []:
                if l.get("last_run"):   # only "known" once actually downloaded
                    index[self._album_norm_url(l.get("url"))] = (ac, l)
        out = []
        for u in urls or []:
            u = str(u).strip()
            hit = index.get(self._album_norm_url(u))
            if hit:
                ac, l = hit
                out.append({
                    "url": u, "known": True,
                    "creator_id": ac.get("id"), "creator_name": ac.get("name"),
                    "root_dir": ac.get("root_dir"), "title": l.get("title"),
                    "subfolder": l.get("subfolder"), "file_count": l.get("file_count"),
                    "last_run": l.get("last_run"),
                })
            else:
                out.append({"url": u, "known": False})
        return {"results": out}

    def _record_album_results(self, creator_id, results):
        """Fold a run's per-link outcomes into the album creator's ledger."""
        if not results:
            return
        state = self.load_state()
        acs = state.get("album_creators") or {}
        ac = acs.get(creator_id)
        if not ac:
            return
        links = ac.get("links") or []
        by_key = {self._album_norm_url(l.get("url")): l for l in links}
        now = self._now_iso()
        for r in results:
            key = self._album_norm_url(r.get("url"))
            l = by_key.get(key)
            if l is None:
                # A pasted link not yet saved on this creator — add it now.
                l = {"url": r.get("url"), "site": r.get("site"), "password": None,
                     "title": None, "subfolder": None, "file_count": 0,
                     "first_downloaded": None, "last_run": None}
                links.append(l)
                by_key[key] = l
            if r.get("title"):
                l["title"] = r.get("title")
            if r.get("subfolder"):
                l["subfolder"] = r.get("subfolder")
            # Cumulative count of files pulled for this album (grows as scan-for-
            # new adds more). Reset to this run's count on a forced whole redownload.
            l["file_count"] = (l.get("file_count") or 0) + (r.get("downloaded") or 0)
            l["last_run"] = now
            if not l.get("first_downloaded"):
                l["first_downloaded"] = now
        ac["links"] = links
        ac["last_used"] = now
        self.save_state({"album_creators": acs})

    @staticmethod
    def _now_iso():
        return datetime.now().strftime("%Y-%m-%d %H:%M")

    @staticmethod
    def _tag(link, data):
        d = dict(data)
        if d.get("message"):
            d["message"] = f"[{link_label(link)}] {d['message']}"
        return d

    # ── Verify & Repair (coomerfans links only) ─────────────────────

    def start_creator_verify(self, creator_id, deep=False):
        """Scan a creator's coomerfans files for present-but-broken media across
        all of their coomerfans links. Missing files are ignored (intentional
        deletions). `deep` also decode-scans videos to catch right-size-but-corrupt
        files (slower)."""
        if self._aux_busy():
            return {"error": "An operation is already in progress"}

        state = self.load_state()
        c = state.get("creators", {}).get(creator_id)
        if not c:
            return {"error": "Creator not found"}
        cf_links = [l for l in c.get("links", []) if l.get("platform") == "coomerfans"]
        if not cf_links:
            return {"error": "This creator has no coomerfans links to verify."}
        if not c.get("destination"):
            return {"error": "This creator has no destination folder to verify."}

        archive_dir = (state.get("archive_dir") or "").strip()
        self._aux_cancel.clear()
        self._verify_broken = []
        self._creator_aux_thread = threading.Thread(
            target=self._run_creator_verify, args=(c, cf_links, archive_dir, bool(deep)),
            daemon=True)
        self._creator_aux_thread.start()
        return {"status": "started"}

    def _run_creator_verify(self, creator, cf_links, archive_dir, deep=False):
        try:
            session = make_session()
            dest = creator["destination"]
            checked = present = 0
            items = []
            for link in cf_links:
                if self._aux_cancel.is_set():
                    break
                archive_path = cf_archive_path(archive_dir, link, dest)
                if not os.path.isfile(archive_path):
                    self._push_js("onCreatorProgress", self._tag(
                        link, {"type": "info", "message": "no archive — nothing to verify"}))
                    continue
                res = find_broken(
                    archive_path, dest, link["service"], link["user_id"], session,
                    on_progress=lambda d, _l=link: self._push_js("onCreatorProgress", self._tag(_l, d)),
                    should_cancel=self._aux_cancel.is_set,
                    deep=deep,
                )
                checked += res["checked"]
                present += res["present"]
                if res["broken"]:
                    self._verify_broken.append({"link": link, "broken": res["broken"]})
                    for b in res["broken"]:
                        items.append({"filename": b["filename"], "reason": b["reason"]})
            self._push_js("onCreatorVerifyResult", {
                "checked": checked, "present": present, "count": len(items),
                "items": items, "cancelled": self._aux_cancel.is_set(),
            })
        except Exception as e:
            self._push_js("onCreatorVerifyResult", {"error": str(e)})

    def start_creator_repair(self, creator_id):
        """Re-download the present-but-broken files found by the last verify."""
        if self._aux_busy():
            return {"error": "An operation is already in progress"}
        if not self._verify_broken:
            return {"error": "Nothing to repair — run Verify first."}

        state = self.load_state()
        c = state.get("creators", {}).get(creator_id)
        if not c:
            return {"error": "Creator not found"}
        archive_dir = (state.get("archive_dir") or "").strip()
        self._aux_cancel.clear()
        self._creator_aux_thread = threading.Thread(
            target=self._run_creator_repair, args=(c, archive_dir), daemon=True)
        self._creator_aux_thread.start()
        count = sum(len(g["broken"]) for g in self._verify_broken)
        return {"status": "started", "count": count}

    def _run_creator_repair(self, creator, archive_dir):
        session = make_session()
        dest = creator["destination"]
        total_repaired = total_bad = 0
        try:
            for group in self._verify_broken:
                if self._aux_cancel.is_set():
                    break
                link, broken = group["link"], group["broken"]
                archive_path = cf_archive_path(archive_dir, link, dest)
                runner = CoomerfansRunner()
                runner._session = session
                runner._destination = dest
                runner._service = link["service"]
                runner._archive = CfArchive(archive_path)
                runner._on_progress = lambda d, _l=link: self._push_js(
                    "onCreatorProgress", self._tag(_l, d))
                runner._cancel_event = self._aux_cancel   # share cancel
                runner._running = True
                try:
                    res = repair_broken(
                        broken, dest, link["service"], link["user_id"], runner, session,
                        on_progress=lambda d, _l=link: self._push_js(
                            "onCreatorProgress", self._tag(_l, d)),
                        should_cancel=self._aux_cancel.is_set,
                    )
                    total_repaired += res["repaired"]
                    total_bad += res["still_bad"]
                finally:
                    runner._running = False
                    try:
                        runner._archive.close()
                    except Exception:
                        pass
            self._verify_broken = []
            self._push_js("onCreatorRepairComplete", {
                "repaired": total_repaired, "still_bad": total_bad,
                "cancelled": self._aux_cancel.is_set(),
            })
        except Exception as e:
            self._push_js("onCreatorRepairComplete", {
                "repaired": total_repaired, "still_bad": total_bad, "error": str(e)})

    # ── Duplicates panel (dedup/similar detection) ──────────────────

    DEDUPE_DIR = os.path.join(APP_DIR, ".dedupe")

    def _ffmpeg_exe(self):
        try:
            return self._media._ffmpeg_exe()
        except Exception:
            return None

    def _open_sig_cache(self, archive_dir):
        cp = cache_path(archive_dir)
        if not cp:
            return None
        try:
            return SigCache(cp)
        except Exception:
            return None

    def _archive_candidates(self, creator, archive_dir):
        """(db_path list) for the creator's coomerfans+pawchive links — the archives
        whose rows map a downloaded filename back to an entry (for _new adoption)."""
        out = []
        dest = creator.get("destination", "")
        for link in creator.get("links", []):
            plat = link.get("platform")
            if plat == "coomerfans":
                out.append(cf_archive_path(archive_dir, link, dest))
            elif plat == "pawchive":
                out.append(pawchive_archive_path(archive_dir, link, dest))
        return [p for p in out if p and os.path.isfile(p)]

    def _make_entry_resolver(self, creator, archive_dir):
        """A closure filename->(db_path, entry) over the creator's cf/pawchive DBs.
        Twitter/derpibooru/discord are intentionally excluded (different schema /
        no expected_size), so their matches fall back to manual review."""
        dbs = self._archive_candidates(creator, archive_dir)

        def resolve(filename, kind, year):
            for db in dbs:
                try:
                    conn = sqlite3.connect(db)
                    try:
                        cur = conn.execute(
                            "SELECT entry FROM archive WHERE filename=? LIMIT 1",
                            (filename,))
                        row = cur.fetchone()
                    finally:
                        conn.close()
                except Exception:
                    continue
                if row:
                    return (db, row[0])
            return None
        return resolve

    def start_dupe_scan(self, creator_id, mode="within", params=None):
        """Scan for duplicate/similar media. mode ∈ {within, ref_check, new}.
        params: {image_distance?, orientations?, ref_dir?, check_dir?}."""
        if self._aux_busy():
            return {"error": "An operation is already in progress"}
        params = params or {}
        state = self.load_state()
        archive_dir = (state.get("archive_dir") or "").strip()

        dest = ref_dir = check_dir = ""
        if mode in ("within", "new"):
            c = state.get("creators", {}).get(creator_id)
            if not c:
                return {"error": "Creator not found"}
            dest = c.get("destination", "")
            if not dest:
                return {"error": "This creator has no destination folder."}
            try:
                os.listdir(dest)
            except OSError:
                return {"error": f"Folder not reachable (NAS offline?): {dest}"}
        elif mode == "ref_check":
            ref_dir = (params.get("ref_dir") or "").strip()
            check_dir = (params.get("check_dir") or "").strip()
            if not os.path.isdir(ref_dir) or not os.path.isdir(check_dir):
                return {"error": "Pick two valid folders (reference and check)."}
        else:
            return {"error": f"Unknown mode: {mode}"}

        self._dupe_ctx = {"mode": mode, "creator_id": creator_id, "dest": dest,
                          "ref_dir": ref_dir, "check_dir": check_dir,
                          "archive_dir": archive_dir}
        # Allowlist arbitrary folders for /thumb during this scan.
        self._dupe_extra_roots = [d for d in (dest, ref_dir, check_dir) if d]
        self._media.start()
        self._configure_media(state)

        self._aux_cancel.clear()
        self._dupe_result = None
        self._dupe_groups = {}
        self._creator_aux_thread = threading.Thread(
            target=self._run_dupe_scan, args=(creator_id, mode, params, archive_dir),
            daemon=True)
        self._creator_aux_thread.start()
        return {"status": "started", "mode": mode}

    def _run_dupe_scan(self, creator_id, mode, params, archive_dir):
        cache = self._open_sig_cache(archive_dir)
        ffmpeg = self._ffmpeg_exe()
        prog = lambda d: self._push_js("onDupeProgress", d)
        try:
            opts = {"image_distance": int(params.get("image_distance",
                                                     media_hash.IMAGE_DEFAULT_DISTANCE)),
                    "orientations": bool(params.get("orientations", mode == "new"))}
            if mode == "within":
                res = dedupe.scan_within(
                    self._dupe_ctx["dest"], cache, ffmpeg, opts,
                    on_progress=prog, should_cancel=self._aux_cancel.is_set)
            elif mode == "ref_check":
                res = dedupe.scan_ref_check(
                    self._dupe_ctx["ref_dir"], self._dupe_ctx["check_dir"],
                    cache, ffmpeg, opts,
                    on_progress=prog, should_cancel=self._aux_cancel.is_set)
            else:  # new
                state = self.load_state()
                creator = state.get("creators", {}).get(creator_id, {})
                resolver = self._make_entry_resolver(creator, archive_dir)
                res = dedupe.scan_new_ingest(
                    self._dupe_ctx["dest"], cache, ffmpeg, resolve_entry=resolver,
                    opts=opts, on_progress=prog, should_cancel=self._aux_cancel.is_set)
            self._dupe_result = res
            self._dupe_groups = {g["id"]: g for g in res.get("groups", [])}
            group_count = len(res.get("groups", []))
            file_count = sum(len(g["items"]) for g in res.get("groups", []))
            self._push_js("onDupeScanResult", {
                "reachable": res.get("reachable", True), "mode": mode,
                "groups": res.get("groups", []),
                "unmatched_new": res.get("unmatched_new", []),
                "group_count": group_count, "file_count": file_count,
                "note": res.get("note"),
                "cancelled": self._aux_cancel.is_set(),
                "base": self._media.base_url(), "token": self._media.token,
            })
        except Exception as e:
            self._push_js("onDupeScanResult", {"error": str(e)})
        finally:
            if cache:
                cache.close()

    def start_dupe_apply(self, decisions):
        """Apply the user's per-group decisions from the last scan. Reversible."""
        if self._aux_busy():
            return {"error": "An operation is already in progress"}
        if not self._dupe_result or not self._dupe_groups:
            return {"error": "Nothing to apply — run a scan first."}
        if not isinstance(decisions, (list, tuple)) or not decisions:
            return {"error": "No decisions selected."}

        os.makedirs(self.DEDUPE_DIR, exist_ok=True)
        journal = os.path.join(self.DEDUPE_DIR, f"apply-{self._backup_stamp()}.jsonl")
        self._aux_cancel.clear()
        self._creator_aux_thread = threading.Thread(
            target=self._run_dupe_apply, args=(list(decisions), journal), daemon=True)
        self._creator_aux_thread.start()
        return {"status": "started", "count": len(decisions)}

    def _run_dupe_apply(self, decisions, journal):
        try:
            res = dedupe_apply.apply(
                decisions, self._dupe_groups, self._dupe_ctx, journal,
                on_progress=lambda d: self._push_js("onDupeApplyProgress", d),
                should_cancel=self._aux_cancel.is_set)
            self._dupe_apply = res
            self._push_js("onDupeApplyComplete", {
                "moved": res["moved"], "renamed": res["renamed"],
                "adopted": res["adopted"], "deleted": res["deleted"],
                "skipped": res["skipped"], "errors": res["errors"],
                "journal": os.path.basename(res["journal"]),
                "cancelled": self._aux_cancel.is_set(),
            })
        except Exception as e:
            self._push_js("onDupeApplyComplete", {"error": str(e)})

    def dupe_revert(self, journal=None):
        """Undo the last (or a named) dedup apply — restores disk + archive."""
        if self._aux_busy():
            return {"error": "An operation is already in progress"}
        name = journal or (os.path.basename(self._dupe_apply["journal"])
                           if self._dupe_apply else None)
        if not name:
            return {"error": "No apply to undo."}
        path = os.path.join(self.DEDUPE_DIR, name)
        if not os.path.isfile(path):
            return {"error": f"Journal not found: {name}"}
        res = dedupe_apply.revert(path)
        return {"status": "reverted", "restored": res["restored"],
                "errors": res["errors"]}

    def cancel_dupe(self):
        self._aux_cancel.set()
        return {"status": "cancelling"}

    # ── PMV tracker ────────────────────────────────────────────────
    # Tracks PMV creators across rule34video / iwara / pawchive and keeps a
    # per-video ✓/✗ checklist with catalogue numbers. Metadata only: nothing
    # here ever downloads a file. Creator records live in state
    # (`pmv_creators`); per-site video manifests live under
    # <archive_dir>/pmv/<pc_id>/ (see backend/pmv_tracker.py).

    def _pmv_busy(self):
        t = getattr(self, "_pmv_thread", None)
        return bool(t and t.is_alive())

    def _gen_pmv_id(self):
        return "pc_" + base64.urlsafe_b64encode(os.urandom(6)).decode("ascii").rstrip("=")

    def _pmv_root(self, creator_id, state=None):
        """Folder holding a PMV creator's manifests: <archive_dir>/pmv/<id>, or
        <app>/.pmv/<id> when no archive dir is configured (mirrors _manifest_root)."""
        state = state if state is not None else self.load_state()
        base = (state.get("archive_dir") or "").strip()
        if base and os.path.isdir(base):
            return os.path.join(base, "pmv", creator_id or "unknown")
        return os.path.join(APP_DIR, ".pmv", creator_id or "unknown")

    @staticmethod
    def _pmv_read_manifest(root, link):
        """Read one site's manifest for display. Deliberately NOT under the
        manifest lock: the fetch job holds that lock for a site's whole network
        walk, so a display read waiting on it hung the detail pane mid-fetch (and
        let a later reload overtake it). Saves are atomic replaces and
        load_manifest retries a file caught busy, so an unlocked read is safe. A
        file that stays busy comes back as an empty placeholder carrying the
        error — fine only because display paths never save it."""
        path = pt.manifest_path(root, pt.link_key(link))
        try:
            return pt.load_manifest(path, link.get("platform"), link.get("user_id"))
        except pt.ManifestUnavailable as e:
            m = pt.new_manifest(link.get("platform"), link.get("user_id"))
            m["last_error"] = f"{e} — try again in a moment"
            return m

    def _pmv_creators(self, state=None):
        state = state if state is not None else self.load_state()
        pcs = state.get("pmv_creators")
        return pcs if isinstance(pcs, dict) else {}

    @staticmethod
    def _pmv_tags(value):
        if isinstance(value, str):
            value = value.split(",")
        out = []
        for t in value or []:
            t = str(t).strip()
            if t and t not in out:
                out.append(t)
        return out

    def resolve_pmv_link(self, url):
        """Validate a pasted rule34video / iwara / pawchive URL for the PMV editor.
        Returns {valid, platform, user_id, username, display_name, service?, url,
        site_code} or {valid: False}. Name lookups are best-effort network calls."""
        url = (url or "").strip()
        low = url.lower()
        if "rule34video.com" in low:
            m = r34.parse_member_url(url)
            uid = m["user_id"] if m else None
            name = ""
            try:
                sess = r34.make_session()
                if not uid and r34.video_id_from_url(url):
                    # A video link: find its uploader.
                    d = r34.fetch_video_detail(sess, url)
                    uid = d.get("uploader_id")
                if uid:
                    name = (r34.fetch_member(sess, uid) or {}).get("name") or ""
            except Exception:
                pass
            if uid:
                return {"valid": True, "platform": "rule34video", "user_id": uid,
                        "username": name, "display_name": name,
                        "url": r34.member_url(uid), "site_code": pt.default_site_code("rule34video")}
            return {"valid": False}
        if "iwara.tv" in low or "iwara.ai" in low:
            m = iw.parse_profile_url(url)
            if not m:
                return {"valid": False}
            username, platform = m["username"], m["platform"]
            uuid, name = "", ""
            try:
                p = iw.fetch_profile(iw.make_session(platform), username)
                uuid, name = p.get("id") or "", p.get("name") or ""
            except Exception:
                pass
            return {"valid": True, "platform": platform, "user_id": uuid, "username": username,
                    "display_name": name, "url": iw.profile_url(username, platform),
                    "site_code": pt.default_site_code(platform),
                    "note": "" if uuid else "profile lookup failed — will retry on fetch"}
        if "hmvmania.com" in low:
            m = hmv.parse_author_url(url)
            if not m:
                return {"valid": False}
            slug, name = m["slug"], ""
            try:
                name = hmv.fetch_author(hmv.make_session(), slug).get("name") or ""
            except Exception:
                pass
            return {"valid": True, "platform": "hmvmania", "user_id": slug, "username": slug,
                    "display_name": name, "url": hmv.author_url(slug),
                    "site_code": pt.default_site_code("hmvmania")}
        if "pmvhaven.com" in low:
            m = pmvh.parse_profile_url(url)
            if not m:
                return {"valid": False}
            uid, username, name = m["user_id"], m["username"], ""
            try:
                sess = pmvh.make_session()
                if not uid:
                    uid = pmvh.resolve_username(sess, username)
                if uid:
                    p = pmvh.fetch_profile(sess, uid)
                    name = p.get("name") or ""
                    username = username or p.get("username") or ""
            except Exception:
                pass
            if not uid and not username:
                return {"valid": False}
            return {"valid": True, "platform": "pmvhaven", "user_id": uid, "username": username,
                    "display_name": name or username,
                    "url": pmvh.profile_url(uid or username),
                    "site_code": pt.default_site_code("pmvhaven"),
                    "note": "" if uid else "profile lookup failed — will retry on fetch"}
        if "x.com" in low or "twitter.com" in low:
            m = twp.parse_profile_url(url)
            if not m:
                return {"valid": False}
            username = m["username"]
            return {"valid": True, "platform": "twitter", "user_id": username.lower(),
                    "username": username, "display_name": "@" + username,
                    "url": twp.media_url(username), "site_code": pt.default_site_code("twitter")}
        if "pawchive" in low:
            pw = pw_parse_creator_url(url)
            if not pw:
                return {"valid": False}
            name = ""
            try:
                state = self.load_state()
                sess = pw_make_session(user_agent=state.get("pawchive_user_agent") or None,
                                       cookies_path=state.get("pawchive_cookies_path") or None)
                name = pw_fetch_profile(sess, pw["service"], pw["user_id"]).get("name") or ""
            except Exception:
                pass
            return {"valid": True, "platform": "pawchive", "service": pw["service"],
                    "user_id": pw["user_id"], "username": name, "display_name": name,
                    "url": pw_creator_url(pw["service"], pw["user_id"]),
                    "site_code": pt.default_site_code("pawchive", pw["service"])}
        return {"valid": False}

    def _pmv_clean_link(self, raw):
        """Normalize one link record from the editor; resolves URL-only entries."""
        if not isinstance(raw, dict):
            return None
        link = dict(raw)
        if not link.get("platform") or (link["platform"] not in ("iwara", "iwara_ai", "pmvhaven") and not link.get("user_id")):
            info = self.resolve_pmv_link(link.get("url", ""))
            if not info.get("valid"):
                return None
            code = link.get("site_code")
            link = info
            if code:
                link["site_code"] = code
        if link.get("platform") not in pt.PLATFORMS:
            return None
        out = {
            "platform": link["platform"],
            "url": link.get("url") or "",
            "user_id": str(link.get("user_id") or ""),
            "username": link.get("username") or "",
            "display_name": link.get("display_name") or "",
            "site_code": (link.get("site_code") or "").strip() or pt.default_site_code(link["platform"], link.get("service")),
        }
        if link["platform"] == "pawchive":
            out["service"] = (link.get("service") or "").lower()
            if not out["service"] or not out["user_id"]:
                return None
            if out["site_code"] == "Pawchive":          # old generic default → origin service
                out["site_code"] = pt.default_site_code("pawchive", out["service"])
        elif link["platform"] in ("iwara", "iwara_ai", "pmvhaven"):
            if not out["username"] and not out["user_id"]:
                return None
        elif link["platform"] == "twitter":
            # Keyed by the handle (lowercase): the manifest is twitter_<handle>.json.
            out["username"] = out["username"] or out["user_id"]
            out["user_id"] = out["username"].lower()
            if not out["user_id"]:
                return None
        elif not out["user_id"]:
            return None
        return out

    def list_pmv_creators(self):
        """Every PMV creator with per-site counts (reads the manifests)."""
        state = self.load_state()
        pcs = self._pmv_creators(state)
        last_fetch = state.get("pmv_last_fetch") or {}
        out = []
        for cid, rec in pcs.items():
            root = self._pmv_root(cid, state)
            total = {"total": 0, "unreviewed": 0, "new": 0, "downloaded": 0,
                     "skipped": 0, "shifted": 0, "gone": 0}
            sites = []
            for link in rec.get("links") or []:
                key = pt.link_key(link)
                m = self._pmv_read_manifest(root, link)
                c = pt.counts(m)
                for k in total:
                    total[k] += c.get(k, 0)
                sites.append({"link_key": key, "platform": link.get("platform"),
                              "site_code": pt.link_site_code(link),
                              "username": link.get("username") or "",
                              "display_name": link.get("display_name") or "",
                              "url": link.get("url") or "", "counts": c,
                              "last_fetch": m.get("last_fetch") or "",
                              "last_error": m.get("last_error") or "",
                              "initial_complete": bool(m.get("initial_complete"))})
            out.append({"id": rec.get("id", cid), "name": rec.get("name") or cid,
                        "tags": rec.get("tags") or [], "notes": rec.get("notes") or "",
                        "links": sites, "counts": total,
                        "last_fetch": last_fetch.get(cid) or ""})
        out.sort(key=lambda r: (r["name"] or "").lower())
        return out

    def get_pmv_creator(self, creator_id):
        return self._pmv_creators().get(creator_id)

    def save_pmv_creator(self, payload):
        """Create or update a PMV creator. Links keep the order given (priority =
        source of truth first) and are deduped by site identity. Returns {id}."""
        payload = payload or {}
        name = (payload.get("name") or "").strip()
        if not name:
            return {"error": "Name is required — it becomes the filename prefix"}
        links, seen = [], set()
        for raw in payload.get("links") or []:
            link = self._pmv_clean_link(raw)
            if link is None:
                bad = raw.get("url", "?") if isinstance(raw, dict) else raw
                return {"error": f"Unrecognized link: {bad}"}
            key = pt.link_key(link) if (link.get("user_id") or link["platform"] not in ("iwara", "iwara_ai", "pmvhaven")) \
                else f"{link['platform']}_@{link['username'].lower()}"
            if key in seen:
                continue
            seen.add(key)
            links.append(link)
        state = self.load_state()
        pcs = self._pmv_creators(state)
        cid = payload.get("id") or self._gen_pmv_id()
        existing = pcs.get(cid) or {}
        pcs[cid] = {
            "id": cid,
            "name": name,
            "notes": (payload.get("notes") or "").strip(),
            "tags": self._pmv_tags(payload.get("tags")),
            "links": links,
            "created": existing.get("created") or pt.now_iso(),
        }
        self.save_state({"pmv_creators": pcs, "last_pmv_creator": cid})
        return {"id": cid}

    def delete_pmv_creator(self, creator_id, delete_manifests=False):
        state = self.load_state()
        pcs = self._pmv_creators(state)
        if creator_id in pcs:
            pcs.pop(creator_id, None)
            lf = dict(state.get("pmv_last_fetch") or {})
            lf.pop(creator_id, None)
            self.save_state({"pmv_creators": pcs, "pmv_last_fetch": lf})
        if delete_manifests:
            shutil.rmtree(self._pmv_root(creator_id, state), ignore_errors=True)
        return {"status": "deleted"}

    def _pmv_link(self, rec, link_key):
        for link in (rec or {}).get("links") or []:
            if pt.link_key(link) == link_key:
                return link
        return None

    @staticmethod
    def _pmv_rows(rec, link, m, only=None):
        """Display rows for a manifest's items (all, or those passing `only`):
        the item plus its derived prefix / shifted / media flags. Shared by the
        creator checklist and the Latest view so both show identical prefixes."""
        code = pt.link_site_code(link)
        width = pt.number_width(m["items"])
        # Same-day uploads share a date, so their prefixes carry the day's
        # running count ('… - 2026.07.21 02 - ') to keep them in order. Counted
        # over every item, so a filtered view gets the same numbers.
        seqs = pt.date_seqs(m["items"])
        rows = []
        for it in m["items"].values():
            if only is not None and not only(it):
                continue
            row = dict(it)
            row["prefix"] = pt.format_prefix(rec.get("name") or "", code, it.get("number"), width,
                                             date=it.get("date") or "",
                                             date_seq=seqs.get(str(it.get("id"))))
            row["shifted"] = pt.is_shifted(it, m.get("numbering"))
            row["media_post"] = pt.is_media_post(it)
            rows.append(row)
        return rows

    def get_pmv_items(self, creator_id):
        """The full checklist for one creator: sites in priority order, each with
        its videos newest-first plus the derived prefix / shifted / media flags."""
        state = self.load_state()
        rec = self._pmv_creators(state).get(creator_id)
        if not rec:
            return {"error": "Creator not found"}
        root = self._pmv_root(creator_id, state)
        sites = []
        for link in rec.get("links") or []:
            key = pt.link_key(link)
            m = self._pmv_read_manifest(root, link)
            code = pt.link_site_code(link)
            width = pt.number_width(m["items"])
            rows = self._pmv_rows(rec, link, m)
            rows.sort(key=lambda r: -(r.get("number") or 0))
            sites.append({
                "link_key": key, "platform": link.get("platform"), "site_code": code,
                "username": link.get("username") or "", "display_name": link.get("display_name") or "",
                "url": link.get("url") or "", "numbering": m.get("numbering"), "width": width,
                "prefix_style": "date",
                "last_fetch": m.get("last_fetch") or "", "last_full_scan": m.get("last_full_scan") or "",
                "last_error": m.get("last_error") or "", "initial_complete": bool(m.get("initial_complete")),
                "counts": pt.counts(m), "items": rows,
            })
        return {"creator": rec, "sites": sites,
                "last_fetch": (state.get("pmv_last_fetch") or {}).get(creator_id) or "",
                "iwara_configured": bool((state.get("iwara_email") or "").strip()
                                         and state.get("iwara_password"))}

    def set_pmv_status(self, creator_id, link_key, item_id, status):
        return self.set_pmv_status_bulk(creator_id, link_key, [item_id], status)

    def set_pmv_status_bulk(self, creator_id, link_key, item_ids, status):
        """Mark videos ✓ downloaded / ✗ skipped / unreviewed. Marking ✓ records the
        current number so a later renumber (pawchive) can be flagged as shifted."""
        if status not in pt.STATUSES:
            return {"error": f"Bad status {status!r}"}
        state = self.load_state()
        rec = self._pmv_creators(state).get(creator_id)
        link = self._pmv_link(rec, link_key)
        if not link:
            return {"error": "Site link not found"}
        path = pt.manifest_path(self._pmv_root(creator_id, state), link_key)
        now = pt.now_iso()
        updated = 0
        try:
            with pt.manifest_lock(path):
                m = pt.load_manifest(path, link.get("platform"), link.get("user_id"))
                for vid in item_ids or []:
                    it = m["items"].get(str(vid))
                    if it is not None:
                        pt.set_status(it, status, now)
                        updated += 1
                if updated:
                    pt.save_manifest(path, m)
        except OSError as e:
            return {"error": f"Could not write the manifest: {e}"}
        return {"ok": True, "updated": updated}

    def ack_pmv_shift(self, creator_id, link_key, item_id):
        """Accept a ✓ post's new number (after renaming the file) so the shifted
        warning clears."""
        state = self.load_state()
        rec = self._pmv_creators(state).get(creator_id)
        link = self._pmv_link(rec, link_key)
        if not link:
            return {"error": "Site link not found"}
        path = pt.manifest_path(self._pmv_root(creator_id, state), link_key)
        with pt.manifest_lock(path):
            m = pt.load_manifest(path, link.get("platform"), link.get("user_id"))
            it = m["items"].get(str(item_id))
            if it is None:
                return {"error": "Video not found"}
            it["number_at_check"] = it.get("number")
            pt.save_manifest(path, m)
        return {"ok": True, "number": it.get("number")}

    def set_pmv_excluded_bulk(self, creator_id, link_key, item_ids, excluded=True):
        """pawchive only: take posts out of (or back into) the catalogue count —
        previews, polls, text updates are listed but hold no number. The site is
        renumbered immediately so the remaining numbers close up."""
        state = self.load_state()
        rec = self._pmv_creators(state).get(creator_id)
        link = self._pmv_link(rec, link_key)
        if not link:
            return {"error": "Site link not found"}
        path = pt.manifest_path(self._pmv_root(creator_id, state), link_key)
        updated = 0
        try:
            with pt.manifest_lock(path):
                m = pt.load_manifest(path, link.get("platform"), link.get("user_id"))
                if m.get("numbering") != pt.CHRONOLOGICAL:
                    return {"error": "Only pawchive / Twitter posts can be left out of the count — "
                                     "rule34video / iwara numbers are locked to the site's listing"}
                for vid in item_ids or []:
                    it = m["items"].get(str(vid))
                    if it is not None and bool(it.get("excluded")) != bool(excluded):
                        pt.set_excluded(it, excluded)
                        updated += 1
                if updated:
                    pt.renumber_chronological(m)
                    pt.save_manifest(path, m)
        except OSError as e:
            return {"error": f"Could not write the manifest: {e}"}
        return {"ok": True, "updated": updated}

    def renumber_pmv_site(self, creator_id, link_key):
        """Rebuild one locked site's catalogue chronologically (for a first scan
        that missed videos, e.g. iwara before logging in). ✓ videos whose number
        moves show as shifted until acknowledged. Returns {changed, shifted}."""
        state = self.load_state()
        rec = self._pmv_creators(state).get(creator_id)
        link = self._pmv_link(rec, link_key)
        if not link:
            return {"error": "Site link not found"}
        path = pt.manifest_path(self._pmv_root(creator_id, state), link_key)
        with pt.manifest_lock(path):
            m = pt.load_manifest(path, link.get("platform"), link.get("user_id"))
            if m.get("numbering") != pt.LOCKED:
                return {"error": "This site is renumbered by date on every fetch already"}
            if not m["items"]:
                return {"error": "Nothing to renumber yet"}
            res = pt.renumber_locked(m)
            pt.save_manifest(path, m)
        res["ok"] = True
        return res

    def start_pmv_fetch(self, creator_ids=None, mode="latest", link_key=None):
        """Fetch new listings for the given creators (None / [] = all). mode
        'latest' walks until it meets known videos; 'full' rescans a whole site
        (rule34video / iwara — pawchive is always a full walk). link_key limits
        the run to one site of one creator."""
        if self._pmv_busy():
            return {"error": "A PMV fetch is already running"}
        mode = "full" if mode == "full" else "latest"
        state = self.load_state()
        pcs = self._pmv_creators(state)
        ids = [c for c in (creator_ids or []) if c in pcs]
        if not creator_ids:
            ids = sorted(pcs, key=lambda c: (pcs[c].get("name") or "").lower())
        jobs = []
        for cid in ids:
            rec = pcs[cid]
            for link in rec.get("links") or []:
                if link_key and pt.link_key(link) != link_key:
                    continue
                jobs.append({"creator": rec, "link": link, "mode": mode})
        if not jobs:
            return {"error": "Nothing to fetch — add a creator with at least one site link"}
        self._pmv_cancel = threading.Event()
        self._pmv_runner = PmvRunner(
            manifest_root_for=lambda cid, _s=state: self._pmv_root(cid, _s),
            state=state,
            cancel=self._pmv_cancel,
            on_progress=lambda d: self._push_js("onPmvProgress", d),
            on_complete=self._on_pmv_complete,
        )
        self._pmv_thread = threading.Thread(target=self._pmv_runner.run, args=(jobs,), daemon=True)
        self._pmv_thread.start()
        return {"status": "started", "jobs": len(jobs), "creators": len(ids), "mode": mode}

    def _on_pmv_complete(self, result):
        try:
            changed = {}
            state = self.load_state()
            if result.get("iwara_token"):
                changed["iwara_token"] = result["iwara_token"]
            lf = dict(state.get("pmv_last_fetch") or {})
            now = pt.now_iso()
            touched = False
            for cid, pc in (result.get("per_creator") or {}).items():
                if pc.get("errors", 0) == 0 or pc.get("new", 0):
                    lf[cid] = now
                    touched = True
            if touched:
                changed["pmv_last_fetch"] = lf
            if changed:
                self.save_state(changed)
        except Exception:
            pass
        self._push_js("onPmvComplete", result)

    # ── PMV ▸ Latest: feed-driven check + unified inbox ────────────

    def _pmv_feed_state_path(self, state=None):
        return os.path.join(os.path.dirname(self._pmv_root("x", state)), "_feed_state.json")

    def start_pmv_check(self, mode="check", sweep_pawchive=False):
        """'check' — read the followed feeds, fetch only the links that changed
        (plus every link no feed covers). 'sweep' — fetch every link directly,
        ignoring feeds (pawchive only when sweep_pawchive: it's a full walk)."""
        if self._pmv_busy():
            return {"error": "A PMV fetch is already running"}
        mode = "sweep" if mode == "sweep" else "check"
        state = self.load_state()
        pcs = self._pmv_creators(state)
        if not pcs:
            return {"error": "No PMV creators yet"}
        self._pmv_cancel = threading.Event()
        cancel = self._pmv_cancel
        # One health record for the whole check: a site the feed phase finds
        # down is skipped by the runner instead of retried link by link.
        health = SiteHealth()
        self._pmv_runner = PmvRunner(
            manifest_root_for=lambda cid, _s=state: self._pmv_root(cid, _s),
            state=state, cancel=cancel,
            on_progress=lambda d: self._push_js("onPmvProgress", d),
            on_complete=lambda r: None, health=health)
        runner = self._pmv_runner

        def work():
            res = {"check": None, "cancelled": False, "errors": [], "total_new": 0}
            try:
                sources, paw_fetch = pmvf.make_sources(state, should_cancel=cancel.is_set)
                check = pmvc.PmvCheck(
                    creators=pcs, manifest_root_for=lambda cid: self._pmv_root(cid, state),
                    state_path=self._pmv_feed_state_path(state), sources=sources,
                    pawchive_fetch=paw_fetch, run_jobs=runner.run, cancel=cancel,
                    on_progress=lambda d: self._push_js("onPmvProgress", d),
                    mode=mode, sweep_pawchive=bool(sweep_pawchive), health=health)
                summary = check.run()
                rr = summary.pop("runner", None) or {}
                res.update({k: v for k, v in rr.items() if k in (
                    "errors", "total_new", "per_creator", "needs_cf_auth",
                    "iwara_auth_failed", "iwara_message", "iwara_token", "twitter_auth")})
                res["sites_down"] = health.down()
                res["cancelled"] = bool(summary.get("cancelled") or rr.get("cancelled"))
                res["check"] = summary
                auth = getattr(sources.get("iwara"), "auth", None)
                if auth is not None and auth.user_token_changed and not res.get("iwara_token"):
                    res["iwara_token"] = auth.user_token
            except Exception as e:
                res["errors"] = list(res.get("errors") or []) + [
                    {"creator_id": "", "link_key": "", "message": f"Check failed: {e.__class__.__name__}: {e}"}]
            self._on_pmv_complete(res)

        self._pmv_thread = threading.Thread(target=work, daemon=True)
        self._pmv_thread.start()
        return {"status": "started", "mode": mode}

    def _pmv_cached_manifest(self, root, link):
        """Display read with an in-memory cache keyed by (mtime, size): the
        Latest view reads every manifest, mostly unchanged, from the NAS."""
        path = pt.manifest_path(root, pt.link_key(link))
        try:
            stt = os.stat(path)
            sig = (stt.st_mtime_ns, stt.st_size)
        except OSError:
            sig = None
        cache = self.__dict__.setdefault("_pmv_mcache", {})
        hit = cache.get(path)
        if sig is not None and hit and hit[0] == sig:
            return hit[1]
        m = self._pmv_read_manifest(root, link)
        if sig is not None and not (m.get("last_error") or "").endswith("try again in a moment"):
            cache[path] = (sig, m)
        return m

    def get_pmv_latest(self):
        """Every new (unreviewed, found after a creator's first scan, not gone /
        excluded) video across all PMV creators, plus the feed check status, the
        pending feed videos and followed-but-untracked uploaders."""
        state = self.load_state()
        pcs = self._pmv_creators(state)
        fs = pmvc.load_state(self._pmv_feed_state_path(state))
        last_check = fs.get("last_check") or ""
        rows, tracked, keys = [], set(), {}

        def is_new(it):
            return (it.get("status") == "unreviewed" and not it.get("initial")
                    and not it.get("gone") and not it.get("excluded"))

        for cid, rec in pcs.items():
            root = self._pmv_root(cid, state)
            for link in rec.get("links") or []:
                key = pt.link_key(link)
                keys[key] = (cid, rec, link)
                for ident in (link.get("user_id"), link.get("username")):
                    if ident:
                        tracked.add(pmvc.uploader_key(link.get("platform"), str(ident)))
                m = self._pmv_cached_manifest(root, link)
                for row in self._pmv_rows(rec, link, m, only=is_new):
                    row.update({"creator_id": cid, "creator_name": rec.get("name") or cid,
                                "link_key": key, "platform": link.get("platform"),
                                "site_code": pt.link_site_code(link),
                                "numbering": m.get("numbering"),
                                "just_in": bool(last_check and (row.get("first_seen") or "") >= last_check)})
                    rows.append(row)
        rows.sort(key=lambda r: (r.get("date") or r.get("first_seen") or "", r.get("first_seen") or ""),
                  reverse=True)
        dismissed = set(fs["dismissed"])
        untracked = [dict(v, key=k) for k, v in fs["untracked"].items()
                     if k not in tracked and k not in dismissed]
        untracked.sort(key=lambda u: u.get("last_seen") or "", reverse=True)
        pending = []
        for k, v in fs["pending"].items():
            p = dict(v, key=k)
            hit = keys.get(p.get("link_key"))
            if hit:
                p["creator_id"], p["creator_name"] = hit[0], hit[1].get("name") or hit[0]
                p["site_code"] = pt.link_site_code(hit[2])
            pending.append(p)
        return {"items": rows, "pending": pending, "untracked": untracked,
                "since": fs.get("since") or "", "last_check": last_check,
                "last_sweep": fs.get("last_sweep") or "", "last_result": fs.get("last_result") or {},
                "running": self._pmv_busy(), "accounts": self.pmv_accounts_status()}

    def set_pmv_status_multi(self, entries, status):
        """✓/✗ across creators from the Latest view: [{creator_id, link_key,
        item_id}], grouped so each manifest is written once, under its lock."""
        groups = {}
        for e in entries or []:
            groups.setdefault((e.get("creator_id"), e.get("link_key")), []).append(e.get("item_id"))
        updated, errors = 0, []
        for (cid, key), ids in groups.items():
            r = self.set_pmv_status_bulk(cid, key, ids, status)
            if r.get("error"):
                errors.append(r["error"])
            else:
                updated += r.get("updated", 0)
        return {"ok": not errors, "updated": updated, "errors": errors}

    def _pmv_feed_state_edit(self, fn):
        if self._pmv_busy():
            return {"error": "Wait for the running check to finish"}
        path = self._pmv_feed_state_path()
        with pt.manifest_lock(path):
            st = pmvc.load_state(path)
            fn(st)
            pmvc.save_state(path, st)
        return {"ok": True}

    def dismiss_pmv_untracked(self, key):
        """Hide a followed-but-untracked uploader from Latest (and stop recording it)."""
        def fn(st):
            if key not in st["dismissed"]:
                st["dismissed"].append(key)
            st["untracked"].pop(key, None)
        return self._pmv_feed_state_edit(fn)

    def dismiss_pmv_pending(self, key):
        """Stop waiting for a feed video that never shows up in its listing."""
        return self._pmv_feed_state_edit(lambda st: st["pending"].pop(key, None))

    def cancel_pmv_fetch(self):
        self._pmv_cancel.set()
        if self._pmv_runner:
            self._pmv_runner.cancel()
        return {"status": "cancelling"}

    def pmv_fetch_status(self):
        return {"running": self._pmv_busy()}

    def iwara_login_status(self):
        state = self.load_state()
        configured = bool((state.get("iwara_email") or "").strip() and state.get("iwara_password"))
        token = state.get("iwara_token") or ""
        exp = iw.jwt_exp(token)
        return {
            "configured": configured,
            "token_valid": iw.token_valid(token),
            "expires": datetime.fromtimestamp(exp, tz=timezone.utc).isoformat(timespec="minutes") if exp else "",
        }

    def iwara_test_login(self):
        """Try the saved iwara credentials now; on success stores the user token."""
        state = self.load_state()
        email = (state.get("iwara_email") or "").strip()
        password = state.get("iwara_password") or ""
        if not (email and password):
            return {"ok": False, "message": "Enter an email and password first"}
        try:
            auth = iw.IwaraAuth(iw.make_session(), email, password,
                                user_token=state.get("iwara_token") or None)
            tok = auth.access_token(force_refresh=True)
        except Exception as e:
            return {"ok": False, "message": f"{e.__class__.__name__}: {e}"}
        if tok:
            if auth.user_token_changed:
                self.save_state({"iwara_token": auth.user_token})
            return {"ok": True, "message": "Logged in"}
        return {"ok": False, "message": auth.message or "Login failed"}

    # ── JS bridge helper ───────────────────────────────────────────

    def _push_js(self, func_name, data):
        if self._window:
            try:
                js_data = json.dumps(data)
                self._window.evaluate_js(f"window.{func_name}({js_data})")
            except Exception:
                pass
