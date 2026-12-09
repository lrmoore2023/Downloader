# Downloader

A local pywebview desktop app (Python backend + vanilla JS frontend) that archives
media from a set of sites per "creator". Runs on Windows, stores media on a NAS.

## Run / test

```bash
start.bat                                   # builds .venv on first run, then launches
.venv/Scripts/python.exe -m pytest tests/ -q
```

**Not every suite is pytest-collected.** Four files are standalone check-style
scripts with their own `main`; `pytest tests/` collects **zero** tests from them
and will happily report all-green while they are broken. Always run them too:

```bash
.venv/Scripts/python.exe tests/test_pawchive.py               # 134 checks
.venv/Scripts/python.exe tests/test_pawchive_cf.py            # 18 checks
.venv/Scripts/python.exe tests/test_year_range.py             # 40 checks
.venv/Scripts/python.exe tests/test_coomerfans_integrity.py   # 16 checks
```

This is not hypothetical: a stale `parse_post` stub in the integrity suite shipped
broken precisely because only `pytest` was run. `pytest` is also not in
`requirements.txt` — install it separately.

## Layout

- `main.py` — pywebview entry point; builds `Api` and loads `frontend/index.html`.
- `backend/api.py` — the JS-facing API surface (every `pywebview.api.*` call) **and**
  the state store. Large; it is the main integration seam.
- `backend/creator_runner.py` — dispatcher. Maps a creator's links to per-platform
  runners and owns the fetch-prefs / track-only logic.
- `backend/<platform>_{scraper,runner,archive}.py` — one engine per site
  (pawchive, coomerfans, twitter, derpibooru, discord), plus the Albums tab
  (`album_runner`, `gofile_downloader`, `cyberdrop_dl_runner`, `filester_*`).
- `backend/rate_limit.py` — `AdaptiveThrottle`, the shared AIMD request pacer.
- **Site folders** (`backend/site_layout.py`, Configure ▸ Site folders): a creator
  ranks its *library sites* — pawchive services (Patreon/Fanbox/Subscribestar/…),
  coomerfans services, Derpibooru, Discord (a channel labelled e.g. Patreon counts
  as Patreon); one site per service, however many accounts. The top site owns
  `<dest>/<year>/` + `Images/<year>/`; each lower site writes the same layout in
  `<dest>/<Site>/` (Fetch Latest: `<dest>/_latest/<Site>/`), unless set to "Main
  folders" (`site_shared`). Stored as `site_order` / `site_shared` on the creator;
  a creator **without** `site_order` (everyone saved before this existed) keeps
  every site in the main folders — many mix OnlyFans + Fansly there on purpose.
  Once ranked, a site missing from `site_order` (added later) gets its own folder.
  Every engine also checks the main folders, the site folder and both `_latest`
  copies (`site_layout.roots` → `also_roots`) before downloading, so files the user
  moves between them, or a re-rank, never cause a re-download. Twitter/Bluesky/
  SimpCity/albums keep their fixed folders and are not ranked.
  All pawchive services of a creator share one `_pawchive_links.json`, and post
  ids are only unique per site: a post whose id another site's post already holds
  is stored as `<service>:<id>` (`PawchiveLinks._slot`; the first keeps the bare
  id, so old manifests are unchanged). The attention panels tag every item with
  `site`/`site_label` and show per-site chips when more than one site is present.
- **Move creators** (Creator bar ▸ Move…, `frontend/js/move.js`,
  `backend/creator_move.py`, `Api.start_move_creators` on the aux thread so no
  download can race it): moves one or many creators' whole folders into another
  folder (targets = the parent of every destination, or Browse), keeping each
  folder's name. Same volume → one rename (falls back to per-file renames when a
  handle blocks the folder); other volume → copy every file via `.moving` +
  size check, delete originals only once all arrived (cancel/failure removes the
  partial copy, original untouched). Existing targets merge; a same-name file
  of a different size is a conflict left in place, never overwritten. Then
  `_repoint_creator` re-keys the record to the new path (category re-derived,
  all other fields kept). Archive DBs / error stores / avatars are keyed by link
  ids and manifests + fallback archives live inside the folder, so nothing is
  re-downloaded.
- **Bluesky** (Creator tab, link platform `bluesky`, fields `did`/`handle`):
  gallery-dl's `bluesky` extractor, laid out exactly like Twitter —
  `<dest>/Bluesky/<year>/` (videos) + `Bluesky/Images/<year>/`, named
  `YYYY.MM.DD - Bluesky - <post id>_<n>.<ext>` (`build_bluesky_config`,
  `CreatorRunner._run_bluesky`). `backend/bluesky.py` holds URL parsing, the
  profile lookup and the optional sign-in. Honours the creator's Images/Videos
  checkboxes; 'latest' stops after 20 already-archived files in a row.
- **SimpCity + tracked albums** (Creator tab, **Real creators only** — destination
  under `P:\Real\…`, enforced in `resolve_link`/`save_creator` via
  `_is_real_dest`): `backend/simpcity_scraper.py` (thread URL/page parsing + link
  classification), `simpcity_archive.py` (per-thread DB), `simpcity_runner.py`
  (walk + embedded-media download), `album_track_runner.py` (bunkr/gofile/
  cyberdrop/pixeldrain/filester/turbo/goonbox albums as creator links, plus the
  review list's one-off downloads), host resolvers `turbo_host.py` /
  `goonbox_host.py`, and `http_download.py` (shared resumable download verified by
  size + MD5/ffprobe). UI: `frontend/js/simpcity.js` (the "SimpCity & albums"
  panel under the links panel) + Settings ▸ SimpCity sign-in. Link platforms
  `simpcity` and `album` (field `site`). Layout (`backend/unsorted_layout.py`):
  everything goes flat into `<dest>/Unsorted/<year>/` (videos/other) and
  `<dest>/Unsorted/Images/<year>/` (images) — **no per-site folders** (user's call);
  the site is in the filename: `YYYY.MM.DD - Simpcity - <name>` (post date, local
  time) or `YYYY.MM.DD - Bunkr - <name>` (host upload date in UTC, else the post
  date). Records store paths relative to `Unsorted`; `locate()` follows files the
  user moved by hand, and `legacy_present()` still counts files in the first
  layout (`<dest>/Simpcity/…`) so nothing is fetched twice.
- **PMV tab** (metadata only, never downloads): `backend/pmv_tracker.py` (manifests +
  the two numbering rules), `backend/pmv_runner.py` (the fetch job),
  `backend/r34video_scraper.py`, `backend/iwara_scraper.py`,
  `backend/hmvmania_scraper.py`, `backend/pmvhaven_scraper.py`, `backend/twitter_pmv.py`
  (+ its gallery-dl child `twitter_media_dump.py`; pawchive reuses
  `pawchive_scraper`), `frontend/js/pmv.js`. Api methods are the `*_pmv_*` group.
  `chrome-extension/` is a standalone MV3 extension (load unpacked) that copies
  `SITE - YYYY.MM.DD - ` from a video page, resolving the same-day count from the
  uploader's listing on click; `node tools/pmvx_check.js` runs its offline checks
  (pass a dir of saved video pages to also check the date extractors). Its second
  content script, `hub34.js` (+ `hub34.css`, 34hub.tv only), is a self-contained
  downloader: it saves the highest-resolution HLS rendition (H.264 over AV1 at
  equal height) by joining the fMP4 `init.mp4` + segments to disk. The same check
  script covers its playlist parsing.
- **PMV ▸ Latest / Check for new**: `backend/pmv_feeds.py` (each site's *followed*
  feed), `backend/pmv_check.py` (the check job: feeds → only the changed links
  through the unchanged `PmvRunner`), `frontend/js/pmv_latest.js` (the unified
  new-video list). Feeds are only hints — every tracked link is either covered by
  a readable feed or fetched directly (HMVMania, not followed, not signed in, feed
  error, walk can't reach the cutoff). Feed state (`since`, per-site last good
  check, seen ids, pending, untracked) is `<pmv root>/_feed_state.json`; nothing
  before `since` (the day it was switched on) is backfilled. Sign-ins:
  `backend/site_login.py` (pawchive window), a PMVHaven API key, and for
  rule34video — **one session per account**, so the app can't log in itself —
  the extension popup hands Chrome's session to `backend/ext_bridge.py`
  (127.0.0.1:47834, `chrome-extension://` Origin only). Probe feeds read-only with
  `tools/pmv_feed_probe.py`. **A site that is down never stalls a check**:
  `backend/site_health.py` (`SiteHealth`, one per run, shared by the feed phase
  and `PmvRunner`) trips a site on a connection failure (or two HTTP 5xx/429
  link failures in a row; a feed failure is only one strike), after which its
  remaining links are skipped at once with a recorded error — so they are
  fetched again next check — and the other sites carry on.
- `frontend/js/` — `app.js` (shell/stats), `creators.js` (creator panel + URL panel +
  `switchView`), `overlays.js` (Configure/Settings dialogs), `album.js`, `dupes.js`,
  `pmv.js`, `pmv_latest.js`. The PMV tab is the first and default view (it opens on
  Latest); Creator is second.
- **Themes / design tokens**: `css/tokens.css` (spacing, type, motion, shape defaults,
  and the list of semantic tokens every theme must define) → `css/themes/<id>.css`
  (`brutalist` = default, monochrome; `studio` = the original look — both light +
  dark; `neon` dark-only, `nursery` light-only — keyed off `data-theme` /
  `data-mode` on `<html>`; single-mode themes lock the Mode control) → `main.css` / `layout.css` /
  `components.css`, which use tokens only — no colour literals. `js/theme.js` holds
  the theme registry + Settings ▸ Appearance picker; the choice persists as
  `ui_theme` / `ui_mode` / `ui_motion` in `app_state.json`. pywebview runs private
  (no lasting localStorage), so `main.py` writes the saved choice to
  `frontend/js/theme-pref.js` (gitignored) before launch and sets the window
  background from it — no flash of the default theme. New theme = one CSS file,
  a `<link>` in `index.html`, a `THEMES` entry, and a `THEME_BACKGROUNDS` row
  (+ `THEME_FIXED_MODE` if single-mode). Theme display fonts (Unbounded, Fredoka,
  Nunito — SIL OFL, latin subset) live in `frontend/fonts/`.
  `js/ui.js` owns dialog open/close (focus trap + return), busy buttons
  (`UI.busy`) and tab-strip keyboard handling — use it rather than toggling
  `.visible` by hand.

## State model

- `app_state.json` at the repo root is the **single** creator index + settings.
  Gitignored (it holds NAS paths and personal history).
- `app_state.backups/` holds rolling snapshots, written on every creator-index
  change and pruned to 40. `recover_from_backup()` restores from these.
  A single file must never be the point of failure — this exists because a bad
  read once silently wiped all 78 creators.
- **Archive DBs live in `archive_dir`** (a NAS folder), *not* in the destination.
  They are the per-creator "already downloaded" record: one SQLite file per
  creator. Losing them means re-downloading everything; losing `app_state.json`
  only loses the creator list. Keep that distinction in mind.
- A track-only creator has a blank destination, a generated `tc_` id, and keeps
  its manifests under `<archive_dir>/tracked/<id>/`.
- **PMV creators** are a separate registry (`pmv_creators`, generated `pc_` ids,
  snapshotted + NAS-mirrored like `creators`). Each site link owns one JSON
  manifest at `<archive_dir>/pmv/<pc_id>/<platform>_<user_id>.json`
  (`pawchive_<service>_<id>` for pawchive; `<app>/.pmv/` when no archive dir) holding
  every listed video, its catalogue number and the ✓/✗ status. Numbers are the
  user's filename contract: rule34video/iwara/hmvmania/pmvhaven are **locked**
  (append-only, a deleted video keeps its slot), pawchive is **chronological**
  (recomputed by date every walk because it back-fills old posts; posts can be
  marked "not counted" / `excluded`). **Prefixes are dated and site-first on every
  site**: `Name - R34 - 2026.06.20 - ` (pawchive's code = origin service, Patreon /
  Fanbox, never "Pawchive"); the number is only a rank and only stands in for a
  video whose date isn't known yet. Two or more uploads on the same day take
  that day's running count (`… - 2026.06.20 02 - `, oldest first) so their order
  survives; the count includes every dated item, gone or excluded, so it doesn't
  move and the extension derives the same number. `iwara_email/iwara_password/iwara_token` are credentials — never in
  the NAS payload. Probe numbering read-only with `tools/pmv_probe.py <url>`.
- **SimpCity thread DBs** are `<archive_dir>/simpcity_<thread_id>.db` (+ `.errors.db`):
  walk state, every post, every embedded file (`media`, key `<host>:<ref>`) and
  every external link with the user's review decision (`pending/dismissed/
  downloaded/tracked`) and liveness. **Tracked albums** each get
  `<archive_dir>/album_<site>_<id>.db` (files fetched by host file id, title,
  `alive`, `dead_since`, `unreachable_since`/`fail_streak`). Both are keyed only
  by the site's own ids, so re-adding never re-downloads. cyberdrop-dl's history
  for tracked albums lives in `<archive_dir>/_engines/cyberdrop/`. SimpCity
  cookies + UA (`simpcity_cookies_path`, `simpcity_user_agent`) are credentials.
- **The creator index is also mirrored off-machine** to
  `<archive_dir>/.state-backups/` on every index change (last 20, written on a
  daemon thread so a slow NAS never stalls a save). `app_state.json` used to live
  only on the app's own drive, and when that drive died the index went with it
  while every archive DB survived. `recover_from_backup()` reads these too, so a
  fresh install with an empty index can rebuild from the NAS alone. These
  snapshots carry **no credentials** — the archive dir is a shared network share.
  The API keys/tokens (`NAS_KEY_FIELDS`: derpibooru + pmvhaven keys, Discord
  token, iwara login/token) go separately into one **plain** file,
  `.state-backups/api_keys.json` (user's choice, 2026-11-02, knowing the share is
  shared). It is only ever updated with non-empty values, so a fresh install
  can't blank it before recovering; `recover_from_backup()` fills blank keys
  only. Cookie jars are not copied (session-bound, they expire).

### Re-adding a creator never re-downloads

Archive DB paths are derived from `archive_dir` + platform + service + user_id
(`cf_archive_path` / `pawchive_archive_path` in `creator_runner.py`) — never from
the creator id, name, or when the record was created. So pointing a brand-new
creator record at an existing folder with the same link resolves to the same DB
and the same `.errors.db` sidecar: downloads are skipped and dismissed errors
stay dismissed. Checked-off external links live in `_pawchive_links.json` in the
**destination folder**, so they survive too as long as the folder is the same.

## Standing rules

1. **Verify empirically.** For download bugs, write a read-only probe script using
   the app's own `make_session()` (so curl_cffi impersonation matches) and
   characterise the live site *before* editing. Plausible-but-wrong guesses have
   cost real time here. Don't assume a 403 is what it looks like.
2. **Never skip a file that can be downloaded.** Large, slow, needs retries or
   resume — still download it. Only genuinely absent files may be recorded as
   errors. Fixes should be general (all creators, all file types: images, videos,
   rars, zips), not narrowed to the one reported failure.
3. **Don't let one file be a single point of failure.** Back up on every change.

## Site gotchas

- **rule34video** (PMV tab) — KVS engine. Listing pages are async blocks
  (`?mode=async&function=get_block&block_id=list_videos_uploaded_videos&from_videos=NN`,
  8 per page, newest first) and a page past the end is a **404**, which is the
  clean end signal, not an error. Exact date + best quality (`'4k'`) are only on
  the video page, fetched once per new video.
- **iwara** (PMV tab) — public JSON API (`api.iwara.tv/profile/<user>`,
  `/videos?user=<uuid>&sort=date&page=N&limit=50`), 0-based pages, stop at
  `count`. Login is optional: `POST /user/login` → 3-week user JWT, `POST
  /user/token` → 1-hour access token; on 401 the walk degrades to anonymous.
  **iwara.ai** (AI-only sister site, platform `iwara_ai`, code `IwaraAI`) has no
  API host of its own: it is the same `api.iwara.tv` with `X-Site: www.iwara.ai`
  (`iw.make_session("iwara_ai")`), which swaps every listing to the .ai videos
  (measured 2026-11-14: one account, 51 on .tv vs a disjoint 11 on .ai), so an .ai
  link is its own manifest (`iwara_ai_<uuid>`). Accounts and the login are shared;
  a .tv token unlocks .ai's members-only videos. Not feed-covered (fetched every check).
- **hmvmania** (PMV tab) — WordPress; `/wp-json`, `?rest_route=` and admin-ajax
  are 403'd by a Cloudflare WAF rule for non-browsers, but the author **RSS feed**
  is not: `/author/<slug>/feed/?post_type=video[&paged=N]` (10/page, page 1 has no
  `paged`, past the end = 404 with a "Page not found" channel; the channel title
  carries "Page N of M"). Titles come prefixed "[Author] " — stripped.
- **pmvhaven** (PMV tab) — Nuxt; public JSON: `/api/users/<24-hex id>` and
  `/api/videos?uploader=<id>&limit=100&page=N` (1-based, `pagination.hasNext`).
  Video page = `/video/<slugified title>_<oldId or _id>`. A `/profile/<username>`
  URL is resolved to the id from the page's `__NUXT_DATA__` payload. Documented
  API at `/api/openapi.json`; personal keys (`Authorization: Bearer pmvh_…`) unlock
  `/api/notifications` (type `new_video`: `sender._id` + `video`; `PUT` with
  `notificationIds` marks read) and `/api/users/<me>/subscriptions` (`data[].id`;
  me = `/api/user/profile` → `data.userId`).
- **Followed feeds** (PMV ▸ Check for new) — iwara: `/videos?subscribed=true&sort=date`
  (token; full history, newest first), following `/user/<me>/following`.
  rule34video: `/my/subscriptions/` async block `list_videos_videos_from_my_subscriptions`
  (`from=NN`, 24/page, 404 past the end); cards have **no uploader and only a
  relative date**, so a never-seen video's page is read once for its uploader;
  followed members = block `list_members_subscriptions_my_subscriptions`.
  pawchive: `/api/v1/account/favorites?type=artist` (signed in; every favourite in
  one response) — `updated` = new content, `last_imported` = last import run; the
  public `/api/v1/<svc>/user/<id>/profile` carries `updated` too.
  pmvhaven: notifications are **not** a coverage signal — measured 2026-10-14,
  27 of 34 uploads from followed creators never produced one, and clearing
  deletes them. Each tracked link is instead head-checked
  (`/api/videos?uploader=<id>&limit=3&sort=-uploadDate`, public, no key) and
  fetched only if an id is unknown; uploads only ever go on top, so that is
  exact. Notifications just surface untracked uploaders. The API allows 120
  requests/window (`X-RateLimit-Remaining`, `X-RateLimit-Reset` in epoch ms);
  `pmvhaven_scraper._get` waits out the window instead of spending the last few.
- **X / Twitter** (PMV tab) — `x.com/<user>/media` (GraphQL `UserMedia`) is
  members-only: a guest gets 404 → gallery-dl "AuthRequired: authenticated
  cookies needed" (measured 2026-10-25). Uses the Settings ▸ Twitter cookies
  (`cookies_path`, else `cookies_browser`). Walked by gallery-dl in a child
  process streaming JSON lines (killable: cancel, or 180 s of silence), with
  `ratelimit: abort` — gallery-dl's default waits up to 15 min inside a check.
  Only `type == "video"` files count (photos, `animated_gif`, text skipped).
  Numbering is **chronological** (so ∅ works); `latest` stops after 20 tweets in a
  row at or below the newest known id. Keyed by the lowercase handle.
  Creator avatars: gallery-dl's `x.com/<user>/info` (one request, same cookies,
  child process `twitter_profile_dump.py`), else `api.fxtwitter.com/<user>`
  (anonymous; 404s some accounts). **unavatar.io is dead for X** — since 2026-11
  it returns X's generic "See what's happening" card for every handle; that
  image's MD5 is rejected so it is never cached.
- **pawchive** — the API is behind a Cloudflare JS challenge; only `file.pawchive.pw`
  is not. The in-app solve is Settings ▸ Pawchive ▸ Connect, which captures
  `cf_clearance` + the browser UA (`backend/pawchive_cf.py`). `cf_clearance` is
  IP+UA-bound and expires. A CF 403 is classified `needs_cf_auth`, not "not retriable".
- **coomerfans** — the HTML host (not the media CDN) runs a scoring bot-guard:
  `X-Bg-Score` / `X-Bg-Decision` on every response, 503 challenge past ~1.0. The
  score is a slowly-decaying *budget*, not a rate gate, so there is no safe fixed
  rate — `AdaptiveThrottle.on_score` widens the interval as the score climbs and
  idles near the top. The User-Agent was never the cause. The CDN is unguarded, so
  don't throttle downloads.
- **simpcity.cr** — XenForo 2.3 behind DDoS-Guard. **Threads are members-only**: a
  guest gets 403 "Access Forbidden" on every `/threads/` URL (the index is public),
  so everything runs on the Settings ▸ SimpCity sign-in (login form has a Turnstile
  captcha → in-app window). Signed-in is read from `<html data-logged-in="true">`;
  the cookie prefix (`data-cookie-prefix`) is rotated, so never key on cookie names.
  DDoS-Guard cookies are UA-bound → the UA is kept with the jar. cyberdrop-dl
  paces it at 1 request / 20 s; we measured 11 pages at a 4 s pace with no pushback;
  pages go through `AdaptiveThrottle`. Probe a thread read-only with
  `tools/simpcity_probe.py <url> --pages 1,11 [--raw]`. Real post markup (measured
  on a full 11-page thread): turbo videos are `iframe.saint-iframe` `/embed/<id>`;
  goonbox images are `img.bbImage` thumbs inside `<a href=goonbox.cr/img/<id>>`, older
  ones bare `simpN.cuckcapital.cr/images3/x.md.png` (drop `.md.` → original);
  `cyberdrop.cr/e/<id>` iframes (api.cyberdrop.cr `file/info` + `file/auth`);
  `pbs.twimg.com/media/<id>?format=` images (`name=orig`); redgifs `/ifr/<id>`
  (temp-token API, CDN needs a redgifs Referer); old posts carry unrendered
  `[MEDIA=saint_vid]<id>[/MEDIA]` in hrefs — saint ids resolve on turbo. External
  links are `/redirect/?to=<base64>&m=b64`; link previews are
  `.bbCodeBlock--unfurl[data-url]` whose images are site logos, not content.
- **turbo.cr** (SimpCity's video host, ex-saint) — the altcha proof-of-work only
  gates the page button: `GET /api/sign?v=<id>` returns a signed, Range-capable CDN
  URL anonymously. The `/d/<id>` page prints the exact size, MD5 and upload date.
- **goonbox.cr** (SimpCity's image host, ex-jpg5/6) — pages are a Cloudflare
  challenge, the Laravel API isn't: `GET /sanctum/csrf-cookie`, then
  `/api/images/<id>` with `X-XSRF-TOKEN` → `original_url` on `simpN.cuckcapital.cr`.
  Posts embed the thumbnail inside `<a href="goonbox.cr/img/<id>">`.
- **bunkr** — native engine `backend/bunkr_host.py` (cyberdrop-dl no longer used for
  bunkr). Measured 2026-10-18: `/a/<id>?advanced=1` embeds `window.albumFiles` (id,
  original name, exact size, upload time UTC); a lone `/f/` page has the dl id
  (`dl.bunkr.cr/file/<id>`) but no date — the CDN's `Last-Modified` equals the upload
  time. `POST dl.bunkr.cr/api/_001_v2 {"id": "<id>"}` (**string** id; an int is "400
  Invalid JSON payload") + `glb-apisign.cdn.cr/sign?path=` give the signed CDN URL.
  **A CDN node serves two downloads per client; the third gets an instant 503** — the
  engine caps per node (`NodeLimiter`) and waits out 503s. Cold storage: files served
  from `psu.scdn.st` take 1–11 s to the first byte and their first full transfer can be
  very slow (68 MB took 146 s cold, 9 s warm); the engine warms each file, waits
  patiently, and re-tries files that won't start in later passes (`COLD_ROUNDS`). A
  removed album/file is a clean 404 in 0.1 s; during outages (2026-10-17) requests time
  out/5xx instead — never "gone". cyberdrop-dl's state must stay off the NAS: its
  SQLite schema setup there took 41 s and its log writer broke, silencing progress.
- **gofile** — the website-token salt rotates; when every listing returns
  `error-notPremium` it's the salt (check the bundled gallery-dl/cyberdrop-dl
  `gofile.py`). Account creation is rate-limited (429), so the guest token is
  persisted in `.gofile_token.json`.
- **Bluesky** — measured 2026-11-07: the public AppView serves a profile's
  `posts_with_media` feed **anonymously, `porn`-labelled posts included**; blobs
  (images, and videos as the original uploaded mp4) come from the account's PDS
  via `getBlob`. Sign-in (handle + **app password**, `bluesky_username` /
  `bluesky_app_password` / `bluesky_pds`, credentials) is optional. bsky.app has
  **no auth cookies** — its session is in localStorage `BSKY_STORAGE`
  (`session.accounts[]`, `currentAccount`). The extension's "Send Bluesky
  sign-in" sends that session's short-lived `accessJwt`, and the app uses it once
  to create its own app password named "Downloader" (revoking an older one of that
  name). Never use the browser's `refreshJwt`: refresh tokens rotate on use, so
  that would sign Chrome out. gallery-dl's login cache is off (`cache.file: null`)
  because it keeps a refresh token for 84 days and never falls back to the
  password once that token is revoked. Archive DB = `<archive_dir>/bluesky_<did>.db`
  (keyed by DID, since handles change), entries `bluesky_<post id>_<n>`, rebuilt
  from filenames on disk before every run.
- Availability on pawchive is `preview_state` (`scraped` = present, `pending` =
  not imported yet), **not** `has_full`.

## Git

Commit and push as work completes — do not wait to be asked. After each
self-contained change that is verified (tests run, including the standalone
suites above), stage it, write a descriptive commit message explaining *why*, and
`git push`. Prefer several focused commits over one large one.

**Do not add any Claude/AI attribution to commits** — no `Co-Authored-By: Claude`
trailer, no "generated with" line, nothing in the message body. Commits are
authored as `lrmoore2023 <lrmoore2023@users.noreply.github.com>`.

`main` is the trunk and is what to work on. Never commit `app_state.json`,
`*_cookies.txt`, or anything else in `.gitignore` — it is personal data.

**The GitHub repo is public.** Never push the archive DBs, the creator index, or
anything else naming a creator or a downloaded file. The archive dir records
every tracked account and every filename downloaded; publishing it would be
permanent and world-readable. Durable copies of that data belong on the NAS (see
the mirror above), not in git. Code only.
