"""Site ranking: which folder each of a creator's library sites downloads into.

The top-ranked site owns <dest>/<year>/ + Images/<year>/; a lower-ranked site gets
<dest>/<Site>/ with the same layout (and _latest/<Site>/ on Fetch Latest) unless
it is set to share the main folders. Creators saved before ranking existed keep
every site in the main folders. Files are found wherever they sit, so moving them
between folders (or re-ranking) never re-downloads anything.
"""

import os
import threading
from datetime import datetime, timezone

import pytest

from backend import api, creator_runner, site_layout
from backend.coomerfans_runner import CoomerfansRunner
from backend.coomerfans_scraper import target_path
from backend.library_import import _creator_folder
from backend.pawchive_runner import PawchiveRunner
from backend.pawchive_scraper import build_filename, site_code

FANBOX = {"platform": "pawchive", "service": "fanbox", "user_id": "1",
          "url": "https://pawchive.pw/fanbox/user/1"}
SUBSTAR = {"platform": "pawchive", "service": "subscribestar", "user_id": "soap",
           "url": "https://pawchive.pw/subscribestar/user/soap"}
PATREON_A = {"platform": "pawchive", "service": "patreon", "user_id": "2",
             "url": "https://pawchive.pw/patreon/user/2"}
PATREON_B = {"platform": "pawchive", "service": "patreon", "user_id": "3",
             "url": "https://pawchive.pw/patreon/user/3"}
ONLYFANS = {"platform": "coomerfans", "service": "onlyfans", "user_id": "of"}
FANSLY = {"platform": "coomerfans", "service": "fansly", "user_id": "fs"}
TWITTER = {"platform": "twitter", "username": "x"}
DT = datetime(2026, 5, 1, tzinfo=timezone.utc)


# ── naming ──────────────────────────────────────────────────────────

def test_subscribestar_prefix_and_folder_name():
    assert site_code("subscribestar") == "Subscribestar"
    assert build_filename(DT, "subscribestar", "a.png") == "2026.05.01 - Subscribestar - a.png"
    assert site_layout.folder_name("subscribestar") == "Subscribestar"
    assert site_layout.folder_name("onlyfans") == "OnlyFans"
    # A future pawchive service gets a folder named like its filename code.
    assert site_layout.folder_name("gumroad") == site_code("gumroad") == "Gumroad"


def test_site_keys():
    assert site_layout.site_key(SUBSTAR) == "subscribestar"
    assert site_layout.site_key(ONLYFANS) == "onlyfans"
    assert site_layout.site_key({"platform": "derpibooru"}) == "derpibooru"
    assert site_layout.site_key({"platform": "discord"}) == "discord"
    # A channel labelled Patreon goes wherever Patreon goes.
    assert site_layout.site_key({"platform": "discord", "tag": "patreon"}) == "patreon"
    for fixed in (TWITTER, {"platform": "bluesky"}, {"platform": "simpcity"},
                  {"platform": "album"}):
        assert site_layout.site_key(fixed) is None
    # Two accounts on one site are one site.
    assert site_layout.creator_sites([PATREON_A, TWITTER, PATREON_B, FANBOX]) == \
        ["patreon", "fanbox"]


# ── resolve ─────────────────────────────────────────────────────────

def _folders(creator):
    return [(s["key"], s["folder"]) for s in site_layout.resolve(creator)]


def test_legacy_creator_keeps_every_site_in_main_folders():
    c = {"destination": "D", "links": [FANSLY, ONLYFANS, TWITTER]}
    assert site_layout.is_legacy(c)
    assert _folders(c) == [("fansly", ""), ("onlyfans", "")]
    assert site_layout.folder_for(c, ONLYFANS) == ""


def test_ranked_creator_top_site_main_others_own_folder():
    c = {"destination": "D", "links": [FANBOX, SUBSTAR], "site_order": ["fanbox"],
         "site_shared": []}
    # subscribestar isn't in the stored order (added later) → own folder.
    assert _folders(c) == [("fanbox", ""), ("subscribestar", "Subscribestar")]
    # Re-ranked: subscribestar on top owns the main folders, fanbox moves out.
    c["site_order"] = ["subscribestar", "fanbox"]
    assert _folders(c) == [("subscribestar", ""), ("fanbox", "Fanbox")]
    # Shared: fanbox stays in the main folders too.
    c["site_shared"] = ["fanbox"]
    assert _folders(c) == [("subscribestar", ""), ("fanbox", "")]
    # Twitter is never ranked.
    assert site_layout.folder_for(c, TWITTER) == ""


def test_clean_sanitises_ui_payload():
    order, shared = site_layout.clean(
        ["SUBSCRIBESTAR", "gone", "subscribestar"], ["subscribestar", "fanbox", "x"],
        [FANBOX, SUBSTAR, TWITTER])
    assert order == ["subscribestar", "fanbox"]      # dupes/unknown dropped, missing appended
    assert shared == ["fanbox"]                      # top is never 'shared'


def test_roots_for_sub_and_main_sites():
    dest = os.path.join("P", "Artist")
    c = {"destination": dest, "links": [FANBOX, SUBSTAR], "site_order": ["fanbox", "subscribestar"]}
    lib, latest, lookup = site_layout.roots(dest, c, SUBSTAR)
    assert lib == os.path.join(dest, "Subscribestar")
    assert latest == os.path.join(dest, "_latest", "Subscribestar")
    # Main folders (and their _latest) are searched too, so hand-moved files count.
    assert lookup == [latest, dest, os.path.join(dest, "_latest")]
    lib, latest, lookup = site_layout.roots(dest, c, FANBOX)
    assert lib == dest and latest == os.path.join(dest, "_latest")
    # A main site still looks in its own-name folder (it may have been ranked lower before).
    assert os.path.join(dest, "Fanbox") in lookup and dest not in lookup


# ── engines find files wherever they were filed ─────────────────────

def _touch(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").close()


def test_pawchive_finds_hand_moved_file_in_main_folders(tmp_path):
    dest = str(tmp_path)
    c = {"destination": dest, "links": [FANBOX, SUBSTAR], "site_order": ["fanbox"]}
    lib, latest, lookup = site_layout.roots(dest, c, SUBSTAR)
    r = PawchiveRunner()
    r._set_roots(lib, "latest", latest, lookup)
    assert r._write_root == os.path.join(dest, "_latest", "Subscribestar")
    assert r._destination == os.path.join(dest, "Subscribestar")
    fn = "2026.05.01 - Subscribestar - a.png"
    assert r._find_on_disk("image", DT, fn) is None
    _touch(target_path(dest, "image", DT, fn))           # user dragged it into Images/2026
    assert r._find_on_disk("image", DT, fn) == target_path(dest, "image", DT, fn)


def test_pawchive_finds_file_left_in_old_site_folder_after_rerank(tmp_path):
    dest = str(tmp_path)
    c = {"destination": dest, "links": [FANBOX, SUBSTAR],
         "site_order": ["subscribestar", "fanbox"]}
    fn = "2026.05.01 - Subscribestar - b.mp4"
    _touch(target_path(os.path.join(dest, "Subscribestar"), "video", DT, fn))
    lib, latest, lookup = site_layout.roots(dest, c, SUBSTAR)   # now the main site
    r = PawchiveRunner()
    r._set_roots(lib, "full", latest, lookup)
    assert r._write_root == dest
    assert r._find_on_disk("video", DT, fn)


def test_pawchive_default_roots_unchanged(tmp_path):
    r = PawchiveRunner()
    r._set_roots(str(tmp_path), "latest")
    assert r._write_root == os.path.join(str(tmp_path), "_latest")
    assert r._roots == [r._write_root, str(tmp_path)]


def test_coomerfans_on_disk_checks_also_roots(tmp_path):
    dest = str(tmp_path)
    r = CoomerfansRunner()
    r._destination = os.path.join(dest, "OnlyFans")
    r._also_roots = [dest]
    fn = "2026.05.01 - OF - x.jpg"
    assert r._on_disk("image", DT, fn) is None
    _touch(target_path(dest, "image", DT, fn))
    assert r._on_disk("image", DT, fn) == target_path(dest, "image", DT, fn)


# ── dispatcher hands the engine the right roots ─────────────────────

class _FakePawchive:
    calls = []

    def __init__(self, *a, **k):
        pass

    def run(self, **kw):
        _FakePawchive.calls.append(kw)
        kw["on_complete"]({})


def _dispatch(monkeypatch, tmp_path, creator, mode="full"):
    _FakePawchive.calls = []
    monkeypatch.setattr(creator_runner, "PawchiveRunner", _FakePawchive)
    cr = creator_runner.CreatorRunner()
    log = []
    cr.run(creator, "everything", mode, None, str(tmp_path / "arch"), None, None,
           log.append, lambda s: None, log.append)
    return {c["creator_url"]: c for c in _FakePawchive.calls}, log


def test_dispatch_places_lower_ranked_site_in_its_folder(monkeypatch, tmp_path):
    dest = str(tmp_path / "Artist")
    os.makedirs(tmp_path / "arch")
    creator = {"destination": dest, "links": [FANBOX, SUBSTAR], "site_order": ["fanbox"]}
    calls, log = _dispatch(monkeypatch, tmp_path, creator)
    assert calls[FANBOX["url"]]["destination"] == dest
    sub = calls[SUBSTAR["url"]]
    assert sub["destination"] == os.path.join(dest, "Subscribestar")
    assert sub["latest_root"] == os.path.join(dest, "_latest", "Subscribestar")
    assert dest in sub["also_roots"]
    assert any("site folder: Subscribestar" in (e.get("message") or "") for e in log)


def test_dispatch_legacy_creator_unchanged(monkeypatch, tmp_path):
    dest = str(tmp_path / "Artist")
    os.makedirs(tmp_path / "arch")
    calls, _ = _dispatch(monkeypatch, tmp_path,
                         {"destination": dest, "links": [PATREON_A, FANBOX]})
    assert {c["destination"] for c in calls.values()} == {dest}


def test_scope_selects_any_pawchive_service():
    links = [FANBOX, SUBSTAR, TWITTER]
    assert creator_runner.filter_links(links, "subscribestar") == [SUBSTAR]
    assert creator_runner.filter_links(links, "pawchive") == [FANBOX, SUBSTAR]
    assert creator_runner.filter_links(links, "nonsense") == []


# ── library import ──────────────────────────────────────────────────

def test_import_maps_site_subfolder_to_creator_folder():
    artist = os.path.join("P", "Artist")
    assert _creator_folder(os.path.join(artist, "Subscribestar"), "subscribestar") == artist
    assert _creator_folder(artist, "subscribestar") == artist
    assert _creator_folder(None, "patreon") is None


# ── Api: save / get ─────────────────────────────────────────────────

@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "STATE_FILE", str(tmp_path / "app_state.json"))
    monkeypatch.setattr(api, "STATE_BACKUP_DIR", str(tmp_path / "app_state.backups"))
    monkeypatch.setattr(api, "APP_DIR", str(tmp_path))
    a = api.Api.__new__(api.Api)          # skip __init__ (no MediaServer/window)
    a._state_lock = threading.Lock()
    return a


def test_save_creator_stores_ranking_and_get_creator_resolves_it(app, tmp_path):
    dest = str(tmp_path / "Furry" / "Artist")
    res = app.save_creator({"destination": dest,
                            "links": [{"url": FANBOX["url"]}, {"url": SUBSTAR["url"]}],
                            "site_order": ["fanbox", "subscribestar"], "site_shared": []})
    rec = app.load_state()["creators"][res["id"]]
    assert rec["site_order"] == ["fanbox", "subscribestar"] and rec["site_shared"] == []
    sites = app.get_creator(res["id"])["sites"]
    assert [(s["key"], s["folder"]) for s in sites] == [("fanbox", ""),
                                                        ("subscribestar", "Subscribestar")]
    # A save without a ranking (non-UI caller) carries it forward.
    app.save_creator({"id": res["id"], "destination": dest,
                      "links": [{"url": FANBOX["url"]}, {"url": SUBSTAR["url"]}]})
    assert app.load_state()["creators"][res["id"]]["site_order"] == ["fanbox", "subscribestar"]


def test_save_creator_leaves_legacy_creator_unranked(app, tmp_path):
    dest = str(tmp_path / "Real" / "Model")
    res = app.save_creator({"destination": dest,
                            "links": [{"url": PATREON_A["url"]}, {"url": FANBOX["url"]}]})
    rec = app.load_state()["creators"][res["id"]]
    assert "site_order" not in rec
    assert all(s["folder"] == "" for s in app.get_creator(res["id"])["sites"])


def test_creator_years_include_site_folders(app, tmp_path):
    dest = str(tmp_path / "Furry" / "Artist")
    res = app.save_creator({"destination": dest,
                            "links": [{"url": FANBOX["url"]}, {"url": SUBSTAR["url"]}],
                            "site_order": ["fanbox", "subscribestar"]})
    os.makedirs(os.path.join(dest, "Subscribestar", "Images", "1999"))
    assert 1999 in app.get_creator_years(res["id"])


# ── attention panels: posts from different sites stay apart ─────────

from backend.pawchive_links import PawchiveLinks, make_key  # noqa: E402


def _post(service, pid, url):
    return {"post_id": pid, "service": service, "title": f"{service} {pid}",
            "url": f"https://pawchive.pw/{service}/user/u/post/{pid}", "dt": DT,
            "content_html": "", "media": [],
            "external_links": [{"url": url, "label": "", "host": "mega.nz", "kind": "manual"}]}


def test_same_post_id_on_two_sites_does_not_overwrite(tmp_path):
    m = PawchiveLinks(str(tmp_path / "_pawchive_links.json"))
    m.upsert_post(_post("fanbox", "123", "https://mega.nz/a"))
    m.upsert_post(_post("subscribestar", "123", "https://mega.nz/b"))
    pend = {i["url"]: i for i in m.pending()}
    assert set(pend) == {"https://mega.nz/a", "https://mega.nz/b"}
    assert pend["https://mega.nz/a"]["service"] == "fanbox"
    assert pend["https://mega.nz/b"]["service"] == "subscribestar"
    # Re-running either site lands in the same slot (stable), and check-offs stick.
    sub_key = pend["https://mega.nz/b"]["key"]
    assert m.mark_resolved(sub_key)
    m2 = PawchiveLinks(str(tmp_path / "_pawchive_links.json"))
    m2.upsert_post(_post("subscribestar", "123", "https://mega.nz/b"))
    m2.upsert_post(_post("fanbox", "123", "https://mega.nz/a"))
    assert m2.is_resolved("123", "https://mega.nz/b", "subscribestar")
    assert not m2.is_resolved("123", "https://mega.nz/a", "fanbox")
    assert [i["url"] for i in m2.pending()] == ["https://mega.nz/a"]
    # The first site keeps the bare key — existing manifests are unchanged.
    assert make_key("123", "https://mega.nz/a") == pend["https://mega.nz/a"]["key"]


def test_pending_links_tagged_with_site(app, tmp_path):
    dest = str(tmp_path / "Furry" / "Artist")
    res = app.save_creator({"destination": dest,
                            "links": [{"url": FANBOX["url"]}, {"url": SUBSTAR["url"]}]})
    m = PawchiveLinks(os.path.join(dest, "_pawchive_links.json"))
    m.upsert_post(_post("fanbox", "1", "https://mega.nz/a"))
    m.upsert_post(_post("subscribestar", "2", "https://mega.nz/b"))
    items = app.list_pending_links(res["id"])["items"]
    assert {(i["site"], i["site_label"]) for i in items} == \
        {("fanbox", "Fanbox"), ("subscribestar", "Subscribestar")}


def test_source_labels():
    assert api.Api._source("pawchive", "subscribestar") == ("subscribestar", "Subscribestar")
    assert api.Api._source("coomerfans", "onlyfans") == ("onlyfans", "OnlyFans")
    assert api.Api._source("twitter") == ("twitter", "Twitter")
    assert api.Api._source("simpcity") == ("simpcity", "SimpCity")
