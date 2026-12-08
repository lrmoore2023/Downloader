"""Creator-centric download orchestrator.

A creator owns one destination folder and several *links* across platforms
(coomerfans OnlyFans/Fansly accounts, an X/Twitter account, ...). This module
runs a download across a chosen *scope* of those links by driving the existing
per-platform engines one link at a time:

    coomerfans -> CoomerfansRunner   (writes <dest>/<year>/ + <dest>/Images/<year>/)
    pawchive   -> PawchiveRunner     (shares the coomerfans root layout; also writes
                                      a stateful <dest>/_pawchive_links manifest)
    twitter    -> GalleryDlRunner    (writes <dest>/Twitter/<year>/ + .../Images/<year>/)
    bluesky    -> GalleryDlRunner    (writes <dest>/Bluesky/<year>/ + .../Images/<year>/)

The "library sites" (pawchive and coomerfans services, derpibooru, discord) are
ranked per creator (backend.site_layout): the top site owns <dest>/<year>/ +
<dest>/Images/<year>/, a lower-ranked one writes the same layout inside
<dest>/<Site>/ (Fetch Latest: <dest>/_latest/<Site>/), unless the creator puts it
in the main folders too. Every engine also looks in the other places a site's
files may be, so moving files between them never re-downloads.

Links run sequentially (not concurrently) so the single output log reads
cleanly and we don't hammer a site from two angles at once; within one
coomerfans link the runner still uses its own thread pool. Every progress event
is prefixed with the link's label (e.g. "[OF queen_egirl27]") so the unified log
shows provenance, and per-link counts are summed into one aggregate total.

On-disk layout and per-link archive DBs are unchanged from the old per-tab
flow — this only coordinates the existing engines.
"""

import os
import sqlite3
import threading

from backend.coomerfans_runner import CoomerfansRunner
from backend.coomerfans_scraper import site_code
from backend.pawchive_runner import PawchiveRunner
from backend.pawchive_scraper import site_code as pw_site_code
from backend.gallery_dl_runner import GalleryDlRunner
from backend.derpibooru_runner import DerpibooruRunner
from backend.derpibooru_scraper import (
    query_label as db_query_label, query_slug as db_query_slug,
)
from backend.discord_runner import DiscordRunner
from backend.simpcity_runner import SimpcityRunner
from backend.album_track_runner import AlbumTrackRunner, album_archive_path, site_label
from backend.config_builder import (
    build_config, build_latest_config, build_redownload_config, cleanup_config,
    build_bluesky_config,
)
from backend import bluesky as bsky
from backend import site_layout
from backend.file_scanner import scan_destination
from backend.archive_sync import (
    sync_archive, sync_archive_for_year, reorganize_twitter_media,
)


# ── per-creator fetch preferences ────────────────────────────────────

def fetch_prefs(creator):
    """The creator's what-to-fetch checkboxes as a clean 3-bool dict.

    A creator without a `fetch` key (every pre-feature record) fetches
    everything, so absence — or any malformed value — means all-true.
    'videos' covers every non-image media kind (video + archive packs).
    """
    f = (creator or {}).get("fetch")
    if not isinstance(f, dict):
        return {"images": True, "videos": True, "links": True}
    return {"images": bool(f.get("images", True)),
            "videos": bool(f.get("videos", True)),
            "links": bool(f.get("links", True))}


def extract_into_folders(creator):
    """The creator's "Put Extracted Files in Artist Folders" choice. Archives are
    always unpacked; True sorts the contents into the artist's year folders, False
    into <artist>/_extracted/ for review. Absent = False (user's call, 2026-11-12:
    review what came out of an archive before it lands in the library)."""
    return (creator or {}).get("extract_into_folders", False) is True


def is_track_only(creator):
    """True when nothing downloadable is enabled — the creator only tracks
    external links (and may have no destination folder at all)."""
    p = fetch_prefs(creator)
    return not (p["images"] or p["videos"])


# Platforms whose engine records external links even when nothing is downloaded.
LINK_COLLECTING = ("pawchive", "simpcity")


# ── scope → link filtering ──────────────────────────────────────────

def filter_links(links, scope):
    """Return the creator links matching a fetch scope.

    scope ∈ {everything, twitter, coomerfans, onlyfans, fansly, pawchive,
    patreon, fanbox, derpibooru} or a single-link selector "link:<url>" that
    targets exactly one link.
    """
    links = links or []
    if scope == "everything":
        return list(links)
    if scope == "twitter":
        return [l for l in links if l.get("platform") == "twitter"]
    if scope == "bluesky":
        return [l for l in links if l.get("platform") == "bluesky"]
    if scope == "coomerfans":
        return [l for l in links if l.get("platform") == "coomerfans"]
    if scope in ("onlyfans", "fansly"):
        return [l for l in links
                if l.get("platform") == "coomerfans" and l.get("service") == scope]
    if scope == "pawchive":
        return [l for l in links if l.get("platform") == "pawchive"]
    if scope in ("patreon", "fanbox"):
        return [l for l in links
                if l.get("platform") == "pawchive" and l.get("service") == scope]
    if scope == "derpibooru":
        return [l for l in links if l.get("platform") == "derpibooru"]
    if scope == "discord":
        return [l for l in links if l.get("platform") == "discord"]
    if scope == "simpcity":
        return [l for l in links if l.get("platform") == "simpcity"]
    if scope == "album":
        return [l for l in links if l.get("platform") == "album"]
    if scope and scope.startswith("link:"):
        target = scope[len("link:"):]
        return [l for l in links if (l.get("url") or "") == target]
    # Any other pawchive service (subscribestar, gumroad, …) by its slug.
    return [l for l in links
            if l.get("platform") == "pawchive" and scope and l.get("service") == scope]


def link_label(link):
    """Short human label for a link, used to prefix its log lines."""
    if link.get("platform") == "twitter":
        return f"Twitter @{link.get('username') or '?'}"
    if link.get("platform") == "bluesky":
        return f"Bluesky @{link.get('handle') or link.get('did') or '?'}"
    if link.get("platform") == "derpibooru":
        return f"Derpibooru {link.get('name') or db_query_label(link.get('query'))}"
    if link.get("platform") == "discord":
        return f"Discord {link.get('name') or link.get('channel_id') or '?'}"
    if link.get("platform") == "simpcity":
        return f"SimpCity {link.get('name') or link.get('thread_id') or '?'}"
    if link.get("platform") == "album":
        return f"{site_label(link.get('site'))} {link.get('name') or link.get('album_id') or '?'}"
    name = link.get("name") or link.get("user_id") or "?"
    if link.get("platform") == "pawchive":
        return f"{pw_site_code(link.get('service'))} {name}"
    return f"{site_code(link.get('service'))} {name}"


def cf_archive_path(archive_dir, link, destination):
    """Per-link coomerfans archive DB (filename mirrors api._cf_resolve_archive_path)."""
    archive_dir = (archive_dir or "").strip()
    if archive_dir and os.path.isdir(archive_dir):
        return os.path.join(
            archive_dir, f"coomerfans_{link['service']}_{link['user_id']}.db")
    return os.path.join(destination, ".coomerfans-archive.db")


def pawchive_archive_path(archive_dir, link, destination):
    """Per-link pawchive archive DB (mirrors cf_archive_path's scheme)."""
    archive_dir = (archive_dir or "").strip()
    if archive_dir and os.path.isdir(archive_dir):
        return os.path.join(
            archive_dir, f"pawchive_{link['service']}_{link['user_id']}.db")
    return os.path.join(destination, ".pawchive-archive.db")


def derpibooru_archive_path(archive_dir, link, destination):
    """Per-link derpibooru archive DB, keyed by the search query slug (derpibooru
    is query-based, not account-based). Mirrors pawchive_archive_path's scheme."""
    archive_dir = (archive_dir or "").strip()
    slug = db_query_slug(link.get("query"))
    if archive_dir and os.path.isdir(archive_dir):
        return os.path.join(archive_dir, f"derpibooru_{slug}.db")
    return os.path.join(destination, f".derpibooru-{slug}-archive.db")


def discord_archive_path(archive_dir, link, destination):
    """Per-link discord archive DB, keyed by channel id (discord is channel-based).
    Mirrors cf_archive_path's scheme."""
    archive_dir = (archive_dir or "").strip()
    cid = link.get("channel_id") or "unknown"
    if archive_dir and os.path.isdir(archive_dir):
        return os.path.join(archive_dir, f"discord_{cid}.db")
    return os.path.join(destination, f".discord-{cid}-archive.db")


def simpcity_archive_path(archive_dir, link, destination):
    """Per-thread SimpCity DB, keyed by the thread id alone (so a re-added
    creator, or a new record on the same folder, finds the same record)."""
    archive_dir = (archive_dir or "").strip()
    tid = link.get("thread_id") or "unknown"
    if archive_dir and os.path.isdir(archive_dir):
        return os.path.join(archive_dir, f"simpcity_{tid}.db")
    return os.path.join(destination, f".simpcity-{tid}-archive.db")


def twitter_archive_path(archive_dir, username, twitter_dest):
    """Per-link twitter archive DB (filename mirrors api._resolve_archive_path)."""
    archive_dir = (archive_dir or "").strip()
    if archive_dir and os.path.isdir(archive_dir):
        return os.path.join(archive_dir, f"twitter_{username or 'unknown'}.db")
    return os.path.join(twitter_dest, ".gallery-dl-archive.db")


def bluesky_archive_path(archive_dir, link, bluesky_dest):
    """Per-link Bluesky archive DB, keyed by the account's DID (handles can
    change; the DID can't), so re-adding or a renamed handle never re-downloads."""
    archive_dir = (archive_dir or "").strip()
    slug = bsky.archive_slug(link.get("did"))
    if archive_dir and os.path.isdir(archive_dir):
        return os.path.join(archive_dir, f"bluesky_{slug}.db")
    return os.path.join(bluesky_dest, f".bluesky-{slug}-archive.db")


def _ensure_archive(path):
    """Create an empty gallery-dl archive DB (same table gallery-dl makes) so
    files already on disk can be recorded into it before the first run."""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE IF NOT EXISTS archive (entry TEXT PRIMARY KEY) WITHOUT ROWID")
        conn.commit()
        conn.close()
    except Exception:
        pass


def errors_db_path(archive_path):
    """Per-link failure store, a sibling of that link's archive DB (so it lives
    wherever the archive lives — the archive_dir when configured, else the
    destination). '<stem>.db' -> '<stem>.errors.db'."""
    root, ext = os.path.splitext(archive_path)
    return f"{root}.errors{ext or '.db'}"


class CreatorRunner:
    """Runs a batch of links for one creator. Mirrors the per-engine public
    contract (run/cancel/is_running + downloaded/skipped/error counters)."""

    def __init__(self, workers=5, pawchive_workers=None):
        self.workers = workers
        # pawchive has its own (lower) concurrency knob because its CDN is behind
        # DDoS-Guard, which rate-limits on connection count; coomerfans tolerates the
        # full `workers`. Falls back to `workers` when unset.
        self.pawchive_workers = pawchive_workers
        self.downloaded_count = 0
        self.skipped_count = 0
        self.error_count = 0
        self._running = False
        self._cancel = threading.Event()
        self._current = None   # the active sub-runner, so cancel() can reach it
        self._derpibooru_api_key = None
        self._derpibooru_filter_id = None
        self._discord_token = None
        self._discord_token_type = "user"
        self._refresh_links = True

    @property
    def is_running(self):
        return self._running

    def cancel(self):
        self._cancel.set()
        cur = self._current
        if cur is not None:
            try:
                cur.cancel()
            except Exception:
                pass

    def request_skip(self, entry):
        """Forward a per-file skip request to the active sub-runner (pawchive)."""
        cur = self._current
        if cur is not None and hasattr(cur, "request_skip"):
            try:
                cur.request_skip(entry)
            except Exception:
                pass

    # ── batch entry point ────────────────────────────────────────
    def run(self, creator, scope, mode, year, archive_dir,
            cookies_path, cookies_browser, on_progress, on_complete, on_error,
            derpibooru_api_key=None, derpibooru_filter_id=None,
            discord_token=None, discord_token_type=None, refresh_links=True,
            error_entries=None, pawchive_cookies_path=None,
            pawchive_user_agent=None, year_range=None, links_root=None,
            simpcity_cookies_path=None, simpcity_user_agent=None,
            bluesky_username=None, bluesky_password=None, bluesky_pds=None):
        # A targeted 'errors' recheck (specific pawchive failures the user picked in
        # the panel — a file/post/year). Only pawchive uses the per-entry failure
        # store, so a targeted run skips other platforms (which treat 'errors' as a
        # full re-run — not what "recheck this post" should trigger).
        self._error_entries = error_entries
        # Whether a whole-library re-download also re-scans posts for external links
        # and rebuilds the pawchive/discord "Links needing attention" manifest. See
        # _run_pawchive / _run_discord for how it gates links_path.
        self._refresh_links = refresh_links
        self._derpibooru_api_key = derpibooru_api_key or None
        self._derpibooru_filter_id = derpibooru_filter_id or None
        self._discord_token = discord_token or None
        self._discord_token_type = discord_token_type or "user"
        # Pawchive Cloudflare clearance (cookies.txt + the UA that earned it), captured
        # by Api.connect_pawchive. Fed to PawchiveRunner so its API crawl clears the
        # "Just a moment…" challenge; empty when the user hasn't connected yet.
        self._pawchive_cookies_path = pawchive_cookies_path or None
        self._pawchive_user_agent = pawchive_user_agent or None
        # SimpCity sign-in (threads are members-only), captured at Settings ▸ SimpCity.
        self._simpcity_cookies_path = simpcity_cookies_path or None
        self._simpcity_user_agent = simpcity_user_agent or None
        # Bluesky sign-in (optional — public profiles download anonymously).
        self._bluesky_auth = (bluesky_username or None, bluesky_password or None,
                              bluesky_pds or None)
        # Inclusive year-range for a 'Fetch Latest' run (pawchive/coomerfans only);
        # None = all years. Resolved by the API layer (one-off vs saved default).
        self._year_range = year_range
        # What this creator fetches (Images / Videos / External links). A
        # track-only creator downloads nothing and may have NO destination —
        # its manifests (and, without an archive_dir, its DBs) live under
        # links_root, which the API resolves (destination when there is one).
        self._fetch = fetch_prefs(creator)
        self._track_only = is_track_only(creator)
        self._links_root = links_root or creator.get("destination", "")
        # A destination folder is created by save_creator; the tracked/<id>
        # manifest home of a folder-less creator is ours to create.
        if self._links_root and not creator.get("destination"):
            try:
                os.makedirs(self._links_root, exist_ok=True)
            except OSError:
                pass
        self._running = True
        self._cancel.clear()
        self._needs_cf_auth = False
        self._needs_simpcity_auth = False
        self.album_results = []
        self.downloaded_count = self.skipped_count = self.error_count = 0
        try:
            links = filter_links(creator.get("links", []), scope)
            if not links:
                on_progress({"type": "info",
                             "message": f"No links match scope '{scope}' for this creator."})
                on_complete(self._stats())
                return

            verb = {"full": "Download Everything",
                    "latest": "Fetch Latest",
                    "redownload_year": f"Download {year}",
                    "errors": "Redownload Errors"}.get(mode, mode)
            on_progress({"type": "info",
                         "message": f"{verb} — scope '{scope}', {len(links)} link(s)."})

            for link in links:
                if self._cancel.is_set():
                    break
                # Targeted error recheck → pawchive only (see run() docstring).
                if error_entries is not None and link.get("platform") != "pawchive":
                    continue
                # A links-only creator downloads nothing, and only the pawchive
                # and SimpCity engines collect external links without downloading
                # — the other platforms have nothing to do for it.
                if self._track_only and link.get("platform") not in LINK_COLLECTING:
                    on_progress({"type": "info",
                                 "message": f"[{link_label(link)}] links-only creator — "
                                            "skipped (only pawchive/SimpCity links collect external links)."})
                    continue
                on_progress({"type": "info", "message": f"──── {link_label(link)} ────"})
                try:
                    if link.get("platform") == "coomerfans":
                        self._run_coomerfans(link, creator, mode, year, archive_dir,
                                             on_progress, on_error)
                    elif link.get("platform") == "pawchive":
                        self._run_pawchive(link, creator, mode, year, archive_dir,
                                           on_progress, on_error)
                    elif link.get("platform") == "twitter":
                        self._run_twitter(link, creator, mode, year, archive_dir,
                                          cookies_path, cookies_browser, on_progress, on_error)
                    elif link.get("platform") == "bluesky":
                        self._run_bluesky(link, creator, mode, year, archive_dir,
                                          on_progress, on_error)
                    elif link.get("platform") == "derpibooru":
                        self._run_derpibooru(link, creator, mode, year, archive_dir,
                                             on_progress, on_error)
                    elif link.get("platform") == "discord":
                        self._run_discord(link, creator, mode, year, archive_dir,
                                          on_progress, on_error)
                    elif link.get("platform") == "simpcity":
                        self._run_simpcity(link, creator, mode, archive_dir,
                                           on_progress, on_error)
                    elif link.get("platform") == "album":
                        self._run_album(link, creator, mode, archive_dir,
                                        on_progress, on_error)
                    else:
                        on_progress({"type": "info",
                                     "message": f"Unknown platform '{link.get('platform')}', skipped."})
                except Exception as e:
                    self.error_count += 1
                    on_error({"type": "error",
                              "message": f"[{link_label(link)}] failed: {e}"})

            on_complete(self._stats())
        except Exception as e:
            on_error({"type": "error", "message": f"Fatal: {e}"})
            on_complete(self._stats())
        finally:
            self._current = None
            self._running = False

    # ── per-platform runs ────────────────────────────────────────
    def _site_roots(self, creator, link, prog):
        """(library, latest, lookup) for a library-site link — see
        site_layout.roots. A site ranked below the creator's top site gets its
        own <dest>/<Site>/ folder; say so once in the log."""
        dest = creator["destination"]
        library, latest, lookup = site_layout.roots(dest, creator, link)
        folder = site_layout.folder_for(creator, link)
        if folder:
            prog({"type": "info",
                  "message": f"site folder: {folder}\\ (the main year folders belong "
                             f"to this creator's top-ranked site)"})
        return library, latest, lookup

    def _run_coomerfans(self, link, creator, mode, year, archive_dir, on_progress, on_error):
        # Coomerfans has no targeted error-recovery path (its signed URLs must be
        # re-parsed from the post anyway), so "Redownload Errors" is a full run: it
        # re-attempts every missing/errored file through the normal download path,
        # which records still-gone files and clears any that come back.
        if mode == "errors":
            mode = "full"
        destination = creator["destination"]
        archive_path = cf_archive_path(archive_dir, link, destination)
        errors_path = errors_db_path(archive_path)
        prog = self._prefix(link, on_progress)
        err = self._prefix(link, on_error)
        library, _latest, lookup = self._site_roots(creator, link, prog)

        # Respect the curation workflow: 'latest' is a top-up over a prior
        # download. With no archive yet there's nothing to top up, and treating
        # it as a full grab would defeat the point — skip and tell the user.
        if mode == "latest" and not os.path.isfile(archive_path):
            prog({"type": "info",
                  "message": "no prior download — skipping latest (run Download Everything first)"})
            return

        runner = CoomerfansRunner(workers=self.workers)
        self._current = runner
        stats = {}
        runner.run(
            creator_url=link["url"],
            destination=library,
            also_roots=lookup,
            mode=mode,
            archive_path=archive_path,
            on_progress=prog,
            on_complete=lambda d: stats.update(d),
            on_error=err,
            year=year,
            errors_path=errors_path,
            year_range=self._year_range,
            include_images=self._fetch["images"],
            include_videos=self._fetch["videos"],
        )
        self._accumulate(stats)

    def _run_pawchive(self, link, creator, mode, year, archive_dir, on_progress, on_error):
        # A track-only creator has no destination; its manifests (and DB
        # fallbacks) live under links_root instead. Nothing is written to
        # `destination` in that case — every media/ext job is filtered out.
        destination = creator["destination"] or self._links_root
        archive_path = pawchive_archive_path(archive_dir, link, destination)
        errors_path = errors_db_path(archive_path)
        # The stateful external-links manifest lives at the creator root (no
        # pawchive subfolder — media shares the coomerfans root layout).
        links_path = os.path.join(self._links_root, "_pawchive_links.json")
        prog = self._prefix(link, on_progress)
        err = self._prefix(link, on_error)

        if mode == "errors" and self._track_only:
            prog({"type": "info",
                  "message": "links-only creator — no downloadable files to recheck."})
            return

        # Same curation rule as coomerfans: 'latest' is a top-up over a prior
        # download; with no archive there's nothing to top up.
        if mode == "latest" and not os.path.isfile(archive_path):
            prog({"type": "info",
                  "message": "no prior download — skipping latest (run Download Everything first)"})
            return

        # The crawl (API) is sequential and self-paced by the runner's adaptive
        # API throttle, so `workers` only sets file-download concurrency against the
        # DDoS-Guarded CDN — use the pawchive-specific (lower) knob when set.
        # A track-only creator writes nothing, so it has no site folders.
        if creator["destination"]:
            library, latest, lookup = self._site_roots(creator, link, prog)
        else:
            library, latest, lookup = destination, None, []
        runner = PawchiveRunner(workers=self.pawchive_workers or self.workers,
                                extract_into_library=extract_into_folders(creator))
        self._current = runner
        stats = {}
        runner.run(
            creator_url=link["url"],
            destination=library,
            latest_root=latest,
            also_roots=lookup,
            mode=mode,
            archive_path=archive_path,
            links_path=self._manifest_path(links_path, mode),
            on_progress=prog,
            on_complete=lambda d: stats.update(d),
            on_error=err,
            year=year,
            errors_path=errors_path,
            error_entries=self._error_entries,
            cookies_path=self._pawchive_cookies_path,
            user_agent=self._pawchive_user_agent,
            year_range=self._year_range,
            include_images=self._fetch["images"],
            include_videos=self._fetch["videos"],
            collect_links=self._fetch["links"],
        )
        self._accumulate(stats)

    def _run_derpibooru(self, link, creator, mode, year, archive_dir, on_progress, on_error):
        # derpibooru shares the coomerfans root layout (<dest>/<year>/ +
        # <dest>/Images/<year>/, or <dest>/Derpibooru/… when ranked below the
        # creator's top site — see site_layout). It has no failure store, so
        # "Redownload Errors" is just a full re-scan that re-fetches anything missing.
        if mode == "errors":
            mode = "full"
        destination = creator["destination"]
        archive_path = derpibooru_archive_path(archive_dir, link, destination)
        prog = self._prefix(link, on_progress)
        err = self._prefix(link, on_error)

        # Same curation rule as the others: 'latest' is a top-up over a prior
        # download; with no archive there's nothing to top up.
        if mode == "latest" and not os.path.isfile(archive_path):
            prog({"type": "info",
                  "message": "no prior download — skipping latest (run Download Everything first)"})
            return

        library, _latest, lookup = self._site_roots(creator, link, prog)
        runner = DerpibooruRunner(workers=self.workers)
        self._current = runner
        stats = {}
        runner.run(
            creator_url=link["url"],
            destination=library,
            also_roots=lookup,
            mode=mode,
            archive_path=archive_path,
            on_progress=prog,
            on_complete=lambda d: stats.update(d),
            on_error=err,
            api_key=self._derpibooru_api_key,
            filter_id=self._derpibooru_filter_id,
            year=year,
        )
        self._accumulate(stats)

    def _run_discord(self, link, creator, mode, year, archive_dir, on_progress, on_error):
        # Discord shares the coomerfans root layout (<dest>/<year>/ +
        # <dest>/Images/<year>/, or a site subfolder — see site_layout; a channel
        # labelled e.g. Patreon goes wherever Patreon goes). It has no targeted
        # error-recovery path (a failed signed CDN URL must be re-fetched from the
        # message anyway), so "Redownload Errors" is a full re-crawl: it re-fetches
        # fresh URLs and retries anything missing, re-recording what still fails.
        if mode == "errors":
            mode = "full"
        destination = creator["destination"]
        archive_path = discord_archive_path(archive_dir, link, destination)
        errors_path = errors_db_path(archive_path)
        # The stateful external-links manifest lives at the creator root (shared
        # layout, no subfolder) — a separate file from pawchive's.
        links_path = os.path.join(self._links_root, "_discord_links.json")
        prog = self._prefix(link, on_progress)
        err = self._prefix(link, on_error)

        # Same curation rule as the others: 'latest' is a top-up over a prior
        # download; with no archive there's nothing to top up.
        if mode == "latest" and not os.path.isfile(archive_path):
            prog({"type": "info",
                  "message": "no prior download — skipping latest (run Download Everything first)"})
            return

        library, _latest, lookup = self._site_roots(creator, link, prog)
        runner = DiscordRunner(workers=self.workers)
        self._current = runner
        stats = {}
        runner.run(
            creator_url=link["url"],
            destination=library,
            also_roots=lookup,
            mode=mode,
            archive_path=archive_path,
            on_progress=prog,
            on_complete=lambda d: stats.update(d),
            on_error=err,
            token=self._discord_token,
            token_type=self._discord_token_type,
            year=year,
            errors_path=errors_path,
            links_path=self._manifest_path(links_path, mode),
            # Per-link filename tag: name files "<date> - Patreon - …" etc. so a
            # channel that mirrors a Patreon/Fanbox blends with the creator's files.
            site_label=link.get("tag"),
        )
        self._accumulate(stats)

    def _run_simpcity(self, link, creator, mode, archive_dir, on_progress, on_error):
        # Thread media goes to <dest>/Unsorted/<year>/ + Unsorted/Images/<year>/;
        # the review links live in the per-thread DB. 'redownload_year' has no
        # meaning for a thread — it walks everything like 'full'. 'latest' on a
        # thread never walked is a first full walk (the runner decides).
        if mode == "redownload_year":
            mode = "full"
        destination = creator["destination"] or self._links_root
        archive_path = simpcity_archive_path(archive_dir, link, destination)
        errors_path = errors_db_path(archive_path)
        prog = self._prefix(link, on_progress)
        err = self._prefix(link, on_error)
        if mode == "errors" and self._track_only:
            prog({"type": "info",
                  "message": "links-only creator — no downloadable files to recheck."})
            return
        runner = SimpcityRunner(workers=min(3, self.workers))
        self._current = runner
        stats = {}
        runner.run(
            link=link,
            destination=creator["destination"],
            mode=mode,
            archive_path=archive_path,
            on_progress=prog,
            on_complete=lambda d: stats.update(d),
            on_error=err,
            errors_path=errors_path,
            cookies_path=self._simpcity_cookies_path,
            user_agent=self._simpcity_user_agent,
            include_images=self._fetch["images"] and bool(creator["destination"]),
            include_videos=self._fetch["videos"] and bool(creator["destination"]),
            collect_links=True,
        )
        self._accumulate(stats)

    def _run_album(self, link, creator, mode, archive_dir, on_progress, on_error):
        # A tracked album (bunkr/gofile/…): every run re-reads it, fetches only
        # files not yet recorded, and records whether it is still there. Files go
        # to <dest>/Unsorted/<year>/ (images: Unsorted/Images/<year>/).
        destination = creator["destination"]
        prog = self._prefix(link, on_progress)
        err = self._prefix(link, on_error)
        if not destination:
            prog({"type": "info", "message": "no folder — albums need a destination."})
            return
        archive_path = album_archive_path(archive_dir, link.get("site"),
                                          link.get("album_id"), destination)
        runner = AlbumTrackRunner(workers=4)
        self._current = runner
        stats = {}
        runner.run(
            {"site": link.get("site"), "kind": link.get("kind") or "album",
             "ref": link.get("album_id"), "url": link["url"],
             "password": link.get("password")},
            destination, mode, archive_path,
            on_progress=prog, on_complete=lambda d: stats.update(d), on_error=err,
            errors_path=errors_db_path(archive_path),
            engine_state_dir=self._engine_state_dir(archive_dir),
            origin_date=link.get("origin_date"),
        )
        self._accumulate(stats)
        self.album_results.append({"url": link["url"], **{k: stats.get(k) for k in (
            "alive", "title", "file_count", "downloaded", "errors")}})

    @staticmethod
    def _engine_state_dir(archive_dir):
        """cyberdrop-dl's state for tracked cyberdrop/pixeldrain albums — on the
        app's own drive. On the NAS its SQLite schema setup alone took 41 s and its
        log writer broke ("A record has been lost"), which silenced live progress.
        Losing it only costs a re-fetch: the per-album DB in the archive dir still
        knows every filed file and drops the duplicate."""
        app = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return os.path.join(app, ".album_state", "tracked", "cyberdrop")

    def _run_twitter(self, link, creator, mode, year, archive_dir,
                     cookies_path, cookies_browser, on_progress, on_error):
        # Twitter content nests under <creator>/Twitter/ (images in Twitter/Images/).
        twitter_dest = os.path.join(creator["destination"], "Twitter")
        username = link.get("username")
        archive_path = twitter_archive_path(archive_dir, username, twitter_dest)
        errors_path = errors_db_path(archive_path)
        cp = cookies_path if not cookies_browser else None
        cb = cookies_browser or None
        prog = self._prefix(link, on_progress)
        err = self._prefix(link, on_error)

        if mode == "latest":
            scan = scan_destination(twitter_dest)
            if scan["latest_year"] is None:
                prog({"type": "info",
                      "message": "no existing media — skipping latest (run Download Everything first)"})
                return
            config_path = build_latest_config(twitter_dest, cp, cb, scan["latest_year"])
            use_archive, sync_kind = True, "full"
        elif mode == "redownload_year":
            os.makedirs(twitter_dest, exist_ok=True)
            config_path = build_redownload_config(twitter_dest, year, cp, cb)
            # Use the archive so 'Download Year' skips tweets already downloaded by
            # tweet id (folder-agnostic) — the file-existence skip would miss images
            # that now live in Twitter/Images/<year>/ and re-download duplicates.
            use_archive, sync_kind = True, "redownload_year"
        else:  # full
            os.makedirs(twitter_dest, exist_ok=True)
            config_path = build_config(twitter_dest, cp, cb)
            use_archive, sync_kind = True, "full"

        runner = GalleryDlRunner()
        self._current = runner
        stats = {}
        try:
            runner.run(
                url=link["url"],
                config_path=config_path,
                archive_path=archive_path if use_archive else None,
                on_progress=prog,
                on_complete=lambda d: stats.update(d),
                on_error=err,
                errors_path=errors_path,
                # full/errors re-attempt everything, so wipe stale failures first and
                # let the run re-record only what still breaks.
                reset_errors=mode in ("full", "errors"),
            )
        finally:
            cleanup_config(config_path)

        if not stats.get("cancelled"):
            # gallery-dl dumps everything flat into <year>; split images out into
            # Images/<year> to match the coomerfans/pawchive layout. Do this before
            # the archive sync, which scans both locations.
            try:
                moved = reorganize_twitter_media(twitter_dest)
                if moved:
                    prog({"type": "info",
                          "message": f"organized {moved} image(s) into Images/<year>"})
            except Exception as e:
                prog({"type": "info", "message": f"image organize note: {e}"})
            try:
                if sync_kind == "redownload_year":
                    sync_archive_for_year(archive_path, twitter_dest, year)
                else:
                    sync_archive(archive_path, twitter_dest)
            except Exception as e:
                prog({"type": "info", "message": f"archive sync note: {e}"})
        self._accumulate(stats)

    def _run_bluesky(self, link, creator, mode, year, archive_dir, on_progress, on_error):
        """One Bluesky profile through gallery-dl, laid out exactly like Twitter:
        <creator>/Bluesky/<year>/ (videos) + Bluesky/Images/<year>/ (images).

        Unlike Twitter, the creator's Images/Videos checkboxes apply (the
        extractor can drop either kind before downloading). 'latest' stops after
        a run of already-archived files; 'errors' is a full re-run."""
        dest = os.path.join(creator["destination"], "Bluesky")
        archive_path = bluesky_archive_path(archive_dir, link, dest)
        errors_path = errors_db_path(archive_path)
        prog = self._prefix(link, on_progress)
        err = self._prefix(link, on_error)
        if not link.get("did"):
            err({"type": "error", "message": "link has no account id — remove it and add it again"})
            self.error_count += 1
            return
        if mode == "latest" and scan_destination(dest)["latest_year"] is None                 and not os.path.isfile(archive_path):
            prog({"type": "info",
                  "message": "no existing media — skipping latest (run Download Everything first)"})
            return

        os.makedirs(dest, exist_ok=True)
        # Record whatever is already on disk first, so a lost or fresh archive DB
        # never re-downloads files the folder already has. Images were moved to
        # Images/<year>, where gallery-dl's own file-exists check can't see them.
        _ensure_archive(archive_path)
        try:
            sync_archive(archive_path, dest, site="bluesky")
        except Exception as e:
            prog({"type": "info", "message": f"archive sync note: {e}"})

        user, pw, pds = self._bluesky_auth
        if user and pw:
            prog({"type": "info", "message": f"signed in as @{user}"})
        config_path = build_bluesky_config(
            dest, mode=mode, year=year, username=user, password=pw,
            api_server=bsky.api_server_for(pds),
            images=self._fetch["images"], videos=self._fetch["videos"])

        runner = GalleryDlRunner(platform="bluesky")
        self._current = runner
        stats = {}
        try:
            runner.run(
                url=bsky.profile_url(link["did"]),
                config_path=config_path,
                archive_path=archive_path,
                on_progress=prog,
                on_complete=lambda d: stats.update(d),
                on_error=err,
                errors_path=errors_path,
                reset_errors=mode in ("full", "errors"),
            )
        finally:
            cleanup_config(config_path)

        if not stats.get("cancelled"):
            try:
                moved = reorganize_twitter_media(dest)
                if moved:
                    prog({"type": "info",
                          "message": f"organized {moved} image(s) into Images/<year>"})
            except Exception as e:
                prog({"type": "info", "message": f"image organize note: {e}"})
            try:
                if mode == "redownload_year":
                    sync_archive_for_year(archive_path, dest, year, site="bluesky")
                else:
                    sync_archive(archive_path, dest, site="bluesky")
            except Exception as e:
                prog({"type": "info", "message": f"archive sync note: {e}"})
        self._accumulate(stats)

    # ── helpers ──────────────────────────────────────────────────
    def _manifest_path(self, links_path, mode):
        """The external-links manifest path to hand a runner, or None to leave the
        manifest (and its "Links needing attention" panel) untouched. The user's
        "refresh external links" opt-out only applies to the two whole-library
        modes — 'latest' must still record links for the new posts it fetches, and
        'errors' doesn't re-scan post bodies. With None the runner still auto-grabs
        direct external files (recorded in the archive), it just never rewrites the
        manifest, so already-handled links aren't re-surfaced."""
        if self._refresh_links or mode not in ("full", "redownload_year"):
            return links_path
        return None

    def _prefix(self, link, cb):
        """Wrap a callback so each message is tagged with the link label."""
        label = link_label(link)
        def wrapped(data):
            d = dict(data)
            if d.get("message"):
                d["message"] = f"[{label}] {d['message']}"
            cb(d)
        return wrapped

    def _accumulate(self, stats):
        self.downloaded_count += stats.get("downloaded", 0) or 0
        self.skipped_count += stats.get("skipped", 0) or 0
        self.error_count += stats.get("errors", 0) or 0
        # A pawchive sub-run hit Cloudflare's challenge → surface it on the aggregate
        # so the UI can prompt a one-click "Reconnect pawchive".
        if stats.get("needs_cf_auth"):
            self._needs_cf_auth = True
        if stats.get("needs_simpcity_auth"):
            self._needs_simpcity_auth = True

    def _stats(self):
        return {
            "downloaded": self.downloaded_count,
            "skipped": self.skipped_count,
            "errors": self.error_count,
            "cancelled": self._cancel.is_set(),
            "needs_cf_auth": getattr(self, "_needs_cf_auth", False),
            "needs_simpcity_auth": getattr(self, "_needs_simpcity_auth", False),
        }
