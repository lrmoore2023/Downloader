"""Download engine for pawchive.st.

Mirrors CoomerfansRunner's public contract (run/cancel/is_running + the
downloaded/skipped/error counters) so backend.creator_runner can drive it the
same way. Differences from coomerfans:

  * pawchive has a JSON API, so the crawl paginates the listing endpoint (which
    already carries full post detail) instead of scraping HTML — one request per
    50 posts, with a per-post detail fallback when the listing omits it.
  * media URLs are content-addressed (no signing / no expiry), so there is no
    URL-refresh dance — downloads are a straight resumable stream.
  * on-site media are named after the file's OWN name, e.g.
    "2026.05.12 - Patreon - Label stream night X teaser.mp4".
  * external links found in a post body/embed are handled: single *direct* files
    (catbox etc.) are auto-downloaded and verified; everything else (mega, gdrive,
    gofile, reference pages) plus any direct file that fails is written to the
    per-creator manifest (PawchiveLinks) for manual download — nothing is dropped.

Curation rule (see memory curation-deletion-workflow): 'latest' skips whole posts
already in the archive (never resurrects deletions). Posts pawchive hasn't imported
yet (preview_state 'pending') serve no files, so the crawl builds no media jobs for
them in ANY mode — they're re-checked cheaply from the listing each run and download
once pawchive imports them (state → 'scraped'). 'latest' also runs the error-recovery
pass afterward so a file that errored on a mostly-downloaded post is picked up once
pawchive imports it — that pass touches only failure-store entries, never archived
files. 'full' re-downloads
missing files by design; 'redownload_year' ("Download Year") downloads a single
year, skipping anything already present (it never re-downloads or overwrites).
In 'latest' mode new files (including recovered stragglers) are staged into
<dest>/_latest/ for review rather than written straight into the year folders.
"""

import json
import os
import shutil
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from urllib.parse import unquote, urlsplit

from backend import pawchive_extract

from backend.pawchive_scraper import (
    make_session, parse_creator_url, iter_posts, fetch_json,
    parse_post, fetch_creator_name, build_filename, add_index_suffix,
    target_path, site_code, _kind_and_ext, to_mirror, post_url, API, MIRROR_BASE,
    is_cloudflare_challenge,
    # HTTP-backend-agnostic exception classes (curl_cffi or requests) — the runner
    # MUST catch these, not requests.*, or every try/except silently stops catching.
    HTTPError, ConnectionError, Timeout, RequestException,
)
from backend.pawchive_archive import Archive, entry_key, ext_entry_key
from backend.pawchive_links import PawchiveLinks
from backend.rate_limit import AdaptiveThrottle
from backend.download_errors import FailureStore
# Reuse the proven low-level helpers verbatim.
from backend.coomerfans_runner import (
    expected_total, ffprobe_ok, _TRANSIENT_READ_STATUSES,
)
from backend.coomerfans_scraper import norm_year_range, year_scan_decision


def _url_basename(url):
    path = urlsplit(url).path
    return unquote(path.rsplit("/", 1)[-1]) or "file"


# Keep the whole destination path under Windows' classic MAX_PATH (260). We budget
# a bit less and reserve headroom for the '.part' suffix and any '_n' collision
# suffix, so archive names (which append the post title) get truncated in time.
_WIN_PATH_LIMIT = 255
_NAME_RESERVE = 12
# Video/archive files are the heavy transfers; capping how many run at once keeps
# the CDN from 429'ing while images keep flowing at full concurrency.
_LARGE_KINDS = ("video", "archive")
# Flush the external-links manifest to disk every N crawled posts so the UI panel
# fills in during the crawl rather than only when it finishes.
_MANIFEST_FLUSH_EVERY = 20
# "Fetch Latest" stages its new downloads into this sibling of the year folders
# (<artist>/_latest/<year>/ + <artist>/_latest/Images/<year>/) instead of writing
# straight into the library, so the user can review/sort new material and drag it
# into place. Named with a leading underscore so it sorts to the top and reads as
# temporary; file_scanner ignores it (it only reads top-level \d{4} and Images/\d{4}).
LATEST_DIRNAME = "_latest"
# With "sort extracted files into the year folders" turned off, an unpacked archive
# lands in this sibling instead (<artist>/_extracted/<year>/ + _extracted/Images/<year>/
# + _extracted/<year>/<archive>/ for leftovers), so what came out of a zip/rar is
# obvious at a glance and can be dragged into place or deleted. Once unpacked there
# the archive counts as handled: sorting or deleting its contents never re-fetches it.
EXTRACTED_DIRNAME = "_extracted"
# Password-protected archives can't be unpacked, whatever the creator's setting:
# they are moved, whole, into <artist>/_extracted/Password Protected/ to be opened
# by hand — never left among (or unpacked into) the real year folders.
PASSWORD_DIRNAME = "Password Protected"


# The AIMD pacer now lives in backend.rate_limit so the coomerfans bot-guard
# path can share it. Aliased to keep this module's existing call sites intact.
_AdaptiveThrottle = AdaptiveThrottle


# A subset of response headers worth capturing when diagnosing rate limits.
_RL_HEADERS = ("retry-after", "x-ratelimit-limit", "x-ratelimit-remaining",
               "x-ratelimit-reset", "cf-ray", "server", "content-type",
               "content-length")


class _Diag:
    """Append-only JSONL recorder for diagnosing throughput / 429 rate limiting.
    One file per run (truncated at start); each event is a JSON line with a
    seconds-since-start timestamp. Cheap and thread-safe; a no-op if disabled."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._fh = None
        self.start = time.time()
        self.counts = Counter()
        if path:
            try:
                self._fh = open(path, "w", encoding="utf-8")
            except OSError:
                self._fh = None

    @property
    def enabled(self):
        return self._fh is not None

    def bump(self, event):
        """Increment a counter without writing a line (for high-frequency events)."""
        self.counts[event] += 1

    def log(self, event, **fields):
        self.counts[event] += 1
        if not self._fh:
            return
        rec = {"t": round(time.time() - self.start, 3), "event": event}
        rec.update(fields)
        try:
            line = json.dumps(rec, ensure_ascii=False, default=str)
        except Exception:
            return
        with self._lock:
            try:
                self._fh.write(line + "\n")
                self._fh.flush()
            except Exception:
                pass

    @staticmethod
    def rl_headers(resp):
        try:
            h = resp.headers if resp is not None else {}
            return {k: h.get(k) for k in _RL_HEADERS if h.get(k) is not None}
        except Exception:
            return {}

    def close(self):
        with self._lock:
            if self._fh:
                try:
                    self._fh.close()
                except Exception:
                    pass
                self._fh = None


# Diagnostics land next to the app (local disk, not the NAS), overwritten per run.
_DIAG_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pawchive_diag.jsonl")


class PawchiveRunner:
    def __init__(self, workers=6, connect_timeout=30, read_timeout=60,
                 chunk_size=1 << 20, max_download_attempts=10, large_workers=1,
                 extract=True, extract_into_library=True):
        # read_timeout is the max IDLE gap between received bytes (not total
        # transfer time), so 60s is ample for healthy streams (measured: sub-second
        # gaps even on multi-GB videos). Keeping it tight means a stream that truly
        # stalls (origin wedged mid-transfer) is detected in ~1 min and RESUMES from
        # its .part, instead of tying up a worker for the old 300s per stall.
        # pawchive's file CDN bandwidth-caps EACH connection to ~1 MB/s, so aggregate
        # throughput scales almost linearly with parallel connections (measured: K=1
        # 1.2 MB/s, K=6 10 MB/s, K=10 14 MB/s). The catch: those connections must be
        # INDEPENDENT — each download worker gets its OWN session (its own curl handle
        # + connection), just like separate browser tabs. Sharing one session across
        # threads is what triggered the DDoS-Guard 403 blocks; independent sessions
        # scale cleanly with ~0 blocks. See _dl_session / _download_all.
        self.workers = max(1, min(10, int(workers)))
        # Kept for API compatibility; the download pool is now unified (all files run
        # in one pool of `workers`, each worker with its own session), so big files
        # get the full concurrency benefit instead of a tiny separate pool.
        self.large_workers = max(1, int(large_workers))
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.chunk_size = chunk_size
        self.max_download_attempts = max_download_attempts
        # Per-worker download sessions (thread-local): one independent connection per
        # worker thread. self._session is used only for the single-threaded API crawl.
        self._tls = threading.local()
        self._dl_sessions = []            # every worker session, for cleanup
        self._dl_sessions_lock = threading.Lock()
        self._cookies_path = None
        # Per-creator fetch prefs (overwritten by run(); all-on by default).
        self._include_images = True
        self._include_videos = True
        self._grab_direct = True
        # UA the embedded browser used to earn a Cloudflare cf_clearance cookie; pinned
        # on every session so the replayed cookie validates (see make_session).
        self._user_agent = None
        # Set True when a request hits Cloudflare's "Just a moment…" challenge — the
        # signal for the UI to prompt a one-click "Reconnect pawchive" (a JS challenge
        # can't be retried away). Reset per run.
        self._needs_cf_auth = False
        # API pacer only: the crawl is ~1 request/page and rate-limits gently. File
        # downloads no longer use a global throttle/cooldown — each worker backs off
        # and RESUMES on its own (the CDN is flaky and breaks mid-transfer even in a
        # browser), so one stalled connection never freezes the others.
        self._api_throttle = _AdaptiveThrottle(0.3, floor=0.25, ceil=5.0)
        self._file_throttle = _AdaptiveThrottle(0.05, floor=0.02, ceil=2.0,
                                                recover=0.9)

        # Global DDoS-Guard cooldown gate, shared by the API and file hosts (the
        # block is per-IP across the whole domain). On a 429 the whole pool goes
        # silent, with the quiet period escalating on repeated strikes so the
        # block actually clears instead of being reset by continued retries.
        self._cd_lock = threading.Lock()
        self._cooldown_until = 0.0   # monotonic; no requests may go out before this
        self._dg_strikes = 0         # consecutive throttle events (escalation level)
        self._dg_last = 0.0          # monotonic time of the last strike
        self._succ_since = 0         # clean responses since the last strike

        self.downloaded_count = 0
        self.skipped_count = 0
        self.error_count = 0

        self._running = False
        # Mirror failover: default to .st; flip to .pw only if .st proves entirely
        # unreachable (connection-level failures, not 429s), probing the mirror once.
        self._use_mirror = False
        self._mirror_checked = False
        self._cancel_event = threading.Event()
        self._count_lock = threading.Lock()
        self._fname_lock = threading.Lock()
        self._ext_lock = threading.Lock()
        self._claimed = set()
        self._ext_results = {}      # post_id -> {url: state dict}
        # Diagnostics (throughput + 429 rate limiting).
        self._diag = _Diag(None)
        self._active = 0            # concurrent file downloads in flight
        self._active_max = 0
        self._active_lock = threading.Lock()

        # Auto-extract downloaded archives (zip/rar/…) into the library, one at a
        # time in a dedicated single worker so it never blocks the download pool.
        self._extract_enabled = bool(extract)
        # False -> unpack into <root>/_extracted/ rather than the real year folders.
        self._extract_into_library = bool(extract_into_library)
        self._extract_pool = None
        self._extract_futures = []
        self._extract_lock = threading.Lock()
        self._extracted_count = 0

        # Per-file skip: entry keys the user asked to abandon mid-run (see request_skip).
        self._skip_ids = set()
        self._skip_lock = threading.Lock()

        # Entries recorded as failures during THIS run (progress-gated give-up). The
        # end-of-run supplemental error recovery skips these — a file that just
        # 504'd returns the same content-addressed URL, so re-attempting it in the
        # same run only re-stalls (30s each, sequentially). Prior-run failures are
        # still retried there (a re-upload may have changed their URL).
        self._failed_this_run = set()

        # Entries the user checked off ("dismissed") in the errors panel — loaded once
        # per run from the FailureStore. A dismissed error means "I've dealt with this,
        # don't chase it again": we skip re-fetching it entirely (the crawl would
        # otherwise re-probe it every run), so it never wastes attempts or re-surfaces.
        # Reversible from the panel (restore/undo un-dismisses it).
        self._dismissed_ids = set()
        # Every entry already in the FailureStore (any state), loaded once per run.
        # The crawl uses this so it only LOGS a not-imported post as a new error the
        # first time — an already-tracked (shown) one isn't duplicated and a checked-off
        # (dismissed) one is never re-added (the user already grabbed it elsewhere).
        self._known_failure_entries = set()
        # Post ids the crawl actually VISITED this run (not skipped as already-seen).
        # The end-of-run recovery pass uses this so it only re-fetches a deferred entry
        # for a post the crawl SKIPPED (a seen post's newly-imported file) — the crawl
        # already handles every post it visited, so recovery needn't re-fetch those.
        self._crawled_post_ids = set()

        self._on_progress = None
        self._archive = None
        self._links = None
        self._errors = None       # FailureStore (persistent per-link failure record)
        self._session = None
        self._destination = None
        self._roots = []          # every root an existing file may be in (see run)
        self._write_root = None   # where NEW files are written (== _destination, or
                                  # <dest>/_latest in 'latest' mode); existence/skip
                                  # checks still consult _destination (the real library)
        self._service = None
        self._mode = "full"
        self._error_entries = None   # set per-run for a targeted 'errors' recheck

    # ── public contract ──────────────────────────────────────
    @property
    def is_running(self):
        return self._running

    def cancel(self):
        self._cancel_event.set()

    def _cancelled(self):
        return self._cancel_event.is_set()

    def request_skip(self, entry):
        """Abandon a single in-flight download (by its archive entry key) without
        cancelling the run. The download loop polls this at the same points it polls
        cancel, so the worker aborts promptly and frees up for the next file."""
        if not entry:
            return
        with self._skip_lock:
            self._skip_ids.add(entry)

    def _skip_requested(self, entry):
        with self._skip_lock:
            return entry in self._skip_ids

    def _is_dismissed(self, entry):
        """True if the user checked this entry off in the errors panel (loaded once
        per run). Such entries are neither re-fetched nor re-surfaced."""
        return entry in self._dismissed_ids

    # ── DDoS-Guard cooldown gate ─────────────────────────────
    # Strikes within this window escalate the quiet period; a single cooldown
    # never exceeds the cap. Escalation matters because DDoS-Guard ignores its own
    # 10s retry-after once an IP is flagged — only a long enough silence clears it.
    _COOLDOWN_WINDOW = 90       # seconds; strikes within this window compound
    _COOLDOWN_MAX = 90          # seconds; cap on a single quiet period (a browser-
                                # class client that honors retry-after:10 shouldn't
                                # need the old 180s bot-penalty silences)
    _SUCC_TO_DECAY = 4          # clean responses that step the escalation back down

    # Progress-gated give-up (see _run_download). A file that receives ZERO new
    # bytes for this many consecutive attempts is unservable right now — a
    # persistent 504 (origin gateway-times-out after ~30s), an HTML error page, or
    # a dead connection — NOT merely large. At ~30s per 504 attempt that's ~2.5 min
    # before we stop, record it as a (retryable) error, and free the worker so the
    # pool can drain. A file that IS advancing (any bytes land) resets the counter
    # and keeps retrying/resuming unbounded, so large downloads are never abandoned.
    _MAX_NOPROGRESS_ATTEMPTS = 5
    # Fallback cap for a job still marked preview_state 'pending' that somehow reaches
    # the network (the crawl normally drops pending posts; only an error-recovery job
    # for a post that regressed to pending could). Such a file 404s, so give up after a
    # single no-progress attempt (re-flag 'not_imported') instead of the patient 5x.
    _PENDING_NOPROGRESS_ATTEMPTS = 1

    def _await_cooldown(self):
        """Block until any active global DDoS-Guard cooldown expires. Called by
        every worker (API and file) right before a request, so the whole pool goes
        silent together — that silence is what lets the block clear."""
        while not self._cancelled():
            with self._cd_lock:
                remaining = self._cooldown_until - time.monotonic()
            if remaining <= 0:
                return
            self._sleep_cancellable(min(remaining, 1.0))

    def _register_throttle(self, retry_after):
        """Record a DDoS-Guard 429 and open/extend the global quiet period. The
        quiet escalates with consecutive strikes (10 → 20 → 40 → 80 → cap) so a
        persistent block eventually gets a long enough silence to reset. Returns
        (quiet_seconds, strike_count) for logging."""
        with self._cd_lock:
            now = time.monotonic()
            if now - self._dg_last <= self._COOLDOWN_WINDOW:
                self._dg_strikes += 1
            else:
                self._dg_strikes = 1
            self._dg_last = now
            self._succ_since = 0
            base = max(int(retry_after or 0), 5)
            quiet = min(self._COOLDOWN_MAX, base * (2 ** (self._dg_strikes - 1)))
            self._cooldown_until = max(self._cooldown_until, now + quiet)
            return quiet, self._dg_strikes

    def _register_success(self):
        """A clean response — decay the escalation so we don't stay backed off
        forever once the block has cleared."""
        with self._cd_lock:
            if not self._dg_strikes:
                return
            self._succ_since += 1
            if self._succ_since >= self._SUCC_TO_DECAY:
                self._dg_strikes -= 1
                self._succ_since = 0

    def run(self, creator_url, destination, mode, archive_path, links_path,
            on_progress, on_complete, on_error, cookies_path=None, year=None,
            errors_path=None, error_entries=None, user_agent=None,
            year_range=None, include_images=True, include_videos=True,
            collect_links=True, latest_root=None, also_roots=()):
        """`destination` is the library root this link's files belong in — the
        creator folder, or a site subfolder of it (see backend.site_layout).
        `latest_root` overrides where 'latest' stages new files (default
        <destination>/_latest); `also_roots` are other roots an already-downloaded
        file may sit in (the main folders, the site folder, their _latest copies),
        consulted before anything is fetched."""
        self.downloaded_count = self.skipped_count = self.error_count = 0
        # Per-creator what-to-fetch switches. 'videos' covers every non-image
        # media kind (video + archive packs). Direct external links are FILE
        # downloads, so auto-grabs follow the media switches: with both off the
        # run downloads nothing and only tracks links in the manifest.
        self._include_images = bool(include_images)
        self._include_videos = bool(include_videos)
        self._grab_direct = self._include_images or self._include_videos
        if not collect_links:
            links_path = None
        # Targeted 'errors' run: only re-attempt these recorded failures (a specific
        # post / file / year the user asked to recheck). None = every recorded error.
        self._error_entries = set(error_entries) if error_entries else None
        self._cancel_event.clear()
        with self._skip_lock:
            self._skip_ids.clear()
        self._failed_this_run.clear()
        self._dismissed_ids = set()
        self._known_failure_entries = set()
        self._crawled_post_ids = set()
        self._claimed.clear()
        self._ext_results = {}
        self._use_mirror = False
        self._mirror_checked = False
        self._cooldown_until = 0.0
        self._dg_strikes = 0
        self._dg_last = 0.0
        self._succ_since = 0
        self._active = 0
        self._active_max = 0
        self._cookies_path = cookies_path
        self._user_agent = user_agent or None
        self._needs_cf_auth = False
        # Inclusive (lo, hi) year bounds, or None for "all years". A single-year
        # 'Download Year' run collapses to (y, y); 'Fetch Latest' with a saved/one-off
        # range supplies real bounds; 'full' has none. See _crawl.
        self._year_range = norm_year_range(year, year_range)
        self._diag = _Diag(_DIAG_PATH)
        self._running = True
        self._on_progress = on_progress
        self._destination = destination
        self._mode = mode
        # 'latest' stages new files into <dest>/_latest so they can be reviewed and
        # sorted before landing in the real year folders. Existence/skip checks below
        # still look at _destination, so items already filed in the library aren't
        # re-staged; the archive marks staged posts 'seen' so they aren't re-fetched.
        self._set_roots(destination, mode, latest_root, also_roots)
        if self._write_root != self._destination and self._grab_direct:
            staged = (os.path.join(LATEST_DIRNAME, os.path.basename(os.path.normpath(latest_root)))
                      if latest_root and os.path.basename(os.path.normpath(latest_root)) != LATEST_DIRNAME
                      else LATEST_DIRNAME)
            self._info(f"Fetch Latest: new files staged in {staged}\\ — "
                       "move them into your year folders when ready.")
        if not self._grab_direct:
            self._info("Track-only creator: no files will be downloaded — "
                       "collecting post links only.")
        if self._diag.enabled:
            self._info(f"diagnostics → {_DIAG_PATH}")

        try:
            creator = parse_creator_url(creator_url)
            if not creator:
                on_error({"type": "error", "message": "Invalid pawchive creator URL"})
                on_complete(self._stats(cancelled=False))
                return
            self._service = creator["service"]
            self._user_id = creator["user_id"]
            self._session = make_session(cookies_path=cookies_path,
                                         user_agent=self._user_agent)
            # Pick a working host up front so a down/hung pawchive.st doesn't make
            # every request eat a timeout before failing over.
            self._check_primary_or_failover()
            self._archive = Archive(archive_path) if archive_path else None
            self._errors = FailureStore(errors_path) if errors_path else None
            if self._errors:
                # One pass: remember every recorded entry (so pending posts aren't
                # re-logged) and which are checked off (so they're never re-fetched).
                try:
                    allf = self._errors.list_failures(state=None)
                    self._known_failure_entries = {f["entry"] for f in allf if f.get("entry")}
                    self._dismissed_ids = {f["entry"] for f in allf
                                           if f.get("entry") and f.get("state") == "dismissed"}
                except Exception:
                    self._known_failure_entries = set()
                    self._dismissed_ids = set()
            self._links = PawchiveLinks(links_path) if links_path else None
            if self._links:
                # Batch manifest writes: mutate in memory during the crawl and
                # flush once, instead of hammering the NAS once per post.
                self._links.autosave = False

            # Name lookup via the failover-aware path (short timeout + mirror
            # rewrite) so it can't hang the run's start on a dead primary.
            prof = self._request_with_retry(
                lambda u: fetch_json(self._session, u, timeout=self._API_TIMEOUT),
                f"{API}/{self._service}/user/{self._user_id}/profile",
                "profile", attempts=3) or {}
            name = prof.get("name") if isinstance(prof, dict) else ""
            if name:
                self._info(f"Creator: {name} ({site_code(self._service)})")

            if self._extract_enabled:
                self._extract_pool = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="pawextract")

            # "Redownload Errors": re-attempt only this creator's recorded failures
            # (fresh post fetch → fresh URL), instead of crawling the whole listing.
            # self._error_entries (when set) narrows it to a specific post/file/year.
            if mode == "errors":
                self._recover_errors(entries=self._error_entries)
                self._finish(on_complete)
                return

            media_jobs, ext_jobs, posts = self._crawl(self._year_range)
            if self._cancelled():
                self._info("Cancelled during crawl.")
                self._finish(on_complete)
                return

            self._info(f"{len(media_jobs)} media item(s) + {len(ext_jobs)} direct "
                       f"external file(s) to fetch ({self.skipped_count} already present).")
            self._download_all(media_jobs + ext_jobs)
            # Let any queued extractions finish before reconciling (reconcile checks
            # files on disk, and extraction moves/deletes them).
            self._drain_extractions()
            # A track-only run downloads nothing: there is no disk state to
            # reconcile against (and possibly no destination folder at all).
            if not self._cancelled() and self._grab_direct:
                self._reconcile(media_jobs)
            self._finalize_manifest(posts)

            # Every crawl mode also retries recorded errors afterward:
            #  * full / redownload_year: the crawl already re-fetched anything still
            #    listed, so this only hits leftovers whose content-addressed URL
            #    changed on a re-upload (a fresh per-post fetch resolves those).
            #  * latest: the crawl skips whole posts already in the archive, so a
            #    post that downloaded most files but errored on one is NOT re-crawled.
            #    This pass re-attempts that straggler (and any not-yet-imported file)
            #    from the failure store WITHOUT re-downloading the rest of the post —
            #    picking up files pawchive has imported since. It touches only failure-
            #    store entries (never archived files), so deletions are never resurrected.
            if (mode in ("full", "redownload_year", "latest")
                    and not self._cancelled() and self._grab_direct):
                self._recover_errors(crawl_fallback=False)

            self._finish(on_complete)
        except Exception as e:
            on_error({"type": "error", "message": f"Fatal: {e}"})
            self._finish(on_complete)
        finally:
            self._shutdown_extract_pool()
            self._close_dl_sessions()
            self._emit_diag_summary()
            self._diag.close()
            if self._archive:
                self._archive.close()
            if self._errors:
                self._errors.close()
            self._running = False

    def _emit_diag_summary(self):
        """Roll the run's diagnostics into one summary line (also to the UI log)."""
        c = self._diag.counts
        elapsed = round(time.time() - self._diag.start, 1)
        summary = {
            "elapsed_s": elapsed,
            "api_reqs": c.get("api_req", 0), "api_429": c.get("api_429", 0),
            "api_conn_err": c.get("api_conn_err", 0),
            "file_reqs": c.get("file_req", 0), "file_blocks": c.get("file_block", 0),
            "downloads_done": c.get("dl_end_ok", 0),
            "downloads_failed": c.get("dl_end_fail", 0),
            "max_concurrency": self._active_max, "used_mirror": self._use_mirror,
        }
        self._diag.log("summary", **summary)
        self._info(
            "diag: "
            f"api {summary['api_reqs']} reqs / {summary['api_429']} 429s, "
            f"file {summary['file_reqs']} reqs / {summary['file_blocks']} blocks, "
            f"{summary['downloads_done']} ok / {summary['downloads_failed']} failed, "
            f"peak {summary['max_concurrency']} concurrent, {elapsed}s")

    # ── crawl + build jobs ───────────────────────────────────
    def _kind_included(self, kind):
        """Whether the creator's fetch prefs include this media kind ('videos'
        covers every non-image kind: video + archive packs)."""
        return self._include_images if kind == "image" else self._include_videos

    def _crawl(self, year_range=None):
        self._info("Crawling creator posts...")

        def on_page(page, n):
            self._info(f"Page {page}: {n} post(s)")

        media_jobs, ext_jobs, posts = [], [], {}
        tracked_posts = []   # (post_id, dt) crawled but fully excluded by fetch prefs
        rng = year_range
        posts_since_flush = 0
        pending_skipped = 0   # posts pawchive hasn't imported yet (no files to fetch)
        pending_logged = 0    # of those, how many are NEWLY logged as errors this run
        deferred_posts = 0    # posts with a path-less/'deferred' attachment (bytes not
                              # imported yet) — otherwise 'scraped', so easy to miss
        deferred_logged = 0   # of those, how many deferred files were NEWLY logged

        for raw in iter_posts(self._session, self._service, self._user_id,
                              on_page=on_page, should_cancel=self._cancelled,
                              fetch=self._fetch_json):
            if self._cancelled():
                break
            post = parse_post(raw)
            # Year-scoped download ('Download Year' single year, or 'Fetch Latest'
            # over a saved/one-off year range): the listing is strictly newest->oldest
            # by published date, so once we drop below the range's LOWER bound we can
            # STOP paginating — older pages can't contain an in-range post. Posts newer
            # than the range are skipped but we keep paging down toward it. Checked
            # before any detail fetch so out-of-range posts cost nothing. (An undated
            # post is skipped by year_in_range — it can't be placed in a bounded range.)
            if rng is not None:
                pdt = post["dt"]
                decision = year_scan_decision(pdt.year if pdt else None, rng)
                if decision == "stop":
                    break                       # past the range; no older pages needed
                if decision == "skip":
                    continue
            # Un-imported listing entries (detail_fetched=False) usually still
            # carry their media inline, so only spend an extra per-post API request
            # when the listing gave us NO media for such a post. This cuts the crawl
            # from ~1 request/post to ~1 request/page for imported creators — the
            # ~1300-request crawls were what tripped DDoS-Guard. Trade-off: posts
            # skipped here don't get their body scanned for external links.
            if not post["detail_fetched"] and not post["media"]:
                full = self._read_post(post["post_id"])
                if full is not None:
                    post = parse_post(full)
            # A post pawchive hasn't imported yet (preview_state 'pending') has NO
            # servable on-site files — every file URL 404s. Separately, an otherwise
            # 'scraped' post can still carry individual path-less ('deferred')
            # attachments whose bytes pawchive hasn't fetched yet (parse_post surfaces
            # these as deferred_media). Both are "nothing to download yet, but must be
            # tracked": we log them (metadata only, no file probe) so they're visible
            # and re-checked cheaply from the listing each run, and picked up the moment
            # pawchive imports them. NB: has_full=False is NOT the signal — a 'scraped'
            # post serves its imported files even with has_full False.
            is_pending = post.get("preview_state") == "pending"
            has_deferred = bool(post.get("deferred_media"))
            # 'latest' skips whole posts already downloaded (a top-up over a prior run)
            # — UNLESS the post still has un-imported files to watch (pending, or a
            # deferred attachment). Without this guard a partially-downloaded post is
            # marked 'seen' and skipped forever, so its deferred file would never be
            # logged or picked up once it lands.
            if (self._mode == "latest" and self._archive
                    and self._archive.post_seen(post["post_id"])
                    and not is_pending and not has_deferred):
                continue
            self._crawled_post_ids.add(post["post_id"])

            posts[post["post_id"]] = post
            if is_pending:
                pending_skipped += 1
                pending_logged += self._note_pending(post)
            # Log any deferred attachments (independent of pending — a scraped post can
            # have both fully-imported files that download below AND deferred ones).
            if has_deferred:
                deferred_posts += 1
                deferred_logged += self._note_deferred(post)
            # Images get a page-order ordinal ('01 - ') only when a post has >1 of
            # them; videos always use standard naming (they carry real names and
            # live in a separate folder). image_no counts images as we go so the
            # ordinal reflects position among the post's images, in page order.
            # Fetch prefs may exclude kinds: entry keys keep the ALL-media index
            # (stable across pref changes), but ordinals count included images
            # only, so filenames stay dense.
            image_count = sum(1 for m in post["media"]
                              if m["kind"] == "image" and self._include_images)
            ord_width = max(2, len(str(image_count)))
            image_no = 0
            jobs_before = len(media_jobs)
            for idx, m in enumerate(post["media"], 1) if not is_pending else ():
                if not self._kind_included(m["kind"]):
                    continue
                ordinal = None
                if m["kind"] == "image":
                    image_no += 1
                    if image_count > 1:
                        ordinal = image_no
                media_jobs.append({
                    "jobkind": "media",
                    "post_id": post["post_id"],
                    "index": idx,
                    "entry": entry_key(post["post_id"], idx),
                    "media_kind": m["kind"],
                    "url": m["url"],
                    "name": m["name"],
                    "dt": post["dt"],
                    "ordinal": ordinal,
                    "ord_width": ord_width,
                    "include_time": False,   # set below once all posts are known
                    "post_title": post.get("title", ""),   # used for archive names
                    # Availability signal for the download retry policy (see
                    # _run_download): 'scraped'/unknown → patient retry; only an
                    # explicit 'pending' fast-fails. Pending posts don't reach here.
                    "preview_state": post.get("preview_state", ""),
                })
            # A post whose every media item was excluded by the fetch prefs is
            # fully handled once its links are recorded — remember it so a marker
            # row (written after the crawl) makes future 'latest' runs skip it.
            # Pending/deferred posts stay unmarked: they must be revisited until
            # pawchive imports them. Posts with no media at all are re-scanned
            # each run, exactly as today.
            if (post["media"] and len(media_jobs) == jobs_before
                    and not is_pending and not has_deferred):
                tracked_posts.append((post["post_id"], post["dt"]))
            ei = 0
            skipped_states = {}
            for l in post["external_links"]:
                if l["kind"] == "direct":
                    ei += 1   # advance for every direct link so entry keys stay stable
                    # A links-only creator downloads nothing: leave direct files
                    # in the manifest as 'skipped' so the panel surfaces them for
                    # a manual grab instead of auto-fetching them to disk.
                    if not self._grab_direct:
                        skipped_states[l["url"]] = {"status": "skipped"}
                        continue
                    # Skip a link the user checked off in the URL tab — never re-grab it
                    # (same rule as a dismissed error). Unchecked links stay up for grabs.
                    if self._links and self._links.is_resolved(post["post_id"], l["url"], post.get("service")):
                        continue
                    ext_jobs.append({
                        "jobkind": "ext",
                        "post_id": post["post_id"],
                        "index": ei,
                        "entry": ext_entry_key(post["post_id"], ei),
                        "url": l["url"],
                        "dt": post["dt"],
                    })
            # Record the post's text + all links now (direct ones start pending;
            # _finalize_manifest upgrades them to grabbed/failed after downloads).
            # Flush every _MANIFEST_FLUSH_EVERY posts so the "Links needing
            # attention" panel fills in progressively during a long crawl instead
            # of only appearing once the whole crawl finishes.
            if self._links:
                self._links.upsert_post(post, skipped_states)
                posts_since_flush += 1
                if posts_since_flush >= _MANIFEST_FLUSH_EVERY:
                    posts_since_flush = 0
                    self._save_links()

        # Add the ' HH.MM' token to an image's name only when its day holds >1
        # post containing images, so same-day sets stay grouped in the flat
        # images/<year>/ folder instead of interleaving. Counted across this crawl.
        img_posts_per_day = Counter(
            post["dt"].date()
            for post in posts.values()
            if post["dt"] and any(m["kind"] == "image" for m in post["media"])
        )
        for job in media_jobs:
            if (job["media_kind"] == "image" and job["dt"]
                    and img_posts_per_day[job["dt"].date()] > 1):
                job["include_time"] = True

        if pending_skipped and self._grab_direct:
            newly = (f"{pending_logged} newly logged in errors"
                     if pending_logged else "already tracked / checked off")
            self._info(f"{pending_skipped} post(s) not imported by pawchive yet "
                       f"({newly}; no files fetched) — auto-downloads once pawchive imports them.")
        if deferred_posts and self._grab_direct:
            newly = (f"{deferred_logged} newly logged in errors"
                     if deferred_logged else "already tracked / checked off")
            self._info(f"{deferred_posts} post(s) with file(s) pawchive hasn't imported "
                       f"yet ({newly}; no bytes to fetch) — auto-downloads once they land.")

        # One NAS write for the whole crawl (autosave is off during the loop).
        self._save_links()

        # Mark fully-excluded posts 'seen' (a synthetic per-post marker row) so
        # the next 'latest' run skips them — their links are recorded above and
        # there is nothing to download under the current fetch prefs. Only after
        # an UNcancelled crawl: an interrupted crawl must stay revisitable.
        # Entry keys don't collide with real media entries, so re-enabling a
        # media kind + 'Download Everything' still fetches the files later.
        if tracked_posts and self._archive and not self._cancelled():
            for pid, pdt in tracked_posts:
                year = f"{pdt:%Y}" if pdt else "unknown"
                self._archive.record(f"pawchive_{pid}_tracked", pid, None,
                                     "tracked", year)
            self._info(f"{len(tracked_posts)} post(s) tracked without downloading "
                       "(links recorded; excluded by this creator's fetch settings).")
        return media_jobs, ext_jobs, posts

    def _url(self, url):
        """The request URL to actually use. pawchive.st and .pw are equal mirrors of
        the same backend (.st redirects to .pw), so there is no host to fail over to
        — we always use the URL as-is (base already targets .pw)."""
        return url

    def _check_primary_or_failover(self):
        """Fast startup reachability probe. Just a courtesy log if the host doesn't
        answer — there's no separate mirror to switch to (see _url)."""
        try:
            self._session.get(f"{API}/", timeout=(6, 8))
        except RequestException:
            self._info("pawchive isn't responding yet — will retry per request")

    def _failover_to_mirror(self):
        """No-op. Retained so existing call sites need no change. .st and .pw are the
        same backend now, so 'failing over' just meant hammering the same host under
        a worse pace — a connection blip is handled by normal retry/backoff instead.
        Always returns False so callers fall through to their backoff path."""
        return False

    # JSON API calls should answer fast; a short read timeout means a dead/hung
    # pawchive.st is detected in ~20s (then we fail over to .pw) instead of stalling
    # on the default 60s per attempt.
    _API_TIMEOUT = (12, 20)

    def _fetch_json(self, session, url):
        """Resilient listing fetch: transient server errors back off & retry so a
        blip never truncates pagination (which would silently lose later pages)."""
        return self._request_with_retry(
            lambda u: fetch_json(session, u, timeout=self._API_TIMEOUT),
            url, f"listing {url}", attempts=10)

    def _read_post(self, post_id):
        url = f"{API}/{self._service}/user/{self._user_id}/post/{post_id}"
        return self._request_with_retry(
            lambda u: fetch_json(self._session, u, timeout=self._API_TIMEOUT),
            url, f"post {post_id}", attempts=6)

    @staticmethod
    def _retry_after(resp, default):
        """Seconds to wait from a Retry-After header, else `default` (clamped)."""
        try:
            ra = (resp.headers.get("Retry-After") or "").strip() if resp is not None else ""
            if ra.isdigit():
                return max(1, min(int(ra), 300))
        except Exception:
            pass
        return default

    @staticmethod
    def _is_ddos_guard(resp):
        """True if the response was served by DDoS-Guard (its block/limit pages)."""
        try:
            return (resp.headers.get("server") or "").lower() == "ddos-guard"
        except Exception:
            return False

    def _is_rate_block(self, resp):
        """A rate-limit / block response that must be RETRIED, not treated as a
        permanent 'gone': an explicit 429, a DDoS-Guard block page served as 403/503,
        or any 5xx server overload (all transient under sustained load)."""
        sc = resp.status_code
        if sc == 429 or sc >= 500:
            return True
        if sc == 403 and self._is_ddos_guard(resp):
            return True
        return False

    def _request_with_retry(self, call, url, what, attempts, backoff=3):
        b = backoff
        for attempt in range(1, attempts + 1):
            if self._cancelled():
                return None
            self._api_throttle.wait(self._cancelled)
            self._await_cooldown()   # respect a global DDoS-Guard quiet period
            if self._cancelled():
                return None
            target = self._url(url)
            self._diag.log("api_req", host=urlsplit(target).netloc, what=what,
                           attempt=attempt, interval=round(self._api_throttle.interval, 3))
            try:
                result = call(target)
                self._api_throttle.on_success()   # clean → probe a bit faster
                self._register_success()
                return result
            except HTTPError as e:
                resp = getattr(e, "response", None)
                status = getattr(resp, "status_code", None)
                # Cloudflare's "Just a moment…" JS challenge — pawchive's API is now
                # behind it. A plain retry can't clear a JS challenge (only a browser
                # solving it can), so flag it for a one-click "Reconnect pawchive" and
                # stop this crawl instead of silently reporting "not retriable".
                if is_cloudflare_challenge(resp):
                    self._needs_cf_auth = True
                    self._diag.log("cf_challenge", host=urlsplit(target).netloc,
                                   what=what, attempt=attempt, status=status)
                    self._error(
                        f"{what}: HTTP {status} — pawchive is behind a Cloudflare "
                        "check. Open Settings → Pawchive and click "
                        "“Connect / Reconnect”, then run this again.")
                    return None
                # A DDoS-Guard block page (403/503) is transient — retry it like a
                # rate limit rather than giving up as 'not retriable'.
                dg_block = status in (403, 503) and self._is_ddos_guard(resp)
                if status not in _TRANSIENT_READ_STATUSES and not dg_block:
                    self._error(f"{what}: HTTP {status} (not retriable)")
                    return None
                wait_s = self._retry_after(resp, b)
                if status == 429 or dg_block:
                    self._api_throttle.on_throttled(wait_s)   # back the whole pool off
                    quiet, strikes = self._register_throttle(wait_s)
                    self._diag.log("api_429", host=urlsplit(target).netloc, what=what,
                                   attempt=attempt, retry_after=wait_s, quiet=quiet,
                                   strikes=strikes,
                                   interval=round(self._api_throttle.interval, 3),
                                   mirror=self._use_mirror,
                                   headers=self._diag.rl_headers(resp))
                err = f"HTTP {status}"
            except (ConnectionError, Timeout) as e:
                self._diag.log("api_conn_err", host=urlsplit(target).netloc,
                               what=what, attempt=attempt, err=e.__class__.__name__)
                # Host unreachable or not responding — .st and .pw are the same
                # backend now, so there's nothing to fail over to; back off and retry
                # the same host. (_failover_to_mirror is a no-op returning False.)
                if self._failover_to_mirror():
                    continue
                err = e.__class__.__name__
                wait_s = b
            except RequestException as e:
                err = e.__class__.__name__
                wait_s = b
            if attempt < attempts:
                self._info(f"{what}: {err}; retry {attempt}/{attempts} in {wait_s}s")
                self._sleep_cancellable(wait_s)
                b = min(b * 2, 120)
            else:
                self._info(f"{what}: {err}; gave up after {attempts} attempt(s)")
        return None

    # ── download ─────────────────────────────────────────────
    def _job_is_large(self, job):
        """Heavy transfer (video/archive) that belongs in the capped pool. Media
        jobs carry media_kind; ext jobs are classified from their URL."""
        mk = job.get("media_kind")
        if mk:
            return mk in _LARGE_KINDS
        kind, _ = _kind_and_ext(_url_basename(job["url"]))
        return kind in _LARGE_KINDS

    def _download_all(self, jobs):
        """One unified pool: every worker handles any file (image/video/archive) using
        its OWN session, so the CDN's per-connection bandwidth cap is beaten by running
        `workers` independent connections in parallel.

        Jobs are ordered small-first (images before videos/archives) so quick files
        never wait in the queue behind a burst of multi-GB packs. (A single very large
        file that lands last is handled by the per-file skip, not by ordering.)"""
        ordered = sorted(jobs, key=self._job_is_large)   # False(small) sorts before True
        with ThreadPoolExecutor(max_workers=self.workers,
                                thread_name_prefix="pawdl") as ex:
            futures = [ex.submit(self._process_job, j) for j in ordered]
            for _ in as_completed(futures):
                pass

    def _dl_session(self):
        """The calling worker thread's own download session (lazily created). Each
        worker gets an INDEPENDENT connection — the key to scaling past the CDN's
        per-connection bandwidth cap without tripping DDoS-Guard's shared-session
        blocks. The single-threaded API crawl keeps using self._session."""
        s = getattr(self._tls, "session", None)
        if s is None:
            s = make_session(cookies_path=self._cookies_path,
                             user_agent=self._user_agent,
                             proxies=self._proxy_dict())
            self._tls.session = s
            with self._dl_sessions_lock:
                self._dl_sessions.append(s)
        return s

    def _reset_dl_session(self):
        """Drop the calling worker's session after a connection error so its next
        attempt opens a fresh connection instead of reusing a poisoned one."""
        s = getattr(self._tls, "session", None)
        if s is None:
            return
        self._tls.session = None
        with self._dl_sessions_lock:
            if s in self._dl_sessions:
                self._dl_sessions.remove(s)
        try:
            s.close()
        except Exception:
            pass

    def _proxy_dict(self):
        """Proxy config for sessions (Phase 2 hook; None until wired)."""
        proxy = getattr(self, "_proxy", None)
        return {"http": proxy, "https": proxy} if proxy else None

    def _close_dl_sessions(self):
        with self._dl_sessions_lock:
            sessions, self._dl_sessions = self._dl_sessions, []
        for s in sessions:
            try:
                s.close()
            except Exception:
                pass

    def _process_job(self, job):
        if self._cancelled():
            return
        try:
            if job["jobkind"] == "media":
                self._process_media(job)
            else:
                self._process_ext(job)
        except Exception as e:
            self._bump("error")
            self._error(f"job failed ({job.get('url')}): {e}")

    def _set_roots(self, destination, mode, latest_root=None, also_roots=()):
        """Set the library, write and lookup roots for a run (see run())."""
        self._destination = destination
        # A site subfolder stages under the creator's one _latest/ (_latest/
        # Subscribestar/…), mirroring the library, so the caller passes it.
        self._write_root = ((latest_root or os.path.join(destination, LATEST_DIRNAME))
                            if mode == "latest" else destination)
        # Every root a file may already be in: where it is written, the library,
        # then the caller's extras (deduped, cheapest hit first).
        self._roots = []
        for r in (self._write_root, self._destination, *(also_roots or ())):
            if r and os.path.normcase(r) not in map(os.path.normcase, self._roots):
                self._roots.append(r)

    def _find_on_disk(self, kind, dt, filename):
        """Path of an already-downloaded file, or None. Checks the staging root AND
        the real library (they're the same path outside 'latest' mode): a file we
        just staged into _latest, one the user has since moved into the library, or
        one from a prior non-staged run all count as present — so it is neither
        re-downloaded nor duplicated. A site with its own subfolder also checks
        the main folders (and vice versa), so files moved between them by hand
        still count."""
        for root in self._roots or (self._write_root, self._destination):
            if not root:
                continue
            p = target_path(root, kind, dt, filename)
            if os.path.isfile(p):
                return p
        return None

    def _process_media(self, job):
        entry = job["entry"]
        is_archive = job["media_kind"] == "archive"
        # A file the user skipped on a prior run — never re-download it.
        if self._archive and self._archive.is_skipped(entry):
            self._bump("skip")
            return
        # A file whose error the user checked off — don't re-fetch it (and don't
        # re-surface it). Same intent as a skip, but driven by the errors panel.
        if self._is_dismissed(entry):
            self._bump("skip")
            return
        recorded = self._archive.get_filename(entry) if self._archive else None
        # An archive we already unpacked (its .zip/.rar was deleted on success):
        # skip it while its contents are on disk. Contents that are gone are
        # re-fetched like any other file missing from disk. When that can't be
        # told up front, download it anyway and let extraction check against
        # what's actually inside before placing anything.
        if is_archive and self._archive and self._archive.is_extracted(entry):
            present = self._extracted_present(job, recorded)
            if present:
                self._bump("skip")
                return
            if present is None:
                job["verify_extracted"] = True
            else:
                self._info(f"{recorded}: unpacked before, but its contents are no "
                           f"longer on disk — downloading it again")
        if recorded:
            found = self._find_on_disk(job["media_kind"], job["dt"], recorded)
            if found:
                # Archive on disk but not yet extracted (feature enabled after a prior
                # download, or a previous extraction failed) → extract it now.
                if is_archive and self._extract_enabled:
                    self._enqueue_extraction(found, job, entry)
                self._bump("skip")   # already downloaded — never re-fetch
                return
            # In the archive but gone from disk -> re-fetch to the same name, into
            # the staging root (== library outside 'latest' mode).
            prev = target_path(self._write_root, job["media_kind"], job["dt"], recorded)
            self._download_stream(job["url"], prev, entry, job, recorded,
                                  job["media_kind"] == "video")
            return
        # Archives carry the post title so a zip/rar reveals which post it's from.
        post_title = job.get("post_title") if job["media_kind"] == "archive" else None
        # If the correctly-named file is already on disk (e.g. a prior download
        # whose archive was cleared, or files copied in) adopt it: record it and
        # skip, instead of downloading a duplicate. Claim it so a same-named item
        # in this same run still gets a '_n' suffix (real collision).
        natural = self._natural_name(
            job["dt"], job["media_kind"], job["name"],
            ordinal=job.get("ordinal"), ord_width=job.get("ord_width", 2),
            include_time=job.get("include_time", False), post_title=post_title)
        natural_write = target_path(self._write_root, job["media_kind"], job["dt"], natural)
        with self._fname_lock:
            # Adopt only a file NOT claimed by this run (a same-run claim is a real
            # collision that must get a '_n' suffix, not be adopted). Claim the staging
            # path so a later same-named item this run still collides correctly.
            if natural_write not in self._claimed and self._find_on_disk(
                    job["media_kind"], job["dt"], natural):
                self._claimed.add(natural_write)
                self._bump("skip")
                self._record(entry, job, natural, job["media_kind"])
                return
        # Every media job that reaches here is from a 'scraped'/available post — the
        # crawl already drops 'pending' posts (whose files 404), so we just download.
        # (Availability is per-POST via preview_state, verified against real posts:
        # 'scraped' serves its files even when has_full is False, e.g. a post whose
        # extra .zip attachments are still pending but whose videos are imported;
        # 'pending' serves nothing. has_full is unreliable and no longer consulted.)
        dest_path, filename = self._assign_path(
            job["dt"], job["media_kind"], job["name"],
            ordinal=job.get("ordinal"), ord_width=job.get("ord_width", 2),
            include_time=job.get("include_time", False), post_title=post_title)
        self._download_stream(job["url"], dest_path, entry, job, filename,
                              job["media_kind"] == "video")

    def _process_ext(self, job):
        """Auto-grab a single direct external file; record its outcome so the
        manifest can surface any failure for manual download."""
        entry = job["entry"]
        if self._archive and self._archive.is_skipped(entry):
            self._bump("skip")
            return
        name = _url_basename(job["url"])
        kind, _ext = _kind_and_ext(name)

        recorded = self._archive.get_filename(entry) if self._archive else None
        if recorded:
            if self._find_on_disk(kind, job["dt"], recorded):
                self._bump("skip")
                self._set_ext_state(job, "grabbed", filename=recorded)
                return

        dest_path, filename = self._assign_path(job["dt"], kind, name)
        ok = self._download_stream(job["url"], dest_path, entry, job, filename,
                                   kind == "video", bounded=True)
        if ok:
            self._set_ext_state(job, "grabbed", filename=filename)
        elif not self._cancelled():
            self._set_ext_state(job, "failed",
                                note=f"auto-download failed; intended name: {filename}")

    def _set_ext_state(self, job, status, filename=None, note=None):
        st = {"status": status}
        if filename:
            st["filename"] = filename
        if note:
            st["note"] = note
        with self._ext_lock:
            self._ext_results.setdefault(job["post_id"], {})[job["url"]] = st

    def _natural_name(self, dt, media_kind, original_name, ordinal=None,
                      ord_width=2, include_time=False, post_title=None, root=None):
        """The un-suffixed '<date> - SITE - <name>' filename a media item would get
        (before any '_n' collision suffix). Used both to place new files and to
        recognise an already-downloaded file on disk."""
        max_len = None
        if post_title:
            # Measure against _write_root — the file lands there, so that's the path
            # length the Windows limit actually applies to.
            folder = os.path.dirname(
                target_path(root or self._write_root, media_kind, dt, "_"))
            max_len = max(40, _WIN_PATH_LIMIT - len(folder) - 1 - _NAME_RESERVE)
        return build_filename(dt, self._service, original_name, ordinal=ordinal,
                              width=ord_width, include_time=include_time,
                              post_title=post_title, max_len=max_len)

    def _assign_path(self, dt, media_kind, original_name, ordinal=None,
                     ord_width=2, include_time=False, post_title=None, root=None):
        """Collision-free '<date> - SITE - <name>' path; '_n' before the ext on
        clash so nothing is ever overwritten. ordinal/include_time add the
        page-order decoration for multi-image posts, and post_title adds the post
        name to archives — truncated (title only) to keep the full path within the
        Windows limit (see build_filename).

        `root` places the file somewhere other than _write_root (the _extracted/
        review folder). The name must then also be free in _write_root's matching
        year folder, so dragging the file into place never collides."""
        root = root or self._write_root
        base = self._natural_name(dt, media_kind, original_name, ordinal=ordinal,
                                  ord_width=ord_width, include_time=include_time,
                                  post_title=post_title, root=root)

        def free(name):
            path = target_path(root, media_kind, dt, name)
            if path in self._claimed or os.path.isfile(path):
                return None
            if root != self._write_root and os.path.isfile(
                    target_path(self._write_root, media_kind, dt, name)):
                return None
            return path

        with self._fname_lock:
            cand, n = base, 0
            while True:
                path = free(cand)
                if path:
                    self._claimed.add(path)
                    return path, cand
                n += 1
                cand = add_index_suffix(base, n)

    def _active_inc(self):
        with self._active_lock:
            self._active += 1
            if self._active > self._active_max:
                self._active_max = self._active

    def _active_dec(self):
        with self._active_lock:
            self._active -= 1

    def _download_stream(self, url, dest_path, entry, job, filename, is_video,
                         bounded=False):
        """Diagnostics wrapper around the streaming loop: tracks concurrency and
        (on success, via _finalize) per-file throughput."""
        kind = job.get("media_kind") or ("video" if is_video else "image")
        job["_dl_t0"] = time.monotonic()
        self._active_inc()
        self._diag.log("dl_start", file=filename, kind=kind,
                       active=self._active, mirror=self._use_mirror)
        self._dl_event("dl_start", entry, filename)   # UI active-downloads panel
        ok = False
        try:
            ok = self._run_download(url, dest_path, entry, job, filename,
                                    is_video, bounded)
            return ok
        finally:
            self._active_dec()
            if ok:
                # A prior run may have recorded this as a failure — it's on disk now.
                self._clear_failure(entry)
            else:
                fail = job.get("_dl_fail") or {}
                # A user "skip": abandon the partial and remember it so future runs
                # never re-fetch it. (Done here, after the stream/file handles closed.)
                if fail.get("reason") == "skipped":
                    self._discard(dest_path + ".part")
                    self._mark_skipped(job, entry, filename)
                else:
                    # Cancels aren't real failures; everything else (http_gone,
                    # bounded_cap, terminal error page) is a durable failure worth
                    # remembering so "Redownload Errors" can retry it later.
                    if fail.get("reason") != "cancelled":
                        self._record_failure(entry, job, filename, kind, url, fail)
                self._diag.log("dl_end_fail", file=filename, kind=kind,
                               secs=round(time.monotonic() - job["_dl_t0"], 2),
                               reason=fail.get("reason"), status=fail.get("status"),
                               attempt=fail.get("attempt"), mirror=self._use_mirror)
            self._dl_event("dl_stop", entry)   # remove the row from the UI panel

    def _dl_event(self, kind, entry, filename=None):
        """Push an active-download start/stop event to the UI (keyed by entry id) so
        the frontend can show a live list with a per-file Skip button."""
        if not self._on_progress:
            return
        msg = {"type": kind, "id": entry}
        if filename is not None:
            msg["message"] = filename
        self._on_progress(msg)

    def _mark_skipped(self, job, entry, filename):
        """Record a user-skipped download so future runs never re-fetch it."""
        if self._archive:
            year = f"{job['dt']:%Y}" if job.get("dt") else "unknown"
            kind = job.get("media_kind") or "file"
            try:
                self._archive.set_skipped(entry, job.get("post_id"), filename, kind, year)
            except Exception:
                pass
        self._bump("skip")
        self._info(f"Skipped (won't re-download): {filename}")

    def _fail(self, job, reason, status=None, attempt=None):
        """Record *why* a download gave up so dl_end_fail logs it instead of failing
        blind. Always returns False, for use as `return self._fail(...)`."""
        job["_dl_fail"] = {"reason": reason, "status": status, "attempt": attempt}
        return False

    def _record_failure(self, entry, job, filename, kind, url, fail):
        """Persist a durable failure so it survives the run (diag is overwritten) and
        the UI can offer a redownload + the direct URL / post page for manual grab.

        On-site media only — external direct links (catbox etc.) already surface via
        the '_pawchive_links.json' manifest / 'Links needing attention' panel, so we
        don't double-track them here."""
        if not self._errors or job.get("jobkind") == "ext":
            return
        # Remember it failed this run so end-of-run recovery doesn't re-stall on it
        # (same content-addressed URL → same 504 within the run).
        self._failed_this_run.add(entry)
        pid = job.get("post_id")
        page = post_url(self._service, self._user_id, pid) if pid else None
        try:
            self._errors.record_failure(
                entry, platform="pawchive", service=self._service,
                user_id=self._user_id, post_id=pid, filename=filename, url=url,
                page_url=page, media_kind=kind, status=fail.get("status"),
                reason=fail.get("reason"))
        except Exception:
            pass

    def _clear_failure(self, entry):
        if not self._errors:
            return
        try:
            self._errors.clear_failure(entry)
        except Exception:
            pass

    def _note_pending(self, post):
        """Log a not-yet-imported post in the errors panel (metadata only — NO file
        probe), so the user can see it and either check it off or leave it to be picked
        up automatically. Records one entry per media item, but ONLY the FIRST time we
        see it: an already-tracked entry isn't duplicated and a checked-off (dismissed)
        one is never re-added (the user grabbed it elsewhere). Availability is judged
        from the listing's preview_state on each crawl — when the post flips to
        'scraped' it downloads via the normal path and _clear_failure removes this
        record — so we never re-attempt the file while it's absent."""
        if not self._errors or not self._grab_direct:
            return 0
        logged = 0
        for idx, m in enumerate(post["media"], 1):
            if not self._kind_included(m["kind"]):
                continue   # excluded by fetch prefs — not ours to watch
            entry = entry_key(post["post_id"], idx)
            if entry in self._known_failure_entries:
                continue   # already shown, or checked off — don't touch it
            title = post.get("title") if m["kind"] == "archive" else None
            filename = self._natural_name(post["dt"], m["kind"], m["name"],
                                          post_title=title)
            job = {"jobkind": "media", "post_id": post["post_id"],
                   "dt": post["dt"], "media_kind": m["kind"]}
            self._record_failure(entry, job, filename, m["kind"], m["url"],
                                 {"reason": "not_imported", "status": None})
            self._known_failure_entries.add(entry)
            logged += 1
        return logged

    def _note_deferred(self, post):
        """Log a post's path-less/'deferred' attachments in the errors panel (metadata
        only — there's no URL to probe yet). Same contract as _note_pending: one entry
        per deferred file, logged ONLY the first time (an already-tracked or checked-off
        entry is left alone), and auto-cleared once the file downloads.

        Entry-key alignment is what makes the auto-clear work: deferred attachments sit
        AFTER the post's imported files in source order (verified: pawchive never
        interleaves a pathed attachment after a deferred one), so a deferred file gets
        the media index it WILL occupy once imported — len(media)+j. When pawchive
        fills in its path it becomes media[len(media)+j-1], the crawl builds a normal
        job under the SAME entry key, downloads it, and _clear_failure drops this row."""
        if not self._errors or not self._grab_direct:
            return 0
        base = len(post["media"])   # deferred slots trail the imported ones
        logged = 0
        for j, m in enumerate(post.get("deferred_media") or [], 1):
            if not self._kind_included(m["kind"]):
                continue   # excluded by fetch prefs — not ours to watch
            entry = entry_key(post["post_id"], base + j)
            if entry in self._known_failure_entries:
                continue   # already shown, or checked off — don't touch it
            title = post.get("title") if m["kind"] == "archive" else None
            filename = self._natural_name(post["dt"], m["kind"], m["name"],
                                          post_title=title)
            job = {"jobkind": "media", "post_id": post["post_id"],
                   "dt": post["dt"], "media_kind": m["kind"]}
            # No URL yet (the file has no path) — recovery matches it by index once
            # pawchive imports it. reason 'deferred' distinguishes it from a pending
            # whole-post so the recovery pass can treat the two differently.
            self._record_failure(entry, job, filename, m["kind"], None,
                                 {"reason": "deferred", "status": None})
            self._known_failure_entries.add(entry)
            logged += 1
        return logged

    def _run_download(self, url, dest_path, entry, job, filename, is_video,
                      bounded=False):
        """Stream to <dest>.part with HTTP Range resume + size/ffprobe verify,
        then atomically finalize. Retries transient/network errors with backoff;
        `bounded` caps attempts (used for external files, which shouldn't hang a
        run) whereas on-site media retries up to max_download_attempts. Returns
        True on success, False on give-up/cancel."""
        # NB: the destination folder is created lazily, right before the first byte is
        # written (see below), NOT here — so a file that turns out to be 404/unservable
        # never leaves an empty year folder behind (e.g. in _latest).
        part = dest_path + ".part"
        attempt = 0
        # Short initial backoff: the CDN's connection blips (curl 18/28/35) clear
        # almost instantly and a resume from the .part costs nothing, so retry fast
        # rather than sitting idle. Still doubles toward the cap if a host stays down.
        backoff = 2
        cap = self.max_download_attempts
        job.pop("_dl_fail", None)   # clear any stale reason from a prior attempt
        # Progress tracking for the no-progress give-up (see _MAX_NOPROGRESS_ATTEMPTS).
        # prev_progress = largest .part size seen so far; noprogress = consecutive
        # attempts that added no bytes; last_block_status = the most recent block code
        # (recorded on give-up so the failure carries e.g. 504).
        prev_progress = os.path.getsize(part) if os.path.exists(part) else 0
        noprogress = 0
        last_block_status = None
        # Availability tunes the no-progress give-up. The reliable signal is the
        # post's preview_state ('scraped' → pawchive has the files; 'pending' → it
        # doesn't, URLs 404). The crawl already drops 'pending' posts, so a crawl job
        # is 'scraped'/unknown → patient (a present-but-slow/5xx file resumes up to
        # _MAX_NOPROGRESS_ATTEMPTS). Only a job still marked 'pending' (e.g. one built
        # by error-recovery for a post that regressed to pending) fast-fails after one
        # no-progress attempt. Unknown/empty state defaults to patient. NB: has_full is
        # deliberately NOT used here — a 'scraped' post serves its files even with
        # has_full False, so keying on has_full would wrongly fast-fail them.
        imported = job.get("preview_state", "") != "pending"
        noprogress_cap = (self._MAX_NOPROGRESS_ATTEMPTS if imported
                          else self._PENDING_NOPROGRESS_ATTEMPTS)

        while not self._cancelled():
            attempt += 1
            if self._skip_requested(entry):
                return self._fail(job, "skipped", attempt=attempt)
            if bounded and attempt > cap:
                # external files shouldn't hang a run indefinitely
                return self._fail(job, "bounded_cap", attempt=attempt)
            try:
                resume_pos = os.path.getsize(part) if os.path.exists(part) else 0
                # Give up on a file that can't advance a single byte: after the first
                # attempt, if the .part hasn't grown since the previous attempt, count
                # it as no-progress; once that reaches the cap the file is unservable
                # right now (persistent 504 / HTML error / dead stream), so stop and
                # let _download_stream record it as a retryable error. Any real bytes
                # (a downloading file of any size) reset the counter → never capped.
                if resume_pos > prev_progress:
                    prev_progress = resume_pos
                    noprogress = 0
                elif attempt > 1:
                    noprogress += 1
                    if noprogress >= noprogress_cap:
                        # Not-imported posts get 'not_imported' (pawchive hasn't
                        # scraped the full file yet — retried automatically on future
                        # runs once it lands); imported-but-unservable get the generic
                        # 'server_unavailable'. Both are recorded as retryable errors.
                        reason = "not_imported" if not imported else "server_unavailable"
                        return self._fail(job, reason, status=last_block_status,
                                          attempt=attempt)
                headers = {}
                open_mode = "wb"
                if resume_pos:
                    headers["Range"] = f"bytes={resume_pos}-"
                    open_mode = "ab"

                self._file_throttle.wait(self._cancelled)
                if self._cancelled():
                    return self._fail(job, "cancelled", attempt=attempt)
                self._diag.bump("file_req")
                target = self._url(url)
                # Each worker uses its OWN session (independent connection) — the key
                # to scaling past the CDN's per-connection bandwidth cap. closing()
                # not `with ... as r`: curl_cffi's Response has .close() but is NOT a
                # context manager (requests' is); closing() works for both.
                sess = self._dl_session()
                with closing(sess.get(
                    target, stream=True, headers=headers,
                    timeout=(self.connect_timeout, self.read_timeout),
                )) as r:
                    total = expected_total(r, resume_pos)

                    if self._is_rate_block(r):
                        # DDoS-Guard rate-limit/block (429, a 403/503 block page, or a
                        # 5xx overload) — NEVER a permanent 'gone'. Back THIS worker off
                        # briefly and retry (with resume); the other workers keep
                        # flowing. Independent per-worker sessions make blocks rare, so
                        # a per-connection backoff beats freezing the whole pool. If the
                        # block persists with no bytes ever landing, the no-progress cap
                        # (top of loop) eventually stops it so the pool can't hang.
                        last_block_status = r.status_code
                        wait_s = min(self._retry_after(r, backoff), 30)
                        self._diag.log("file_block", file=filename, kind=job.get("media_kind"),
                                       host=urlsplit(target).netloc, code=r.status_code,
                                       retry_after=wait_s, active=self._active,
                                       size=total, attempt=attempt,
                                       headers=self._diag.rl_headers(r))
                        self._sleep_cancellable(wait_s)
                        backoff = min(backoff * 2, 60)
                        continue

                    if r.status_code in (401, 403, 404, 410):
                        # A missing/forbidden file (e.g. a removed catbox link);
                        # DDoS-Guard 403/503 blocks were already handled above. On a
                        # not-yet-imported post this just means the full file hasn't
                        # been scraped — label it 'not_imported' (needs attention,
                        # auto-retried later) rather than a permanent 'gone'.
                        reason = "not_imported" if not imported else "http_gone"
                        self._error(f"file {'not imported yet' if not imported else 'gone'} "
                                    f"(HTTP {r.status_code}): {url}")
                        return self._fail(job, reason, status=r.status_code,
                                          attempt=attempt)

                    if r.status_code == 416:
                        if (resume_pos and total is not None and resume_pos == total
                                and os.path.exists(part)):
                            if self._finalize(part, dest_path, entry, job, filename,
                                              total, is_video):
                                return True
                            continue
                        self._discard(part)
                        continue

                    if resume_pos and r.status_code == 200:
                        resume_pos = 0
                        open_mode = "wb"

                    ctype = (r.headers.get("Content-Type") or "").lower()
                    if r.status_code == 200 and "text/html" in ctype:
                        # a landing/error page where a file was expected
                        if bounded and attempt >= cap:
                            self._error(f"expected a file, got HTML: {url}")
                            return self._fail(job, "expected_html", status=200,
                                              attempt=attempt)
                        self._sleep_cancellable(backoff)
                        backoff = min(backoff * 2, 120)
                        continue

                    r.raise_for_status()
                    # Create the destination folder only now that we have a real file
                    # response in hand — so unservable files leave no empty folders.
                    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
                    with open(part, open_mode) as f:
                        for chunk in r.iter_content(chunk_size=self.chunk_size):
                            if self._cancelled():
                                return self._fail(job, "cancelled", attempt=attempt)
                            if self._skip_requested(entry):
                                # abandon this file mid-stream; .part cleaned up + the
                                # skip remembered in _download_stream's finally.
                                return self._fail(job, "skipped", attempt=attempt)
                            if chunk:
                                f.write(chunk)

                size = os.path.getsize(part) if os.path.exists(part) else 0
                if total is not None and size < total:
                    self._info(f"Incomplete ({size}/{total}) for {filename}, resuming...")
                    self._sleep_cancellable(2)
                    continue
                if total is not None and size > total:
                    self._discard(part)
                    continue

                self._file_throttle.on_success()   # clean transfer → ease back up
                self._register_success()           # decay any DDoS-Guard escalation
                if self._finalize(part, dest_path, entry, job, filename,
                                  total if total is not None else size, is_video):
                    return True
                continue
            except (ConnectionError, Timeout) as e:
                if self._cancelled():
                    return self._fail(job, "cancelled", attempt=attempt)
                # Connection reset / read timeout mid-download — the CDN is flaky and
                # breaks streams even in a browser. Keep the .part and RESUME on the
                # next attempt (Range from resume_pos). Back off THIS worker only; the
                # others keep flowing. Drop this worker's session so the next attempt
                # gets a fresh connection instead of a possibly-poisoned one.
                self._fail(job, e.__class__.__name__, attempt=attempt)
                self._reset_dl_session()
                self._diag.log("file_neterr", file=filename, err=e.__class__.__name__,
                               attempt=attempt)
                self._info(f"Retry {attempt} for {filename}: {e.__class__.__name__} (resuming)")
                self._sleep_cancellable(backoff)
                backoff = min(backoff * 2, 60)
            except Exception as e:
                if self._cancelled():
                    return self._fail(job, "cancelled", attempt=attempt)
                self._fail(job, e.__class__.__name__, attempt=attempt)
                self._reset_dl_session()
                self._diag.log("file_neterr", file=filename, err=e.__class__.__name__,
                               attempt=attempt)
                self._info(f"Retry {attempt} for {filename}: {e} (resuming)")
                self._sleep_cancellable(backoff)
                backoff = min(backoff * 2, 60)

            if bounded and attempt >= cap:
                return self._fail(job, "bounded_cap", attempt=attempt)
        return self._fail(job, "cancelled", attempt=attempt)

    def _finalize(self, part, dest_path, entry, job, filename, expected_size, is_video):
        if is_video and not ffprobe_ok(part):
            self._discard(part)
            self._info(f"ffprobe validation failed for {filename}, re-downloading")
            return False
        os.replace(part, dest_path)
        self._bump("download")
        media_kind = job.get("media_kind") or ("video" if is_video else "image")
        self._record(entry, job, filename, media_kind, expected_size)
        # Per-file throughput — the key signal for "is the site slow or is it us".
        dur = round(time.monotonic() - job.get("_dl_t0", time.monotonic()), 2)
        self._diag.log("dl_end_ok", file=filename, kind=media_kind,
                       bytes=expected_size, secs=dur, active=self._active,
                       mbps=(round((expected_size or 0) / 1e6 / dur, 2) if dur > 0 else None),
                       mirror=self._use_mirror)
        self._progress_download(filename)
        # A freshly-downloaded archive: hand it to the background extractor (one at a
        # time) so its media is sorted into the library and the pack is unpacked.
        if media_kind == "archive":
            self._enqueue_extraction(dest_path, job, entry)
        return True

    # ── archive extraction ───────────────────────────────────
    def _enqueue_extraction(self, archive_path, job, entry):
        """Queue an archive for background extraction (single worker, one at a time).
        No-op if disabled or the pool isn't running."""
        if not self._extract_enabled or self._extract_pool is None:
            return
        try:
            fut = self._extract_pool.submit(self._extract_archive, archive_path, job, entry)
        except RuntimeError:
            return  # pool already shutting down
        with self._extract_lock:
            self._extract_futures.append(fut)

    def _drain_extractions(self):
        """Wait for all queued extractions to finish (called before reconcile)."""
        with self._extract_lock:
            futures = list(self._extract_futures)
        for fut in futures:
            try:
                fut.result()
            except Exception as e:
                self._info(f"extract worker error: {e}")

    def _shutdown_extract_pool(self):
        if self._extract_pool is not None:
            try:
                self._extract_pool.shutdown(wait=True)
            except Exception:
                pass
            self._extract_pool = None

    def _extract_archive(self, archive_path, job, entry):
        """Unpack a downloaded archive into the library: images → Images/<year>/ and
        videos → <year>/ (named '<date> - SITE - [subfolder - …] - name'), everything
        else preserved under <year>/<archive-stem>/. On full success the original
        archive is deleted and the entry marked extracted (idempotent re-runs)."""
        if self._cancelled() or not os.path.isfile(archive_path):
            return
        stem = os.path.splitext(os.path.basename(archive_path))[0]
        # Unpack alongside the archive (which itself was written under _write_root in
        # 'latest' mode), so extracted media stage together with everything else.
        tmp = os.path.join(self._write_root, ".pawchive_extract_tmp", uuid.uuid4().hex)
        # Where the contents go: the year folders themselves, or the _extracted/
        # review folder mirroring them (see EXTRACTED_DIRNAME).
        place_root = (self._write_root if self._extract_into_library
                      else os.path.join(self._write_root, EXTRACTED_DIRNAME))
        leftover_root = target_path(place_root, "archive", job["dt"], stem)
        media_n = other_n = 0
        try:
            os.makedirs(tmp, exist_ok=True)
            result = pawchive_extract.extract_to_temp(archive_path, tmp)
            if result == pawchive_extract.PASSWORD:
                self._set_aside_password(archive_path, entry)
                return
            if not result:
                self._info(f"Could not extract {os.path.basename(archive_path)} "
                           f"(unsupported/failed) — left in place")
                return
            members = []
            for root, _dirs, files in os.walk(tmp):
                for fn in files:
                    src = os.path.join(root, fn)
                    members.append((src, os.path.relpath(src, tmp).replace("\\", "/")))
            if job.get("verify_extracted"):
                # Unpacked on an earlier run, and its contents couldn't be checked
                # without the archive: now that we have it, don't lay down a second
                # copy of anything that is still there.
                present = self._members_present(job["dt"], stem, [m for _src, m in members])
                if present:
                    self._discard(archive_path)
                    if self._archive:
                        self._archive.set_extracted(entry, present)
                    self._info(f"{os.path.basename(archive_path)}: contents already on disk")
                    return
            outputs = []
            for src, rel in members:
                if self._cancelled():
                    return
                parts = rel.split("/")
                folder_parts, name = parts[:-1], parts[-1]
                kind = pawchive_extract.classify(name)
                if kind in ("image", "video"):
                    display = " - ".join(
                        [self._sanitize_part(p) for p in folder_parts] + [name])
                    dest, _fname = self._assign_path(job["dt"], kind, display,
                                                     post_title=None, root=place_root)
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    shutil.move(src, dest)
                    outputs.append(os.path.relpath(dest, self._write_root))
                    media_n += 1
                else:
                    dest = os.path.join(leftover_root, *[self._sanitize_part(p)
                                                         for p in folder_parts], name)
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    if not os.path.exists(dest):
                        shutil.move(src, dest)
                    other_n += 1
            if other_n:
                outputs.append(os.path.relpath(leftover_root, self._write_root))
            # Full success → mark it done. If the pack had non-media "leftovers" a
            # <stem>/ folder was created for them; keep the original archive by moving
            # it INTO that folder (a game/asset project stays complete + re-extractable).
            # A pure-media pack has no such folder, so the redundant archive is deleted.
            if other_n > 0:
                try:
                    os.makedirs(leftover_root, exist_ok=True)
                    shutil.move(archive_path,
                                os.path.join(leftover_root, os.path.basename(archive_path)))
                except Exception:
                    self._discard(archive_path)
            else:
                self._discard(archive_path)
            if self._archive:
                self._archive.set_extracted(entry, outputs)
            with self._count_lock:
                self._extracted_count += media_n
            self._info(f"Extracted {media_n} media + {other_n} other file(s) from "
                       f"{os.path.basename(archive_path)}")
        except Exception as e:
            # Keep the archive (don't mark extracted) so a later run retries.
            self._info(f"extract failed for {os.path.basename(archive_path)}: {e}")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _set_aside_password(self, archive_path, entry):
        """Move a password-protected archive into _extracted/Password Protected/
        (collision-safe) and mark it handled, so it is neither retried nor
        downloaded again — like anything else in the review folder."""
        folder = os.path.join(self._write_root, EXTRACTED_DIRNAME, PASSWORD_DIRNAME)
        base = os.path.basename(archive_path)
        with self._fname_lock:
            dest, n = os.path.join(folder, base), 0
            while dest in self._claimed or os.path.exists(dest):
                n += 1
                dest = os.path.join(folder, add_index_suffix(base, n))
            self._claimed.add(dest)
        os.makedirs(folder, exist_ok=True)
        shutil.move(archive_path, dest)
        if self._archive:
            self._archive.set_extracted(entry, [os.path.relpath(dest, self._write_root)])
        self._info(f"{base} is password-protected — moved to "
                   f"{EXTRACTED_DIRNAME}\\{PASSWORD_DIRNAME}\\ to open by hand")

    def _member_outputs(self, dt, stem, member):
        """Where extracting one archive member (its path inside the archive) puts
        it, as candidate paths relative to the creator root. A media file lands
        as '<date> - SITE - <folders> - <name>'; the folder-less '<date> - SITE -
        <name>' is accepted too because that is how a pack unpacked by hand gets
        named. Anything else lives under the archive-named leftover folder."""
        parts = member.replace("\\", "/").split("/")
        folder_parts, name = parts[:-1], parts[-1]
        kind = pawchive_extract.classify(name)
        if kind not in ("image", "video"):
            return [target_path("", "archive", dt, stem)]
        display = " - ".join([self._sanitize_part(p) for p in folder_parts] + [name])
        names = {self._natural_name(dt, kind, display), self._natural_name(dt, kind, name)}
        return [target_path("", kind, dt, n) for n in sorted(names)]

    @staticmethod
    def _split_review(rel):
        """(True, rest) for a creator-relative path inside the _extracted/ review
        folder, else (False, rel)."""
        parts = rel.replace("\\", "/").split("/", 1)
        if parts[0] == EXTRACTED_DIRNAME and len(parts) > 1:
            return True, parts[1]
        return False, rel

    def _present_outputs(self, relpaths):
        """The subset of creator-relative paths that exist under the staging root
        or the library (a file the user moved out of _latest still counts). A file
        is found in the _extracted/ review folder or in the year folders alike, so
        dragging it from one into the other (or switching modes) still counts."""
        roots = self._roots or [r for r in dict.fromkeys(
            (self._write_root, self._destination)) if r]

        def forms(rel):
            review, rest = self._split_review(rel)
            return (rel, rest) if review else (rel, os.path.join(EXTRACTED_DIRNAME, rel))
        return [rel for rel in relpaths
                if any(os.path.exists(os.path.join(root, f))
                       for root in roots for f in forms(rel))]

    def _outputs_handled(self, outs):
        """Is an extracted archive with recorded outputs done with? Yes while any
        output is on disk — and always once it went to the _extracted/ review
        folder: there, sorting or deleting the contents is the user's call, so a
        pack whose contents were deleted is not fetched and unpacked again."""
        if any(self._split_review(o)[0] for o in outs):
            return True
        return bool(self._present_outputs(outs))

    def _members_present(self, dt, stem, members):
        """Which of an archive's would-be outputs are on disk. A file the archive
        DB records as a download of its own is no evidence the pack was unpacked:
        posts often attach the pack's video separately too, and matching on that
        alone left the pack's images missing for good."""
        own = self._archive.filenames_in_year(f"{dt:%Y}" if dt else "unknown") if self._archive else set()
        rels = [rel for m in members for rel in self._member_outputs(dt, stem, m)
                if os.path.basename(rel) not in own]
        return self._present_outputs(rels)

    def _extracted_present(self, job, recorded):
        """Is an already-extracted archive's content still on disk?

        True/False when that is known; None when it can't be told without the
        archive in hand. Outputs recorded at extraction time answer it exactly.
        An archive extracted before those were recorded is listed on the server
        instead (a zip's directory is a few range reads); the matches found are
        recorded so the next run doesn't ask again. Without this, re-adding a
        creator whose folder had been lost restored every image and video but
        silently skipped every zip, because 'extracted' meant 'never look again'."""
        entry = job["entry"]
        outs = self._archive.get_extracted_outputs(entry)
        if outs:
            return self._outputs_handled(outs)
        if os.path.splitext(recorded or "")[1].lower() != ".zip":
            return None
        members = pawchive_extract.list_zip_remote(self._dl_session(), self._url(job["url"]))
        if not members:
            return None
        present = self._members_present(job["dt"], os.path.splitext(recorded)[0], members)
        if present:
            self._archive.set_extracted(entry, present)
            return True
        return False

    @staticmethod
    def _sanitize_part(part):
        """Make one path component safe (used for subfolder names folded into a
        filename and for leftover subfolders)."""
        from backend.pawchive_scraper import _ILLEGAL_FS, _WS
        cleaned = _WS.sub(" ", _ILLEGAL_FS.sub("", part or "")).strip().strip(".").strip()
        return cleaned or "_"

    @staticmethod
    def _discard(part):
        try:
            if os.path.exists(part):
                os.remove(part)
        except OSError:
            pass

    def _sleep_cancellable(self, seconds):
        slept = 0.0
        while slept < seconds and not self._cancelled():
            time.sleep(0.5)
            slept += 0.5

    # ── redownload-errors recovery ───────────────────────────
    def _recover_errors(self, crawl_fallback=True, entries=None):
        """Re-attempt this creator's recorded on-site failures (state 'failed' or
        'gone') with a FRESH post fetch (a pawchive re-upload changes the
        content-addressed URL, so an old 404 can resolve to a new path). Files still
        404 after a refetch — or removed from their post — are flipped to 'gone' with
        their post page, kept only for a manual grab.

        `entries` (a set) narrows the retry to specific recorded failures — the panel's
        per-file / per-post / per-year recheck. Entries not in this store simply don't
        match (a creator's stores are per-link), and a targeted run never falls back to
        a full crawl.

        With `crawl_fallback` (the standalone 'Redownload Errors' mode): if nothing was
        recorded (a creator downloaded before failure tracking existed), fall back to a
        full crawl + reconcile. When called as a supplement after a full/year crawl,
        pass `crawl_fallback=False` — the crawl already covered everything, so with no
        remaining failures there's nothing to do."""
        targeted = entries is not None

        def _auto_include(f):
            """Whether the AUTOMATIC post-crawl pass should re-attempt this failure.
            (A TARGETED panel Retry always includes the asked-for entries — the user
            explicitly re-checked, and _recover_one gates on availability so it only
            downloads if now servable, never blindly probes a 404.)"""
            reason = f.get("reason")
            # 'not_imported' (whole pending post): availability is judged from the
            # crawl's listing metadata and downloaded there the moment it flips to
            # 'scraped', so re-fetching here is redundant work on still-absent files.
            if reason == "not_imported":
                return False
            # 'deferred' (a path-less file on an otherwise-scraped post): the crawl
            # handles every post it VISITED (it logs still-deferred ones and downloads
            # freshly-imported ones under the same entry key). Only re-attempt deferred
            # entries whose post the crawl SKIPPED this run (a 'seen' post in 'latest'
            # mode whose file has since landed) — otherwise the newly-imported file
            # would have no other path to get grabbed.
            if reason == "deferred":
                return f.get("post_id") not in self._crawled_post_ids
            # Fetch prefs: don't auto-retry a kind this creator no longer
            # downloads (rows from before a pref change). A TARGETED panel
            # retry still honors the user's explicit click.
            if f.get("media_kind") and not self._kind_included(f["media_kind"]):
                return False
            return True

        failures = [f for f in (self._errors.list_failures(state=("failed", "gone"))
                                if self._errors else [])
                    if f.get("entry") not in self._failed_this_run
                    and (not targeted or f.get("entry") in entries)
                    and (targeted or _auto_include(f))]
        if not failures:
            if targeted or not crawl_fallback:
                return
            self._info("No recorded errors for this creator — running a full "
                       "crawl + reconcile to find and retry any missing files.")
            media_jobs, ext_jobs, posts = self._crawl(self._year_range)
            if self._cancelled():
                return
            self._info(f"{len(media_jobs)} media item(s) + {len(ext_jobs)} direct "
                       f"external file(s) to fetch ({self.skipped_count} already present).")
            self._download_all(media_jobs + ext_jobs)
            self._drain_extractions()
            if not self._cancelled():
                self._reconcile(media_jobs)
            self._finalize_manifest(posts)
            return

        self._info(f"Redownload Errors: retrying {len(failures)} recorded failure(s)...")
        recovered = still_gone = 0
        for f in failures:
            if self._cancelled():
                break
            ok, gone = self._recover_one(f)
            recovered += int(ok)
            still_gone += int(gone)
        self._drain_extractions()
        self._info(f"Redownload Errors: {recovered} recovered, {still_gone} still "
                   f"gone (kept for manual download).")

    def _recover_one(self, f):
        """Retry one recorded failure. Returns (recovered, confirmed_gone)."""
        entry = f["entry"]
        pid = f.get("post_id")
        page = f.get("page_url") or (
            post_url(self._service, self._user_id, pid) if pid else None)
        if not pid:
            return False, False           # can't refetch without a post id
        full = self._read_post(pid)
        if full is None:
            self._info(f"Could not refetch post {pid} (network) — will retry later.")
            return False, False           # transient: keep as 'failed'
        post = parse_post(full)
        if post.get("preview_state") == "pending":
            # pawchive still hasn't imported this post — its files 404. Don't probe;
            # keep it flagged and retry on a later run (state flips to 'scraped').
            self._info(f"Still not imported (will retry later): {f.get('filename') or entry}")
            return False, False
        media = self._match_media(post, entry, f.get("url"))
        if media is None:
            # Still un-imported? A 'deferred' file whose bytes pawchive hasn't fetched
            # yet won't be in the post's imported media, but the post still lists it as
            # deferred — that's "not landed yet", NOT "gone". Keep it flagged and retry
            # on a later run (it drops into deferred_media until pawchive imports it).
            if f.get("reason") == "deferred" and post.get("deferred_media"):
                self._info(f"Still not imported (deferred; will retry later): "
                           f"{f.get('filename') or entry}")
                return False, False
            # the file is no longer part of the post → genuinely gone upstream
            self._errors.mark_gone(entry, page_url=page)
            self._info(f"Gone (removed from post): {f.get('filename') or entry}")
            return False, True
        is_video = media["kind"] == "video"
        post_title = post.get("title") if media["kind"] == "archive" else None
        job = {
            "jobkind": "media", "post_id": pid, "entry": entry,
            "media_kind": media["kind"], "url": media["url"], "name": media["name"],
            "dt": post["dt"], "post_title": post.get("title", ""),
            # Reached only for a 'scraped'/available post (the pending case returned
            # above), so the download uses the patient retry policy.
            "preview_state": post.get("preview_state", ""),
        }
        dest_path, filename = self._assign_path(
            post["dt"], media["kind"], media["name"], post_title=post_title)
        ok = self._download_stream(media["url"], dest_path, entry, job, filename,
                                   is_video)
        if ok:
            self._info(f"Recovered: {filename}")
            return True, False            # _download_stream already cleared the row
        fail = job.get("_dl_fail") or {}
        if fail.get("reason") == "http_gone":
            self._errors.mark_gone(entry, page_url=page, status=fail.get("status"),
                                   url=media["url"])
            self._info(f"Still gone (HTTP {fail.get('status')}): {filename}")
            return False, True
        return False, False               # transient — left as 'failed' to retry

    def _match_media(self, post, entry, old_url):
        """Find the post media item a failure refers to: by its original name (from
        the recorded '?f=' URL) first, else by the 1-based index in the entry key."""
        name = self._name_from_url(old_url)
        if name:
            for m in post["media"]:
                if (m.get("name") or "").lower() == name.lower():
                    return m
        tail = (entry or "").rsplit("_", 1)[-1]
        if tail.isdigit():
            idx = int(tail)
            if 1 <= idx <= len(post["media"]):
                return post["media"][idx - 1]
        return None

    @staticmethod
    def _name_from_url(url):
        """The original media name carried in a pawchive file URL's '?f=' param."""
        if not url:
            return None
        for part in urlsplit(url).query.split("&"):
            if part.startswith("f="):
                return unquote(part[2:])
        return None

    # ── reconciliation ───────────────────────────────────────
    def _reconcile(self, media_jobs):
        missing = [j for j in media_jobs if not self._job_present(j)]
        total = len(media_jobs)
        if not missing:
            self._info(f"Verified {total}/{total} media item(s) present on disk.")
            return
        self._info(f"Reconciling {len(missing)} missing item(s)...")
        for job in missing:
            if self._cancelled():
                break
            self._process_media(job)
        present = sum(1 for j in media_jobs if self._job_present(j))
        self._info(f"Verified {present}/{total} media item(s) present on disk.")

    def _job_present(self, job):
        # A skipped, dismissed, or extracted entry counts as present (its file may be
        # gone), so reconcile never re-downloads it.
        if self._archive and self._archive.is_skipped(job["entry"]):
            return True
        if self._is_dismissed(job["entry"]):
            return True
        if (job.get("media_kind") == "archive" and self._archive
                and self._archive.is_extracted(job["entry"])):
            # Recorded outputs are checked on disk; an archive extracted before
            # those were tracked was already weighed by the main pass.
            outs = self._archive.get_extracted_outputs(job["entry"])
            return not outs or self._outputs_handled(outs)
        fn = self._archive.get_filename(job["entry"]) if self._archive else None
        if not fn:
            return False
        return self._find_on_disk(job["media_kind"], job["dt"], fn) is not None

    # ── manifest finalize ────────────────────────────────────
    def _save_links(self):
        """Persist the manifest, first pulling in any 'resolved' flags the user ticked
        on disk while we held it open — otherwise our long-lived in-memory copy would
        clobber their check-offs when the run finishes."""
        if not self._links:
            return
        try:
            self._links.reload_resolved_from_disk()
            self._links.save()
        except OSError as e:
            self._info(f"manifest write note: {e}")

    def _finalize_manifest(self, posts):
        """Re-record posts whose direct links were attempted, so grabbed/failed
        statuses land in the manifest (upsert preserves user 'resolved' flags)."""
        if not self._links:
            return
        with self._ext_lock:
            results = dict(self._ext_results)
        for pid, states in results.items():
            post = posts.get(pid)
            if post is None:
                continue
            self._links.upsert_post(post, states)
        self._save_links()

    # ── helpers ──────────────────────────────────────────────
    def _record(self, entry, job, filename, media_kind, expected_size=None):
        if self._archive:
            year = f"{job['dt']:%Y}" if job["dt"] else "unknown"
            self._archive.record(entry, job["post_id"], filename, media_kind, year,
                                 expected_size, None)

    def _bump(self, kind):
        with self._count_lock:
            if kind == "download":
                self.downloaded_count += 1
            elif kind == "skip":
                self.skipped_count += 1
            elif kind == "error":
                self.error_count += 1

    def _progress_download(self, filename):
        if self._on_progress:
            self._on_progress({"type": "download", "message": filename})

    def _info(self, message):
        if self._on_progress:
            self._on_progress({"type": "info", "message": message})

    def _error(self, message):
        if self._on_progress:
            self._on_progress({"type": "error", "message": message})

    def _stats(self, cancelled):
        return {"downloaded": self.downloaded_count, "skipped": self.skipped_count,
                "errors": self.error_count, "cancelled": cancelled,
                "needs_cf_auth": self._needs_cf_auth}

    def _finish(self, on_complete):
        on_complete(self._stats(cancelled=self._cancelled()))
