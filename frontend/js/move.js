/* ── Move creators: tick creators, pick a folder, move everything ────
   The backend (Api.start_move_creators → backend/creator_move.py) moves each
   creator's whole folder and re-points its record; this dialog picks the
   creators and the target, previews what will happen, and shows progress. */

let moveSelected = new Set();      // creator ids ticked
let moveTarget = '';               // chosen parent folder
let moveTargets = [];              // [{path, label, count, exists}] known folders
let moveRunning = false;
let movePreviewSeq = 0;

function moveParent(dest) {
    const d = (dest || '').replace(/\\/g, '/').replace(/\/+$/, '');
    return d.includes('/') ? d.slice(0, d.lastIndexOf('/')) : '';
}

async function openMoveCreators() {
    if (!moveRunning) {
        moveSelected = new Set(currentCreator && currentCreator.destination ? [currentCreator.id] : []);
        moveTarget = '';
        document.getElementById('moveSearch').value = '';
        document.getElementById('moveProgress').hidden = true;
    }
    try { moveTargets = await pywebview.api.list_move_targets(); } catch (e) { moveTargets = []; }
    renderMoveCreators();
    renderMoveTargets();
    refreshMovePreview();
    UI.openOverlay('moveOverlay', '#moveSearch');
}

function closeMoveCreators() {
    UI.closeOverlay('moveOverlay');
}

function moveCandidates() {
    const q = (document.getElementById('moveSearch').value || '').trim().toLowerCase();
    return creatorsCache
        .filter(c => c.destination)
        .filter(c => !q || (c.name || '').toLowerCase().includes(q)
            || (c.destination || '').toLowerCase().includes(q))
        .sort((a, b) => (a.name || '').localeCompare(b.name || '', undefined, { sensitivity: 'base' }));
}

function renderMoveCreators() {
    const list = moveCandidates();
    const el = document.getElementById('moveCreatorList');
    el.innerHTML = list.length ? list.map(c => `
        <label class="move-item${moveSelected.has(c.id) ? ' selected' : ''}">
            <input type="checkbox" ${moveSelected.has(c.id) ? 'checked' : ''} ${moveRunning ? 'disabled' : ''}
                   onchange="moveToggle('${encodeURIComponent(c.id)}', this.checked)">
            <span class="link-meta">
                <span class="link-name">${escapeHtml(c.name)}</span>
                <span class="link-url" title="${escapeHtml(c.destination)}">${escapeHtml(moveParent(c.destination))}</span>
            </span>
        </label>`).join('')
        : '<div class="field-hint">No creators match.</div>';
    const n = moveSelected.size;
    document.getElementById('moveSelCount').textContent = n ? `· ${n} selected` : '';
}

function moveToggle(encId, on) {
    const id = decodeURIComponent(encId);
    if (on) moveSelected.add(id); else moveSelected.delete(id);
    renderMoveCreators();
    refreshMovePreview();
}

function moveSelectShown(on) {
    if (moveRunning) return;
    moveCandidates().forEach(c => on ? moveSelected.add(c.id) : moveSelected.delete(c.id));
    renderMoveCreators();
    refreshMovePreview();
}

function renderMoveTargets() {
    const el = document.getElementById('moveTargetList');
    const known = moveTargets.some(t => t.path.toLowerCase() === moveTarget.toLowerCase());
    const rows = moveTargets.slice();
    if (moveTarget && !known) rows.push({ path: moveTarget, label: 'Other folder', count: 0, exists: true });
    el.innerHTML = rows.length ? rows.map(t => {
        const on = t.path.toLowerCase() === moveTarget.toLowerCase();
        return `<button type="button" class="move-item move-target${on ? ' selected' : ''}" role="radio"
                    aria-checked="${on}" ${moveRunning ? 'disabled' : ''}
                    onclick="moveSetTarget('${encodeURIComponent(t.path)}')">
            <span class="link-meta">
                <span class="link-name">${escapeHtml(t.label)}${t.count ? ` <span class="chip-count">${t.count}</span>` : ''}</span>
                <span class="link-url" title="${escapeHtml(t.path)}">${escapeHtml(t.path)}</span>
            </span>
            ${t.exists === false ? '<span class="link-tag" title="This folder can’t be reached right now">offline</span>' : ''}
        </button>`;
    }).join('') : '<div class="field-hint">No folders yet — browse for one.</div>';
}

function moveSetTarget(encPath) {
    if (moveRunning) return;
    moveTarget = decodeURIComponent(encPath);
    renderMoveTargets();
    refreshMovePreview();
}

async function moveBrowse() {
    if (moveRunning) return;
    const p = await pywebview.api.select_folder();
    if (!p) return;
    moveTarget = p.replace(/\\/g, '/').replace(/\/+$/, '');
    renderMoveTargets();
    refreshMovePreview();
}

const MOVE_STATUS = {
    ok: { cls: 'ok', text: 'Ready' },
    merge: { cls: 'warn', text: 'Merge' },
    same: { cls: 'muted', text: 'Already there' },
    error: { cls: 'danger', text: 'Can’t move' },
    // After a run:
    r_moved: { cls: 'ok', text: 'Moved' },
    r_partial: { cls: 'warn', text: 'Moved — check' },
    r_skipped: { cls: 'muted', text: 'Already there' },
    r_failed: { cls: 'danger', text: 'Not moved' },
    r_cancelled: { cls: 'muted', text: 'Stopped' },
};

async function refreshMovePreview() {
    const el = document.getElementById('movePreview');
    const btn = document.getElementById('moveGoBtn');
    if (moveRunning) return;
    const ids = [...moveSelected];
    if (!ids.length || !moveTarget) {
        el.innerHTML = '<div class="field-hint">Tick creators and pick where they go.</div>';
        btn.disabled = true;
        btn.textContent = 'Move';
        return;
    }
    const seq = ++movePreviewSeq;
    const res = await pywebview.api.preview_move(ids, moveTarget);
    if (seq !== movePreviewSeq) return;     // a newer selection superseded this one
    if (!res || res.error) {
        el.innerHTML = `<div class="field-hint">${escapeHtml((res && res.error) || 'Couldn’t check.')}</div>`;
        btn.disabled = true;
        return;
    }
    const plans = res.plans || [];
    el.innerHTML = plans.map(moveRowHtml).join('');
    const go = plans.filter(p => p.status === 'ok' || p.status === 'merge').length;
    btn.disabled = !go;
    btn.textContent = go ? `Move ${go} creator${go === 1 ? '' : 's'}` : 'Move';
}

function moveRowHtml(p) {
    const st = MOVE_STATUS[p.status] || { cls: 'muted', text: p.status };
    return `<div class="move-item move-plan">
        <span class="move-status move-${st.cls}">${escapeHtml(st.text)}</span>
        <span class="link-meta">
            <span class="link-name">${escapeHtml(p.name)}</span>
            <span class="link-url" title="${escapeHtml(p.src)} → ${escapeHtml(p.dst)}">${escapeHtml(p.src)} → ${escapeHtml(p.dst)}</span>
            ${p.note ? `<span class="field-hint">${escapeHtml(p.note)}</span>` : ''}
        </span>
    </div>`;
}

function setMoveRunning(on) {
    moveRunning = on;
    document.getElementById('moveGoBtn').disabled = on;
    document.getElementById('moveCloseBtn').textContent = on ? 'Hide' : 'Close';
    const go = document.getElementById('moveGoBtn');
    go.textContent = on ? 'Moving…' : 'Move';
    let stop = document.getElementById('moveStopBtn');
    if (on && !stop) {
        stop = document.createElement('button');
        stop.id = 'moveStopBtn';
        stop.className = 'btn btn-danger btn-sm mr-auto';
        stop.textContent = 'Stop';
        stop.title = 'Stop after the current file. A move to another drive that is stopped leaves the original folder as it was.';
        stop.onclick = () => { pywebview.api.cancel_move(); stop.disabled = true; stop.textContent = 'Stopping…'; };
        go.parentElement.insertBefore(stop, go.parentElement.firstChild);
    } else if (!on && stop) {
        stop.remove();
    }
    document.getElementById('runningIndicator').classList.toggle('visible', on);
    renderMoveCreators();
    renderMoveTargets();
}

async function startMoveCreators() {
    const ids = [...moveSelected];
    if (!ids.length || !moveTarget) return;
    const n = ids.length;
    if (!confirm(`Move ${n} creator folder${n === 1 ? '' : 's'} (with everything in them) into\n${moveTarget}?`)) return;
    const res = await pywebview.api.start_move_creators(ids, moveTarget);
    if (res && res.error) { showToast(res.error, 'error'); return; }
    document.getElementById('moveProgress').hidden = false;
    document.getElementById('moveProgressLabel').textContent = 'Starting…';
    document.getElementById('moveBarFill').style.width = '0%';
    document.getElementById('moveProgressFile').textContent = '';
    setMoveRunning(true);
    Logger.info(`Moving ${n} creator(s) to ${moveTarget}…`);
}

function fmtBytes(n) {
    if (!n) return '0 B';
    const u = ['B', 'KB', 'MB', 'GB', 'TB'];
    const i = Math.min(u.length - 1, Math.floor(Math.log(n) / Math.log(1024)));
    return `${(n / Math.pow(1024, i)).toFixed(i ? 1 : 0)} ${u[i]}`;
}

window.onMoveProgress = function (d) {
    const label = document.getElementById('moveProgressLabel');
    const fill = document.getElementById('moveBarFill');
    const file = document.getElementById('moveProgressFile');
    const who = `${d.index + 1}/${d.total} · ${d.name}`;
    if (d.phase === 'start') {
        label.textContent = `${who} — starting…`;
        fill.style.width = '0%';
        file.textContent = '';
        Logger.info(`Moving ${d.name}: ${d.src} → ${d.dst}`);
        return;
    }
    const verb = { copy: 'copying', move: 'moving', cleanup: 'removing originals', done: 'done' }[d.phase] || d.phase;
    const frac = d.bytes_total ? d.bytes_done / d.bytes_total
        : (d.files_total ? d.files_done / d.files_total : 1);
    fill.style.width = `${Math.round(Math.min(1, frac) * 100)}%`;
    label.textContent = `${who} — ${verb} · ${d.files_done}/${d.files_total} files · `
        + `${fmtBytes(d.bytes_done)} of ${fmtBytes(d.bytes_total)}`;
    file.textContent = d.current || '';
};

window.onMoveComplete = async function (data) {
    setMoveRunning(false);
    const results = data.results || [];
    const moved = results.filter(r => r.status === 'moved' || r.status === 'partial');
    results.forEach(r => {
        if (r.status === 'moved') {
            Logger.success(`Moved ${r.name} → ${r.dst} (${r.files} files, ${fmtBytes(r.bytes)})`);
        } else if (r.status === 'partial') {
            Logger.info(`Moved ${r.name} → ${r.dst}, but ${r.leftover_count + r.conflict_count} file(s) stayed in ${r.src}`
                + (r.conflict_count ? ` — ${r.conflict_count} already existed at the new place with different contents: ${r.conflicts.join(', ')}` : '')
                + (r.leftover_count ? ` — ${r.leftover_count} couldn't be removed (in use?); they're already copied: ${r.leftover.join(', ')}` : ''));
        } else if (r.status === 'skipped') {
            Logger.info(`${r.name}: already in that folder.`);
        } else {
            Logger.error(`${r.name}: not moved — ${r.note || r.status}`);
        }
    });
    if (data.error) Logger.error('Move stopped: ' + data.error);

    // Follow the current creator to its new id; keep only the ones that
    // didn't move ticked, so a retry is one click.
    const cur = currentCreatorId;
    const mine = results.find(r => r.id === cur && r.new_id && r.new_id !== cur);
    await refreshCreators(mine ? mine.new_id : cur);
    moveSelected = new Set(results.filter(r => r.status === 'failed' || r.status === 'cancelled').map(r => r.id));
    try { moveTargets = await pywebview.api.list_move_targets(); } catch (e) { /* keep */ }

    const failed = results.filter(r => r.status === 'failed').length;
    const partial = results.filter(r => r.status === 'partial').length;
    document.getElementById('moveProgressLabel').textContent =
        `${data.cancelled ? 'Stopped' : 'Done'} — moved ${moved.length}`
        + (partial ? ` (${partial} with files left behind — see the log)` : '')
        + (failed ? `, ${failed} not moved — see the log` : '');
    document.getElementById('moveBarFill').style.width = '100%';
    document.getElementById('moveProgressFile').textContent = '';
    renderMoveCreators();
    renderMoveTargets();
    document.getElementById('movePreview').innerHTML = results.map(r => moveRowHtml({
        ...r,
        status: 'r_' + r.status,
        note: r.status === 'moved' ? `${r.files} files · ${fmtBytes(r.bytes)}`
            : r.status === 'partial' ? `${r.leftover_count + r.conflict_count} file(s) stayed in the old folder — see the log`
            : r.note,
    })).join('');
    document.getElementById('moveGoBtn').disabled = true;
    showToast(failed ? `Moved ${moved.length}, ${failed} failed` : `Moved ${moved.length} creator(s)`,
        failed ? 'error' : 'success');
};
