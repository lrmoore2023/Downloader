/* ── Overlays: Configure Links + Settings ──────────────────────── */

// ── Global settings (mirrors app_state.json) ───────────────────

const Settings = {
    archiveDir: '',
    libraryRoot: '',
    concurrency: 5,
    pawConcurrency: 6,
    cookiesPath: '',
    cookiesBrowser: '',
    authMethod: 'file',
    derpibooruApiKey: '',
    derpibooruFilterId: '56027',
    discordToken: '',
    discordTokenType: 'user',
    iwaraEmail: '',
    iwaraPassword: '',
    blueskyUsername: '',
    blueskyPassword: '',
};

function loadSettingsFromState(state) {
    Settings.archiveDir = state.archive_dir || '';
    Settings.libraryRoot = state.library_root || '';
    Settings.concurrency = state.cf_concurrency || 5;
    Settings.pawConcurrency = state.pawchive_concurrency || 6;
    Settings.cookiesPath = state.cookies_path || '';
    Settings.cookiesBrowser = state.cookies_browser || '';
    Settings.authMethod = state.auth_method || 'file';
    Settings.derpibooruApiKey = state.derpibooru_api_key || '';
    Settings.derpibooruFilterId = state.derpibooru_filter_id || '56027';
    Settings.discordToken = state.discord_token || '';
    Settings.discordTokenType = state.discord_token_type || 'user';
    Settings.iwaraEmail = state.iwara_email || '';
    Settings.iwaraPassword = state.iwara_password || '';
    Settings.pmvhavenKey = state.pmvhaven_api_key || '';
    Settings.blueskyUsername = state.bluesky_username || '';
    Settings.blueskyPassword = state.bluesky_app_password || '';

    document.getElementById('setArchiveDir').value = Settings.archiveDir;
    document.getElementById('setLibraryRoot').value = Settings.libraryRoot;
    document.getElementById('setConcurrency').value = Settings.concurrency;
    document.getElementById('setConcurrencyVal').textContent = `${Settings.concurrency} downloads at once`;
    const pawEl = document.getElementById('setPawConcurrency');
    if (pawEl) {
        pawEl.value = Settings.pawConcurrency;
        document.getElementById('setPawConcurrencyVal').textContent = `${Settings.pawConcurrency} downloads at once`;
    }
    const dbKeyEl = document.getElementById('setDerpiApiKey');
    if (dbKeyEl) dbKeyEl.value = Settings.derpibooruApiKey;
    const dcTokEl = document.getElementById('setDiscordToken');
    if (dcTokEl) dcTokEl.value = Settings.discordToken;
    const dcTypeEl = document.getElementById('setDiscordTokenType');
    if (dcTypeEl) dcTypeEl.value = Settings.discordTokenType;
    const iwEmailEl = document.getElementById('setIwaraEmail');
    if (iwEmailEl) iwEmailEl.value = Settings.iwaraEmail;
    const iwPassEl = document.getElementById('setIwaraPassword');
    if (iwPassEl) iwPassEl.value = Settings.iwaraPassword;
    const pmvhKeyEl = document.getElementById('setPmvhavenKey');
    if (pmvhKeyEl) pmvhKeyEl.value = Settings.pmvhavenKey;
    const bsUserEl = document.getElementById('setBlueskyUser');
    if (bsUserEl) bsUserEl.value = Settings.blueskyUsername;
    const bsPassEl = document.getElementById('setBlueskyPass');
    if (bsPassEl) bsPassEl.value = Settings.blueskyPassword;
    setBlueskyStatus(null, '');

    setAuthMethod(Settings.authMethod);
    if (Settings.cookiesPath) {
        document.getElementById('cookiesPath').value = Settings.cookiesPath;
        pywebview.api.validate_cookies(Settings.cookiesPath).then(updateCookieStatus);
    }
    if (Settings.cookiesBrowser) {
        document.getElementById('browserSelect').value = Settings.cookiesBrowser;
        const badge = document.getElementById('browserStatus');
        badge.textContent = `${Settings.cookiesBrowser} cookies ready`;
        badge.className = 'status-badge status-ok';
    }
}

function persistSettings() {
    return pywebview.api.save_state({
        archive_dir: Settings.archiveDir,
        library_root: Settings.libraryRoot,
        cf_concurrency: Settings.concurrency,
        pawchive_concurrency: Settings.pawConcurrency,
        cookies_path: Settings.cookiesPath,
        cookies_browser: Settings.cookiesBrowser,
        auth_method: Settings.authMethod,
        derpibooru_api_key: Settings.derpibooruApiKey,
        derpibooru_filter_id: Settings.derpibooruFilterId,
        discord_token: Settings.discordToken,
        discord_token_type: Settings.discordTokenType,
        iwara_email: Settings.iwaraEmail,
        iwara_password: Settings.iwaraPassword,
        pmvhaven_api_key: Settings.pmvhavenKey,
        bluesky_username: Settings.blueskyUsername,
        bluesky_app_password: Settings.blueskyPassword,
    });
}

// Bluesky handle + app password — read from the inputs on change and persist.
function setUpdateBluesky() {
    Settings.blueskyUsername = (document.getElementById('setBlueskyUser').value || '').trim().replace(/^@/, '');
    Settings.blueskyPassword = (document.getElementById('setBlueskyPass').value || '').trim();
    persistSettings();
    setBlueskyStatus(null, '');
}

function setBlueskyStatus(ok, msg) {
    const badge = document.getElementById('blueskyStatus');
    if (!badge) return;
    badge.textContent = msg || (Settings.blueskyUsername && Settings.blueskyPassword
        ? `Will sign in as @${Settings.blueskyUsername}` : 'Not signed in (public profiles still download)');
    badge.className = 'status-badge ' + (ok === true ? 'status-ok' : ok === false ? 'status-error' : 'status-idle');
}

async function testBlueskyLogin(btn) {
    UI.busy(btn, true);
    try {
        await persistSettings();
        const res = await pywebview.api.bluesky_test_login();
        setBlueskyStatus(res && res.ok, res && res.message);
    } finally {
        UI.busy(btn, false);
    }
}

// The Chrome extension sent bsky.app's session; the backend turned it into an
// app password and saved it. Mirror it, or persistSettings() would write the
// old values back.
window.onBlueskyFromExt = function (d) {
    if (!d || !d.username) return;
    Settings.blueskyUsername = d.username;
    Settings.blueskyPassword = d.password || '';
    const u = document.getElementById('setBlueskyUser');
    if (u) u.value = Settings.blueskyUsername;
    const p = document.getElementById('setBlueskyPass');
    if (p) p.value = Settings.blueskyPassword;
    setBlueskyStatus(true, `Signed in as @${d.username} (from Chrome)`);
    if (window.showToast) showToast(`Bluesky sign-in received from Chrome (@${d.username})`, 'success');
};

// Derpibooru API key — read from the input on change and persist.
function setUpdateDerpiApiKey() {
    const el = document.getElementById('setDerpiApiKey');
    Settings.derpibooruApiKey = (el.value || '').trim();
    persistSettings();
}

// Discord token + type — read from the inputs on change and persist.
function setUpdateDiscordToken() {
    const el = document.getElementById('setDiscordToken');
    Settings.discordToken = (el.value || '').trim();
    persistSettings();
}

// The Chrome extension sent Discord's token (already verified and saved by the
// backend). Mirror it here too, or the next persistSettings() would write the
// old value back over it.
window.onDiscordTokenFromExt = function (d) {
    if (!d || !d.token) return;
    Settings.discordToken = d.token;
    Settings.discordTokenType = d.token_type === 'bot' ? 'bot' : 'user';
    const tokEl = document.getElementById('setDiscordToken');
    if (tokEl) tokEl.value = Settings.discordToken;
    const typeEl = document.getElementById('setDiscordTokenType');
    if (typeEl) typeEl.value = Settings.discordTokenType;
    if (window.showToast) showToast(`Discord token received from Chrome (${d.account || 'signed in'})`);
};

// The Chrome extension sent the x.com sign-in; the backend wrote it as the
// Twitter cookie file. Mirror it, or persistSettings() would restore the old path.
window.onTwitterCookiesFromExt = function (d) {
    if (!d || !d.path) return;
    Settings.cookiesPath = d.path;
    document.getElementById('cookiesPath').value = d.path;
    setAuthMethod('file');
    updateCookieStatus({ valid: true, message: d.message || 'Signed in (from Chrome)' });
    if (window.showToast) showToast('X/Twitter sign-in received from Chrome', 'success');
};

function setUpdateDiscordTokenType() {
    const el = document.getElementById('setDiscordTokenType');
    Settings.discordTokenType = el.value === 'bot' ? 'bot' : 'user';
    persistSettings();
}

// iwara login (PMV tab) — read both inputs on change and persist; the
// backend only logs in when a PMV fetch needs it (or on Test login).
function setUpdateIwaraCreds() {
    const e = document.getElementById('setIwaraEmail');
    const p = document.getElementById('setIwaraPassword');
    const email = (e.value || '').trim(), pass = p.value || '';
    if (email === Settings.iwaraEmail && pass === Settings.iwaraPassword) return;
    Settings.iwaraEmail = email;
    Settings.iwaraPassword = pass;
    persistSettings();
    refreshIwaraStatus();
    refreshPmvAccounts();
}

function setIwaraBadge(cls, text) {
    const badge = document.getElementById('iwaraStatus');
    if (badge) { badge.textContent = text; badge.className = 'status-badge ' + cls; }
}

async function refreshIwaraStatus() {
    try {
        const s = await pywebview.api.iwara_login_status();
        if (!s.configured) setIwaraBadge('status-idle', 'Not configured (anonymous listing)');
        else if (s.token_valid) setIwaraBadge('status-ok', 'Logged in' + (s.expires ? ` · token until ${s.expires.slice(0, 10)}` : ''));
        else setIwaraBadge('status-warn', 'Credentials saved — not verified yet');
    } catch (e) { /* ignore */ }
}

async function testIwaraLogin() {
    const btn = document.getElementById('iwaraTestBtn');
    setUpdateIwaraCreds();
    UI.busy(btn, true);
    setIwaraBadge('status-idle', 'Logging in…');
    try {
        const res = await pywebview.api.iwara_test_login();
        if (res && res.ok) setIwaraBadge('status-ok', 'Logged in');
        else setIwaraBadge('status-error', (res && res.message) || 'Login failed');
    } catch (e) {
        setIwaraBadge('status-error', 'Login failed');
    } finally {
        UI.busy(btn, false);
    }
}

// ── Settings overlay ────────────────────────────────────────────

async function openSettings() {
    UI.openOverlay('settingsOverlay', '.settings-nav-item.active');
    loadLinkFilters();
    refreshPawCfStatus();
    refreshIwaraStatus();
    refreshPmvAccounts();
    try {
        const roots = await pywebview.api.list_library_roots();
        document.getElementById('setRootsInfo').textContent = roots.length
            ? 'Will scan: ' + roots.join('   ·   ')
            : 'No library roots detected yet — add a creator first, then scan.';
    } catch (e) { /* ignore */ }
}

// ── Settings section nav (scroll-spy) ───────────────────────────
// All sections stay in one scrolling body (every field keeps its handler);
// the left nav jumps to a section and lights whichever one is in view.

(function initSettingsNav() {
    const nav = document.getElementById('settingsNav');
    const body = document.getElementById('settingsBody');
    if (!nav || !body) return;
    const items = [...nav.querySelectorAll('.settings-nav-item')];
    const light = id => items.forEach(b => {
        const on = b.dataset.target === id;
        b.classList.toggle('active', on);
        if (on) b.setAttribute('aria-current', 'true'); else b.removeAttribute('aria-current');
    });
    let jumping = 0;
    items.forEach(b => b.addEventListener('click', () => {
        const sec = document.getElementById(b.dataset.target);
        if (!sec) return;
        light(b.dataset.target);
        jumping = Date.now();
        body.scrollTo({ top: sec.offsetTop - body.offsetTop - 4,
                        behavior: Theme.motionAllowed() ? 'smooth' : 'auto' });
    }));
    // ↑/↓ move through the nav like a list.
    nav.addEventListener('keydown', e => {
        if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
        const i = items.indexOf(document.activeElement);
        if (i < 0) return;
        e.preventDefault();
        const n = items[(i + (e.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length];
        n.focus();
        n.click();
    });
    body.addEventListener('scroll', () => {
        if (Date.now() - jumping < 600) return;     // let a nav jump settle first
        const top = body.scrollTop + 40;
        let cur = items[0].dataset.target;
        items.forEach(b => {
            const sec = document.getElementById(b.dataset.target);
            if (sec && sec.offsetTop - body.offsetTop <= top) cur = b.dataset.target;
        });
        if (body.scrollTop + body.clientHeight >= body.scrollHeight - 2) {
            cur = items[items.length - 1].dataset.target;
        }
        light(cur);
    }, { passive: true });
})();

// ── Pawchive link filters (user-editable junk list) ─────────────
Settings.linkFilters = [];
Settings.linkFilterDefaults = [];

async function loadLinkFilters() {
    try {
        const r = await pywebview.api.get_link_filters();
        Settings.linkFilters = (r && r.filters) || [];
        Settings.linkFilterDefaults = (r && r.defaults) || [];
    } catch (e) { Settings.linkFilters = []; }
    renderLinkFilters();
}

function renderLinkFilters() {
    const box = document.getElementById('linkFilterList');
    if (!box) return;
    if (!Settings.linkFilters.length) {
        box.innerHTML = '<span class="field-hint">No filters — every external link is shown.</span>';
        return;
    }
    box.innerHTML = Settings.linkFilters.map(p =>
        `<span class="filter-chip">${escapeHtml(p)}<button class="filter-chip-x" title="Remove"
             onclick="removeLinkFilter('${encodeURIComponent(p)}')">&times;</button></span>`
    ).join('');
}

// Persist the current list and refresh the pending panel so edits show at once.
function saveLinkFilters() {
    pywebview.api.set_link_filters(Settings.linkFilters).then(() => {
        if (typeof renderPendingLinks === 'function') renderPendingLinks();
    });
}

function addLinkFilter() {
    const input = document.getElementById('linkFilterInput');
    const val = (input.value || '').trim().toLowerCase();
    if (!val) return;
    if (!Settings.linkFilters.includes(val)) {
        Settings.linkFilters.push(val);
        saveLinkFilters();
        renderLinkFilters();
    }
    input.value = '';
    input.focus();
}

function removeLinkFilter(encoded) {
    const p = decodeURIComponent(encoded);
    Settings.linkFilters = Settings.linkFilters.filter(x => x !== p);
    saveLinkFilters();
    renderLinkFilters();
}

function resetLinkFilters() {
    Settings.linkFilters = [...Settings.linkFilterDefaults];
    saveLinkFilters();
    renderLinkFilters();
}

function closeSettings() {
    persistSettings();
    UI.closeOverlay('settingsOverlay');
}

// ── Rebuild library ─────────────────────────────────────────────

async function recoverFromBackup() {
    // Wait for the form's save: landing after the recovery it would write
    // the still-blank key fields back over the restored keys.
    await persistSettings();
    UI.closeOverlay('settingsOverlay');
    Logger.info('Recovering creators from backup state files…');
    const r = await pywebview.api.recover_from_backup();
    if (r && r.error) { showToast('Recovery failed', 'error'); Logger.error(r.error); return; }
    Logger.success(`Recovered +${r.creators_added} creator(s), +${r.links_added} link(s), `
        + `${r.keys_restored || 0} API key(s) `
        + `from ${r.sources.length ? r.sources.join(', ') : 'no backup found'}. Total: ${r.creators_total}.`);
    showToast(`Recovered ${r.creators_added} creator(s), ${r.links_added} link(s)`
        + (r.keys_restored ? `, ${r.keys_restored} key(s)` : ''), 'success');
    if (r.keys_restored) {
        // Settings holds the pre-recovery (blank) keys; reload so the next
        // persistSettings() doesn't write them back over the restored ones.
        loadSettingsFromState(await pywebview.api.load_state());
    }
    await refreshCreators(currentCreatorId);
}

async function importFromDisk() {
    closeSettings();
    setDownloadingState(true);
    resetStats();
    Logger.info('Scanning library on disk — matching archive DBs to creator folders…');
    const res = await pywebview.api.import_from_disk(null);
    if (res && res.error) {
        setDownloadingState(false);
        showToast(res.error, 'error');
        Logger.error(res.error);
    } else if (res && res.roots) {
        Logger.info('Roots: ' + res.roots.join('   ·   '));
    }
}

async function setBrowseArchive() {
    const path = await pywebview.api.select_folder();
    if (path) {
        Settings.archiveDir = path;
        document.getElementById('setArchiveDir').value = path;
        persistSettings();
    }
}

async function setBrowseLibrary() {
    const path = await pywebview.api.select_folder();
    if (path) {
        Settings.libraryRoot = path;
        document.getElementById('setLibraryRoot').value = path;
        persistSettings();
    }
}

function setUpdateConcurrency() {
    const v = parseInt(document.getElementById('setConcurrency').value, 10);
    Settings.concurrency = v;
    document.getElementById('setConcurrencyVal').textContent = `${v} downloads at once`;
}

function setUpdatePawConcurrency() {
    const v = parseInt(document.getElementById('setPawConcurrency').value, 10);
    Settings.pawConcurrency = v;
    document.getElementById('setPawConcurrencyVal').textContent = `${v} downloads at once`;
}

// ── Twitter auth (cookies) ──────────────────────────────────────

function setAuthMethod(method) {
    Settings.authMethod = method;
    document.querySelectorAll('.radio-option').forEach(opt => {
        opt.classList.toggle('selected', opt.dataset.auth === method);
        opt.setAttribute('aria-checked', String(opt.dataset.auth === method));
    });
    document.getElementById('authFile').classList.toggle('active', method === 'file');
    document.getElementById('authBrowser').classList.toggle('active', method === 'browser');
}

async function browseCookies() {
    const path = await pywebview.api.select_cookies_file();
    if (!path) return;
    Settings.cookiesPath = path;
    document.getElementById('cookiesPath').value = path;
    const result = await pywebview.api.validate_cookies(path);
    updateCookieStatus(result);
    persistSettings();
}

function updateCookieStatus(result) {
    const badge = document.getElementById('cookieStatus');
    if (result && result.valid) {
        badge.textContent = result.message || 'Cookies valid';
        badge.className = 'status-badge status-ok';
    } else {
        badge.textContent = (result && result.message) || 'Invalid cookies';
        badge.className = 'status-badge status-error';
    }
}

async function extractBrowserCookies() {
    const browser = document.getElementById('browserSelect').value;
    const badge = document.getElementById('browserStatus');
    badge.textContent = 'Extracting…';
    badge.className = 'status-badge status-idle';
    const result = await pywebview.api.extract_cookies(browser);
    if (result && result.valid) {
        Settings.cookiesBrowser = browser;
        badge.textContent = result.message || `${browser} cookies ready`;
        badge.className = 'status-badge status-ok';
        persistSettings();
    } else {
        Settings.cookiesBrowser = '';
        badge.textContent = (result && result.message) || 'Extraction failed';
        badge.className = 'status-badge status-error';
    }
}

// ── Pawchive Cloudflare access ──────────────────────────────────

// Live status pushed from the backend while the connect window is open.
window.onPawchiveConnectStatus = function (data) {
    const badge = document.getElementById('pawCfStatus');
    if (badge && data && data.message) {
        badge.textContent = data.message;
        badge.className = 'status-badge status-idle';
    }
};

function setPawCfBadge(connected, message, capturedAt) {
    const badge = document.getElementById('pawCfStatus');
    const btn = document.getElementById('pawCfConnectBtn');
    if (badge) {
        badge.textContent = message || (connected ? 'Connected' : 'Not connected');
        badge.className = 'status-badge ' + (connected ? 'status-ok' : 'status-warn');
    }
    if (btn) btn.textContent = connected ? 'Reconnect' : 'Connect';
}

async function refreshPawCfStatus() {
    try {
        const s = await pywebview.api.pawchive_cf_status();
        setPawCfBadge(!!(s && s.connected), s && s.message, s && s.captured_at);
    } catch (e) { /* ignore */ }
}

// ── PMV feed accounts (Settings ▸ PMV feed accounts) ─────────────

function setPmvAccountBadge(platform, ok, message) {
    const badge = document.getElementById('pmvAcct-' + platform);
    if (badge) {
        badge.textContent = message;
        badge.className = 'status-badge ' + (ok === true ? 'status-ok' : ok === false ? 'status-warn' : 'status-idle');
    }
    const btn = document.getElementById('pmvAcctBtn-' + platform);
    if (btn && ok !== null) btn.textContent = ok ? 'Sign in again' : 'Sign in';
}

async function refreshPmvAccounts() {
    try {
        const s = await pywebview.api.pmv_accounts_status();
        for (const p of ['rule34video', 'pawchive', 'pmvhaven', 'simpcity']) {
            const a = (s && s[p]) || {};
            setPmvAccountBadge(p, !!a.signed_in,
                a.signed_in ? (p === 'pmvhaven' ? 'Key saved' : 'Signed in') : (p === 'pmvhaven' ? 'Not set' : 'Not signed in'));
        }
    } catch (e) { /* ignore */ }
}

window.onPmvAccountStatus = function (d) {
    if (d && d.platform && d.message) setPmvAccountBadge(d.platform, d.ok === undefined ? null : d.ok, d.message);
};

async function pmvAccountLogin(platform) {
    const btn = document.getElementById('pmvAcctBtn-' + platform);
    UI.busy(btn, true);
    setPmvAccountBadge(platform, null, 'Opening…');
    try {
        const res = await pywebview.api.pmv_account_login(platform);
        setPmvAccountBadge(platform, !!(res && res.ok), (res && res.message) || 'Sign-in failed');
    } catch (e) {
        setPmvAccountBadge(platform, false, 'Sign-in failed');
    } finally {
        UI.busy(btn, false);
    }
}

async function pmvAccountTest(platform, btn) {
    UI.busy(btn, true);
    setPmvAccountBadge(platform, null, 'Testing…');
    try {
        const res = await pywebview.api.pmv_account_test(platform);
        setPmvAccountBadge(platform, res ? res.ok : null, (res && res.message) || '?');
    } catch (e) {
        setPmvAccountBadge(platform, null, 'Test failed');
    } finally {
        UI.busy(btn, false);
    }
}

async function pmvAccountLogout(platform) {
    await pywebview.api.pmv_account_logout(platform);
    refreshPmvAccounts();
}

function setUpdatePmvhavenKey() {
    const el = document.getElementById('setPmvhavenKey');
    const v = (el.value || '').trim();
    if (v === (Settings.pmvhavenKey || '')) return;
    Settings.pmvhavenKey = v;
    persistSettings();
    setTimeout(refreshPmvAccounts, 300);
}

async function connectPawchive() {
    const btn = document.getElementById('pawCfConnectBtn');
    const badge = document.getElementById('pawCfStatus');
    UI.busy(btn, true);
    if (badge) {
        badge.textContent = 'Connecting…';
        badge.className = 'status-badge status-idle';
    }
    try {
        const res = await pywebview.api.connect_pawchive();
        if (res && res.ok) {
            setPawCfBadge(true, 'Connected', '');
        } else {
            setPawCfBadge(false, (res && res.message) || 'Connection failed', '');
        }
    } catch (e) {
        setPawCfBadge(false, 'Connection failed', '');
    } finally {
        UI.busy(btn, false);
    }
}

// ── Configure Links overlay ─────────────────────────────────────

let cfgEditingId = '';      // '' = creating a new creator
let cfgLinksData = [];      // working copy of link records
// Site ranking (see backend/site_layout.py). cfgSiteOrder holds every site key
// seen while editing, in rank order; a key that first appears (a pasted link for
// a new site) is appended — so it gets a folder of its own. cfgSiteShared = keys
// below the top that still go to the main folders.
let cfgSiteOrder = [];
let cfgSiteShared = new Set();

function openConfigure() {
    if (!currentCreator) { showToast('Select a creator first', 'error'); return; }
    cfgEditingId = currentCreator.id;
    cfgLinksData = currentCreator.links.map(l => ({ ...l }));
    const sites = currentCreator.sites || [];
    cfgSiteOrder = sites.map(s => s.key);
    cfgSiteShared = new Set(sites.filter((s, i) => i > 0 && !s.folder).map(s => s.key));
    document.getElementById('configureTitle').textContent = 'Configure Creator';
    document.getElementById('cfgName').value = currentCreator.name || '';
    document.getElementById('cfgDest').value = currentCreator.destination || '';
    setCfgType(currentCreator.category, currentCreator.subcategory);
    cfgSetFetch(currentCreator.fetch);
    document.getElementById('cfgExtractInto').checked = currentCreator.extract_into_folders === true;
    const r = currentCreator.latest_range || {};
    document.getElementById('cfgRangeStart').value = (r.start != null) ? r.start : '';
    document.getElementById('cfgRangeEnd').value = (r.end != null) ? r.end : '';
    document.getElementById('cfgDeleteBtn').style.display = '';
    openConfigureCommon();
}

function openNewCreator() {
    cfgEditingId = '';
    cfgLinksData = [];
    cfgSiteOrder = [];
    cfgSiteShared = new Set();
    document.getElementById('configureTitle').textContent = 'New Creator';
    document.getElementById('cfgName').value = '';
    document.getElementById('cfgDest').value = '';
    setCfgType('', '');
    cfgSetFetch(null);
    document.getElementById('cfgExtractInto').checked = false;
    document.getElementById('cfgRangeStart').value = '';
    document.getElementById('cfgRangeEnd').value = '';
    document.getElementById('cfgDeleteBtn').style.display = 'none';
    openConfigureCommon();
}

// ── What-to-fetch checkboxes (Images / Videos / External links) ─────

function cfgSetFetch(f) {
    // Absent prefs (legacy creators, New Creator) mean fetch everything.
    document.getElementById('cfgFetchImages').checked = !f || f.images !== false;
    document.getElementById('cfgFetchVideos').checked = !f || f.videos !== false;
    document.getElementById('cfgFetchLinks').checked = !f || f.links !== false;
    cfgFetchChanged();
}

function cfgReadFetch() {
    return {
        images: document.getElementById('cfgFetchImages').checked,
        videos: document.getElementById('cfgFetchVideos').checked,
        links: document.getElementById('cfgFetchLinks').checked,
    };
}

function cfgFetchChanged() {
    const f = cfgReadFetch();
    const trackOnly = !f.images && !f.videos;
    // The folder can only be removed for a track-only creator.
    document.getElementById('cfgClearDestBtn').disabled = !trackOnly;
    const hint = document.getElementById('cfgFetchHint');
    if (trackOnly) {
        hint.innerHTML = f.links
            ? '<b>Track-only:</b> nothing is downloaded — pawchive posts\' external links are collected in the URL panel to check off. Other platforms are skipped. A folder is optional.'
            : 'Nothing is selected — a download run would do nothing. Check at least one box.';
    } else {
        hint.innerHTML = 'Images/Videos apply to pawchive, coomerfans &amp; Bluesky (Twitter/Derpibooru always fetch everything). Uncheck <b>both</b> to track a creator\'s post links without downloading anything — no folder needed.';
    }
}

function cfgClearDest() {
    const f = cfgReadFetch();
    if (f.images || f.videos) {
        showToast('Uncheck Images and Videos first — a downloading creator needs a folder', 'error');
        return;
    }
    document.getElementById('cfgDest').value = '';
    setCfgType('Tracked', '');
}

// Render the read-only Type chip ("Major · Sub") — the type is dictated by the
// destination folder, so it's shown, not entered.
function setCfgType(major, sub) {
    const el = document.getElementById('cfgCategoryDerived');
    if (!el) return;
    const parts = [major, sub].filter(Boolean);
    el.textContent = parts.length ? parts.join(' · ') : '—';
}

function openConfigureCommon() {
    document.getElementById('cfgNewLink').value = '';
    document.getElementById('cfgLinkPreview').textContent = '';
    renderCfgLinks();
    UI.openOverlay('configureOverlay');
}

function closeConfigure() {
    UI.closeOverlay('configureOverlay');
}

async function cfgBrowseDest() {
    const path = await pywebview.api.select_folder();
    if (!path) return;
    document.getElementById('cfgDest').value = path;
    const [major, sub] = (typeof deriveCategoryPair === 'function')
        ? deriveCategoryPair(path) : ['', ''];
    setCfgType(major, sub);
    const nameEl = document.getElementById('cfgName');
    if (!nameEl.value.trim()) {
        nameEl.value = path.replace(/\\/g, '/').replace(/\/+$/, '').split('/').pop();
    }
}

function cfgOpenDest() {
    const dest = document.getElementById('cfgDest').value;
    if (dest) pywebview.api.open_folder(dest);
}

// Filename site-code choices for a Discord link ('' = default "Discord").
const DISCORD_TAG_OPTS = [
    ['', 'Discord'], ['patreon', 'Patreon'], ['fanbox', 'Fanbox'],
    ['onlyfans', 'OnlyFans'], ['fansly', 'Fansly'],
];

function cfgSetTag(index, value) {
    if (cfgLinksData[index]) cfgLinksData[index].tag = value;
    renderCfgSites();   // a labelled channel counts as that site
}

// ── Site folders (ranking) — mirrors backend/site_layout.py ─────────

const SITE_FOLDER_NAMES = { patreon: 'Patreon', fanbox: 'Fanbox', subscribestar: 'Subscribestar',
    onlyfans: 'OnlyFans', fansly: 'Fansly', derpibooru: 'Derpibooru', discord: 'Discord' };
const DISCORD_SITE_TAGS = ['patreon', 'fanbox', 'onlyfans', 'fansly'];

function siteKey(link) {
    if (link.platform === 'pawchive' || link.platform === 'coomerfans')
        return (link.service || '').toLowerCase() || null;
    if (link.platform === 'derpibooru') return 'derpibooru';
    if (link.platform === 'discord') {
        const tag = (link.tag || '').toLowerCase();
        return DISCORD_SITE_TAGS.includes(tag) ? tag : 'discord';
    }
    return null;   // twitter / bluesky / simpcity / album keep their own folders
}

function siteFolderName(key) {
    return SITE_FOLDER_NAMES[key] || (key ? key.charAt(0).toUpperCase() + key.slice(1) : '?');
}

// The present sites in rank order (also appends newly-seen ones to cfgSiteOrder).
function cfgRankedSites() {
    const present = [];
    cfgLinksData.forEach(l => { const k = siteKey(l); if (k && !present.includes(k)) present.push(k); });
    present.forEach(k => { if (!cfgSiteOrder.includes(k)) cfgSiteOrder.push(k); });
    return cfgSiteOrder.filter(k => present.includes(k));
}

function renderCfgSites() {
    const wrap = document.getElementById('cfgSitesWrap');
    const el = document.getElementById('cfgSites');
    const ranked = cfgRankedSites();
    wrap.hidden = ranked.length < 2;
    if (ranked.length < 2) { el.innerHTML = ''; return; }
    el.innerHTML = ranked.map((k, i) => {
        const name = siteFolderName(k);
        const n = cfgLinksData.filter(l => siteKey(l) === k).length;
        const own = i > 0 && !cfgSiteShared.has(k);
        const where = own
            ? `${name}\\&lt;year&gt; · ${name}\\Images\\&lt;year&gt;`
            : '&lt;year&gt; · Images\\&lt;year&gt;';
        const control = i === 0
            ? '<span class="link-tag" title="The top site always fills the main year folders">Main folders</span>'
            : `<label class="link-tag" title="Where this site's new downloads go">
                 <span>Files go to</span>
                 <select onchange="cfgSetSiteShared('${k}', this.value === 'main')">
                   <option value="own"${own ? ' selected' : ''}>${escapeHtml(name)} folder</option>
                   <option value="main"${own ? '' : ' selected'}>Main folders</option>
                 </select>
               </label>`;
        return `<div class="link-row">
            <span class="pmv-ed-rank" title="Rank">${i + 1}</span>
            <span class="link-badge badge-pawchive">${escapeHtml(name)}</span>
            <div class="link-meta">
                <span class="link-name">${escapeHtml(name)}${n > 1 ? ` <span class="chip-count">×${n}</span>` : ''}</span>
                <span class="link-url">${where}</span>
            </div>
            ${control}
            <span class="pmv-ed-move">
                <button class="btn-tiny" onclick="cfgMoveSite('${k}', -1)" ${i === 0 ? 'disabled' : ''} title="Rank higher">▲</button>
                <button class="btn-tiny" onclick="cfgMoveSite('${k}', 1)" ${i === ranked.length - 1 ? 'disabled' : ''} title="Rank lower">▼</button>
            </span>
        </div>`;
    }).join('');
}

function cfgMoveSite(key, delta) {
    const ranked = cfgRankedSites();
    const i = ranked.indexOf(key), j = i + delta;
    if (i < 0 || j < 0 || j >= ranked.length) return;
    [ranked[i], ranked[j]] = [ranked[j], ranked[i]];
    // A site moved to the top owns the main folders; the one it displaced gets
    // a folder of its own unless set otherwise.
    cfgSiteShared.delete(ranked[0]);
    cfgSiteOrder = ranked.concat(cfgSiteOrder.filter(k => !ranked.includes(k)));
    renderCfgSites();
}

function cfgSetSiteShared(key, shared) {
    if (shared) cfgSiteShared.add(key); else cfgSiteShared.delete(key);
    renderCfgSites();
}

function platformLabel(link) {
    if (link.platform === 'twitter') return { badge: 'Twitter', cls: 'badge-twitter', name: '@' + (link.username || '?') };
    if (link.platform === 'bluesky') return { badge: 'Bluesky', cls: 'badge-bluesky',
        name: (link.name ? link.name + ' · ' : '') + '@' + (link.handle || link.did || '?') };
    if (link.platform === 'derpibooru') return { badge: 'Derpibooru', cls: 'badge-derpibooru', name: link.name || link.query || '?' };
    if (link.platform === 'discord') return { badge: 'Discord', cls: 'badge-discord', name: link.name || link.channel_id || '?' };
    if (link.platform === 'simpcity') return { badge: 'SimpCity', cls: 'badge-simpcity', name: link.name || ('thread ' + (link.thread_id || '?')) };
    if (link.platform === 'album') return { badge: albumSiteLabel(link.site), cls: 'badge-album', name: link.name || link.album_id || '?' };
    const svc = { onlyfans: 'OF', fansly: 'Fansly', patreon: 'Patreon', fanbox: 'Fanbox',
                  subscribestar: 'Subscribestar' }[link.service]
        || (link.service || '?');
    const cls = link.platform === 'pawchive' ? 'badge-pawchive' : '';
    return { badge: svc, cls, name: link.name || link.user_id || '?' };
}

const ALBUM_SITE_LABELS = { bunkr: 'Bunkr', gofile: 'Gofile', cyberdrop: 'Cyberdrop', pixeldrain: 'Pixeldrain',
    filester: 'Filester', turbo: 'Turbo', goonbox: 'GoonBox' };
function albumSiteLabel(site) { return ALBUM_SITE_LABELS[site] || (site || 'Album'); }

// The Real-only rule (SimpCity/albums) needs the folder; an empty folder field
// defers the check to Save rather than refusing a paste before a folder is picked.
function cfgDestForResolve() {
    const d = (document.getElementById('cfgDest').value || '').trim();
    return d || null;
}

function renderCfgLinks() {
    renderCfgSites();
    const el = document.getElementById('cfgLinks');
    if (!cfgLinksData.length) {
        el.innerHTML = '<div class="links-empty">No links yet. Paste a URL below to add one.</div>';
        return;
    }
    el.innerHTML = cfgLinksData.map((l, i) => {
        const p = platformLabel(l);
        // "Reset history" only makes sense for a link that's already saved (i.e.
        // may have a download archive). Newly-pasted links have no history yet.
        const saved = cfgEditingId && currentCreator
            && currentCreator.links.some(x => (x.url || '') === l.url);
        const resetBtn = saved
            ? `<button class="link-reset" onclick="cfgResetLink(${i})"
                 title="Clear this site's download history so the next download re-fetches everything. Your files are kept.">Reset history</button>`
            : '';
        // Discord channels often mirror a Patreon/Fanbox — let each pick the site
        // tag its files are named with, so they blend with the creator's others.
        const tagSel = l.platform === 'discord'
            ? `<label class="link-tag" title="Name this channel's downloaded files with this site tag (e.g. tag a Patreon-mirror channel as Patreon so its files sit alongside your Patreon downloads).">
                 <span>Label as</span>
                 <select onchange="cfgSetTag(${i}, this.value)">${DISCORD_TAG_OPTS.map(
                    ([v, lab]) => `<option value="${v}"${(l.tag || '') === v ? ' selected' : ''}>${lab}</option>`
                 ).join('')}</select>
               </label>`
            : '';
        return `<div class="link-row">
            <span class="link-badge ${p.cls}">${p.badge}</span>
            <div class="link-meta">
                <span class="link-name">${escapeHtml(p.name)}</span>
                <span class="link-url">${escapeHtml(l.url)}</span>
            </div>
            ${tagSel}
            ${resetBtn}
            <button class="link-remove" onclick="cfgRemoveLink(${i})" title="Remove link">&times;</button>
        </div>`;
    }).join('');
}

function escapeHtml(s) {
    return (s || '').replace(/[&<>"']/g, c => (
        { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function cfgRemoveLink(index) {
    cfgLinksData.splice(index, 1);
    renderCfgLinks();
}

// Clear one site's download history (its archive DB) so the next download
// re-fetches everything. Media files on disk are untouched.
async function cfgResetLink(index) {
    const l = cfgLinksData[index];
    if (!l || !cfgEditingId) return;
    const p = platformLabel(l);
    if (!confirm(`Clear the download history for ${p.badge} — ${p.name}?\n\n`
        + `The next download will re-fetch everything for this site. `
        + `Your downloaded files are NOT deleted.`)) return;
    const res = await pywebview.api.reset_link_archive(cfgEditingId, l.url);
    if (res && res.error) { showToast(res.error, 'error'); return; }
    if (res.existed) {
        showToast(`History cleared for ${p.badge} — next download re-fetches everything`, 'success');
    } else {
        showToast(`No history to clear for ${p.badge}`, 'info');
    }
}

async function cfgPreviewLink() {
    const url = document.getElementById('cfgNewLink').value.trim();
    const preview = document.getElementById('cfgLinkPreview');
    if (!url) { preview.textContent = ''; return; }
    const info = await pywebview.api.resolve_link(url, cfgDestForResolve());
    if (!info.valid) {
        preview.textContent = info.reason || 'Unrecognized URL — expected coomerfans.com/u/…, pawchive.st/{service}/user/…, derpibooru.org/search?q=…, discord.com/channels/…, simpcity.cr/threads/…, a bunkr/gofile album, x.com/…, or bsky.app/profile/…';
        return;
    }
    if (info.platform === 'coomerfans') {
        const svc = info.service === 'onlyfans' ? 'OnlyFans' : (info.service === 'fansly' ? 'Fansly' : info.service);
        preview.textContent = `Detected: ${svc} — ${info.name}  ·  click Add Link`;
    } else if (info.platform === 'pawchive') {
        const svc = info.service ? info.service.charAt(0).toUpperCase() + info.service.slice(1) : 'Pawchive';
        preview.textContent = `Detected: ${svc} (pawchive) — ${info.name || info.user_id}  ·  click Add Link`;
    } else if (info.platform === 'derpibooru') {
        preview.textContent = `Detected: Derpibooru — ${info.query}  ·  click Add Link`;
    } else if (info.platform === 'discord') {
        preview.textContent = `Detected: Discord — ${info.name || ('channel ' + info.channel_id)}  ·  click Add Link`;
    } else if (info.platform === 'simpcity') {
        preview.textContent = `Detected: SimpCity thread — ${info.name}  ·  click Add Link`;
    } else if (info.platform === 'album') {
        preview.textContent = `Detected: ${albumSiteLabel(info.site)} album — tracked for new files  ·  click Add Link`;
    } else if (info.platform === 'bluesky') {
        preview.textContent = `Detected: Bluesky — ${info.name ? info.name + ' ' : ''}@${info.handle}  ·  click Add Link`;
    } else {
        preview.textContent = `Detected: Twitter — @${info.username}  ·  click Add Link`;
    }
}

async function cfgAddLink() {
    const input = document.getElementById('cfgNewLink');
    const url = input.value.trim();
    if (!url) return;
    const info = await pywebview.api.resolve_link(url, cfgDestForResolve());
    if (!info.valid) {
        showToast(info.reason || 'Unrecognized URL', 'error');
        return;
    }
    if (cfgLinksData.some(l => (l.url || '').toLowerCase() === info.url.toLowerCase())) {
        showToast('That link is already added', 'info');
        input.value = '';
        document.getElementById('cfgLinkPreview').textContent = '';
        return;
    }
    cfgLinksData.push(info);
    input.value = '';
    document.getElementById('cfgLinkPreview').textContent = '';
    renderCfgLinks();
}

async function cfgSave() {
    // Commit a URL still sitting in the Add box — people paste a link, see the
    // "Detected…" preview, and click Save without clicking Add Link first.
    if (document.getElementById('cfgNewLink').value.trim()) {
        await cfgAddLink();
        // If it was unrecognized, cfgAddLink leaves it in the box + toasts; stop
        // so the user can fix it rather than silently saving without it.
        if (document.getElementById('cfgNewLink').value.trim()) return;
    }

    const destination = document.getElementById('cfgDest').value.trim();
    const fetchPrefs = cfgReadFetch();
    const trackOnly = !fetchPrefs.images && !fetchPrefs.videos;
    // A folder is only optional for a track-only creator (downloads nothing).
    if (!destination && !trackOnly) {
        showToast('Choose a destination folder (or uncheck Images and Videos to track links only)', 'error');
        return;
    }
    if (!destination && !document.getElementById('cfgName').value.trim()) {
        showToast('Give the creator a name (it has no folder to name it after)', 'error');
        return;
    }

    const rangeStart = document.getElementById('cfgRangeStart').value.trim();
    const rangeEnd = document.getElementById('cfgRangeEnd').value.trim();
    const creator = {
        id: cfgEditingId || undefined,
        name: document.getElementById('cfgName').value.trim(),
        // Type is derived from the destination folder by the backend — not sent.
        destination,
        fetch: fetchPrefs,
        extract_into_folders: document.getElementById('cfgExtractInto').checked,
        links: cfgLinksData.map(l => ({ url: l.url, tag: l.tag || '' })),
        // Site ranking: the top site owns the main year folders (backend cleans it).
        site_order: cfgRankedSites(),
        site_shared: cfgRankedSites().slice(1).filter(k => cfgSiteShared.has(k)),
        // Saved Fetch Latest range (blank sides = open/all). Backend cleans + orders it.
        latest_range: { start: rangeStart || null, end: rangeEnd || null },
    };
    const res = await pywebview.api.save_creator(creator);
    if (res && res.error) { showToast(res.error, 'error'); return; }

    closeConfigure();
    showToast('Creator saved', 'success');
    await refreshCreators(res.id);
}

async function cfgDelete() {
    if (!cfgEditingId) return;
    const name = document.getElementById('cfgName').value.trim() || 'this creator';
    if (!confirm(`Forget "${name}"? This removes it from the list. Your downloaded media files are NOT deleted.`)) {
        return;
    }
    const wipeArchive = confirm(
        `Also delete the download archive(s) for "${name}"?\n\n` +
        `OK — delete the archive database(s) AND reset the pawchive links list (so a future re-download starts fresh: re-downloads everything, applies current naming, and shows every external link again).\n\n` +
        `Cancel — keep the archive and your resolved-link checkmarks (re-adding the creator resumes where it left off; media files are untouched either way).`);
    const res = await pywebview.api.delete_creator(cfgEditingId, wipeArchive);
    closeConfigure();
    const n = (res && res.deleted_archives) ? res.deleted_archives.length : 0;
    showToast(wipeArchive
        ? `Creator removed; ${n} archive database(s) deleted`
        : 'Creator removed from list', 'info');
    currentCreatorId = '';
    document.getElementById('creatorSelect').value = '';
    await refreshCreators('');
}

// Live link preview + Enter-to-add
document.getElementById('cfgNewLink').addEventListener('input', cfgPreviewLink);
document.getElementById('cfgNewLink').addEventListener('keydown', e => {
    if (e.key === 'Enter') { e.preventDefault(); cfgAddLink(); }
});
