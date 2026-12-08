"""Which folder each of a creator's sites downloads into.

A creator's "library sites" are the links that write into its main year folders
(<dest>/<year>/ + <dest>/Images/<year>/): pawchive services (Patreon, Fanbox,
Subscribestar, …), coomerfans services (OnlyFans, Fansly), Derpibooru and
Discord. Twitter, Bluesky, SimpCity and albums are not part of this — they
already have fixed folders of their own (Twitter/, Bluesky/, Unsorted/).

A creator ranks its sites (`site_order`). The top site owns the main folders;
every other site gets its own subfolder named after the site, with the same
layout inside — <dest>/Subscribestar/<year>/ + <dest>/Subscribestar/Images/<year>/
(and <dest>/_latest/Subscribestar/… for a Fetch Latest) — unless it is listed in
`site_shared`, which puts it in the main folders too.

The unit is the SITE, not the link: two Patreon accounts share one folder, and a
Discord channel labelled "Patreon" goes wherever Patreon goes.

A creator saved before site ranking existed has no `site_order`; every one of its
sites then shares the main folders, exactly as before (many creators mix
OnlyFans + Fansly there on purpose). Once a `site_order` is stored, a site that is
not in it (added later) gets its own folder.

Files are always looked for in every place a site's files may be — its own
folder, the main folders and the _latest staging copies of both — so moving files
between them by hand, or changing the order, never re-downloads anything.
"""

import os

# Staging folder for Fetch Latest (pawchive). Mirrors pawchive_runner.LATEST_DIRNAME
# (kept here too so this module has no engine imports).
LATEST_DIRNAME = "_latest"

# Folder (and display) name per site key. Unknown keys fall back to Title case,
# matching pawchive's filename site code, so a future pawchive service gets a
# folder named like its files ("2026.01.01 - Gumroad - …" → Gumroad/).
_FOLDER_NAMES = {
    "patreon": "Patreon",
    "fanbox": "Fanbox",
    "subscribestar": "Subscribestar",
    "onlyfans": "OnlyFans",
    "fansly": "Fansly",
    "derpibooru": "Derpibooru",
    "discord": "Discord",
}

# Discord labels that make a channel count as another site (see discord_scraper).
_DISCORD_TAGS = ("patreon", "fanbox", "onlyfans", "fansly")


def site_key(link):
    """The library site a link belongs to, or None for platforms with fixed
    folders of their own (twitter, bluesky, simpcity, album)."""
    platform = (link or {}).get("platform")
    if platform in ("pawchive", "coomerfans"):
        svc = (link.get("service") or "").strip().lower()
        return svc or None
    if platform == "derpibooru":
        return "derpibooru"
    if platform == "discord":
        tag = (link.get("tag") or "").strip().lower()
        return tag if tag in _DISCORD_TAGS else "discord"
    return None


def folder_name(key):
    """Display / folder name for a site key ('subscribestar' → 'Subscribestar')."""
    k = (key or "").strip().lower()
    return _FOLDER_NAMES.get(k) or (k.title() if k else "?")


def creator_sites(links):
    """Distinct site keys among `links`, in first-seen order."""
    out = []
    for l in links or []:
        k = site_key(l)
        if k and k not in out:
            out.append(k)
    return out


def resolve(creator):
    """The creator's sites in rank order: [{key, label, folder}], where folder is
    '' for the main folders or the subfolder name. The first is always main."""
    creator = creator or {}
    present = creator_sites(creator.get("links"))
    stored = creator.get("site_order")
    if not isinstance(stored, list):
        # Saved before ranking existed: everything shares the main folders.
        order, shared = present, set(present)
    else:
        order = [k for k in dict.fromkeys(stored) if k in present]
        order += [k for k in present if k not in order]
        shared = set(creator.get("site_shared") or [])
    out = []
    for i, k in enumerate(order):
        main = i == 0 or k in shared
        out.append({"key": k, "label": folder_name(k),
                    "folder": "" if main else folder_name(k)})
    return out


def is_legacy(creator):
    """True while the creator has never had a site order saved."""
    return not isinstance((creator or {}).get("site_order"), list)


def folder_for(creator, link):
    """'' (main folders) or the subfolder name `link`'s files go into."""
    k = site_key(link)
    if not k:
        return ""
    for s in resolve(creator):
        if s["key"] == k:
            return s["folder"]
    return ""


def clean(order, shared, links):
    """Sanitise a site order + shared list sent by the UI against the links being
    saved: unknown keys dropped, missing sites appended, the top site never
    'shared' (it IS the main folders). Returns (order, shared)."""
    present = creator_sites(links)
    norm = [str(k).strip().lower() for k in (order or []) if k]
    out = [k for k in dict.fromkeys(norm) if k in present]
    out += [k for k in present if k not in out]
    sh = {str(k).strip().lower() for k in (shared or []) if k}
    return out, [k for k in out[1:] if k in sh]


def roots(destination, creator, link):
    """Where a link's files go and where they may already be.

    Returns (library, latest, lookup): `library` is the folder that holds its
    <year>/ + Images/<year>/, `latest` the Fetch Latest staging copy of it, and
    `lookup` every other root a file of this site may sit in (the main folders,
    the site's own folder and the _latest copies of both — `latest` included), so
    an existing file is found wherever the user filed it."""
    folder = folder_for(creator, link)
    library = os.path.join(destination, folder) if folder else destination
    latest = (os.path.join(destination, LATEST_DIRNAME, folder) if folder
              else os.path.join(destination, LATEST_DIRNAME))
    cands = [latest, destination, os.path.join(destination, LATEST_DIRNAME)]
    k = site_key(link)
    if k:
        name = folder_name(k)
        cands += [os.path.join(destination, name),
                  os.path.join(destination, LATEST_DIRNAME, name)]
    seen = {os.path.normcase(library)}
    lookup = []
    for c in cands:
        n = os.path.normcase(c)
        if n not in seen:
            seen.add(n)
            lookup.append(c)
    return library, latest, lookup


def site_folders(creator):
    """Every site subfolder that may hold this creator's files (one per site,
    whether it is currently main or not), for year listings and the browser."""
    dest = (creator or {}).get("destination") or ""
    if not dest:
        return []
    return [os.path.join(dest, folder_name(k))
            for k in creator_sites((creator or {}).get("links"))]
