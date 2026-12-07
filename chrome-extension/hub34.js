/* 34hub downloader — content script (34hub.tv only).
   On a /videos/<id>/… page, floats a button bottom-right that saves the
   highest-resolution rendition of the video on screen. The site streams HLS as
   unencrypted fragmented MP4 (renditions/<codec>/<res>/init.mp4 + seg_NNNN.m4s
   on its bunny CDN, which answers any Origin), so init + every segment, in
   order, is already a complete .mp4: nothing to remux. At equal resolution
   H.264 is preferred over AV1 (bigger, but plays and edits everywhere).
   The file is streamed straight to disk through the save dialog, so a 2 GB 4K
   video never sits in memory; without that API it falls back to a Blob. */
(() => {
  'use strict';

  const BOX_ID = 'hubx-box';
  const CONCURRENCY = 8;      // segments fetched at once
  const PREFER_H264 = true;   // false → take the smaller AV1 stream at equal resolution

  // ── pure helpers (also exercised by tools/pmvx_check.js) ─────────

  function videoIdFromPath(p) {
    const m = /\/videos\/([0-9a-z]{20,32})(?:\/|$)/i.exec(p || '');
    return m ? m[1] : null;
  }

  function parseAttrs(s) {
    const out = {};
    const re = /([A-Z0-9-]+)=("[^"]*"|[^,]*)/g;
    let m;
    while ((m = re.exec(s))) out[m[1]] = m[2].replace(/^"|"$/g, '');
    return out;
  }

  function parseMaster(text, base) {
    const lines = String(text || '').split(/\r?\n/);
    const variants = [];
    for (let i = 0; i < lines.length; i++) {
      if (!lines[i].startsWith('#EXT-X-STREAM-INF:')) continue;
      const a = parseAttrs(lines[i].slice(18));
      let j = i + 1;
      while (j < lines.length && (!lines[j].trim() || lines[j].startsWith('#'))) j++;
      if (j >= lines.length) continue;
      const [w, h] = (a.RESOLUTION || '0x0').split('x').map(Number);
      variants.push({
        url: new URL(lines[j].trim(), base).href,
        w, h,
        bw: +a.BANDWIDTH || 0,
        avg: +a['AVERAGE-BANDWIDTH'] || +a.BANDWIDTH || 0,
        codecs: a.CODECS || '',
      });
    }
    return variants;
  }

  function pickBest(variants, preferH264 = PREFER_H264) {
    const isH264 = (v) => /avc[13]/i.test(v.codecs);
    return [...(variants || [])].sort((x, y) => {
      if (y.h !== x.h) return y.h - x.h;
      if (isH264(x) !== isH264(y)) return (isH264(y) ? 1 : -1) * (preferH264 ? 1 : -1);
      return y.bw - x.bw;
    })[0] || null;
  }

  function parseMedia(text, base) {
    const s = String(text || '');
    if (/#EXT-X-KEY:(?![^\n]*METHOD=NONE)/.test(s)) throw new Error('stream is encrypted');
    if (/#EXT-X-BYTERANGE/.test(s)) throw new Error('byte-range playlists not supported');
    let init = null;
    let duration = 0;
    const segs = [];
    for (const l of s.split(/\r?\n/)) {
      if (l.startsWith('#EXT-X-MAP:')) init = new URL(parseAttrs(l.slice(11)).URI, base).href;
      else if (l.startsWith('#EXTINF:')) duration += parseFloat(l.slice(8)) || 0;
      else if (l.trim() && !l.startsWith('#')) segs.push(new URL(l.trim(), base).href);
    }
    if (!segs.length) throw new Error('no segments in playlist');
    return { init, segs, duration };
  }

  // The CDN folder is the page id upper-cased (ULID); the page also embeds
  // thumbnails of *other* videos, so every candidate must carry this id.
  function masterFromText(text, id) {
    const ID = String(id).toUpperCase();
    const s = String(text || '')
      .replace(/\\u002F/gi, '/').replace(/\\\//g, '/').replace(/&amp;/g, '&');
    const re = /https?:\/\/[^"'\s<>\\]+?master\.m3u8[^"'\s<>\\]*/gi;
    let m;
    while ((m = re.exec(s))) if (m[0].toUpperCase().includes(`/${ID}/`)) return m[0];
    return null;
  }

  function safeName(t) {
    return String(t || '').trim().replace(/[\\/:*?"<>|]+/g, '-').replace(/\s+/g, ' ').slice(0, 150) || 'video';
  }

  const fmtBytes = (b) => (b >= 1e9 ? `${(b / 1073741824).toFixed(2)} GB` : `${(b / 1048576).toFixed(0)} MB`);
  const resLabel = (v) => (v.h >= 2160 ? '4K' : `${v.h}p`);
  const codecLabel = (v) => (/avc/i.test(v.codecs) ? 'H.264' : /av01/i.test(v.codecs) ? 'AV1' : v.codecs.split(',')[0]);

  if (typeof module !== 'undefined') {
    module.exports = { videoIdFromPath, parseAttrs, parseMaster, pickBest, parseMedia, masterFromText, safeName };
    return;
  }

  // ── finding this video's stream ───────────────────────────────────

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function findMasterUrl(id) {
    const ID = id.toUpperCase();
    // 1. what the player already requested
    for (const e of performance.getEntriesByType('resource')) {
      if (/master\.m3u8/i.test(e.name) && e.name.toUpperCase().includes(`/${ID}/`)) return e.name;
    }
    // 2. the server-rendered state
    const fromHtml = masterFromText(document.documentElement.innerHTML, id);
    if (fromHtml) return fromHtml;
    // 3. the poster's CDN folder
    const poster = document.querySelector('video[poster]')?.getAttribute('poster') || '';
    const pm = /^(https?:\/\/[^/]+\/videos\/[^/]+)\//i.exec(poster);
    if (pm && pm[1].toUpperCase().endsWith(`/${ID}`)) return `${pm[1]}/master.m3u8`;
    return null;
  }

  function pageTitle() {
    return safeName(document.querySelector('video[aria-label]')?.getAttribute('aria-label')
      || document.querySelector('h1')?.textContent
      || document.title);
  }

  // ── UI ────────────────────────────────────────────────────────────

  function box() {
    let b = document.getElementById(BOX_ID);
    if (b) return b;
    b = document.createElement('div');
    b.id = BOX_ID;
    b.className = 'hubx-box';
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'hubx-btn';
    btn.addEventListener('click', onClick);
    const sub = document.createElement('div');
    sub.className = 'hubx-sub';
    b.append(btn, sub);
    document.body.appendChild(b);
    return b;
  }

  // state: ready | wait | busy | ok | err
  function setUI(state, label, note = '') {
    const b = box();
    const [btn, sub] = b.children;
    btn.dataset.state = state;
    btn.textContent = label;
    sub.textContent = note;
    b.hidden = false;
  }

  function hideUI() {
    const b = document.getElementById(BOX_ID);
    if (b) b.hidden = true;
  }

  function showReady() {
    const { variant: v, media } = current;
    const est = media.duration ? ` · ~${fmtBytes((v.avg * media.duration) / 8)}` : '';
    setUI('ready', `⬇ Download ${resLabel(v)}`, `${v.w}×${v.h} · ${codecLabel(v)}${est}`);
  }

  // ── resolve the page on screen ────────────────────────────────────

  let current = null;     // { id, variant, media }
  let resolving = null;   // id being resolved
  let busy = false;
  let abortCtl = null;
  let lastPath = '';

  async function resolve(id) {
    resolving = id;
    current = null;
    setUI('wait', '⬇ Finding best quality…');
    for (let attempt = 0; attempt < 10 && resolving === id; attempt++) {
      const master = findMasterUrl(id);
      if (master) {
        try {
          const variant = pickBest(parseMaster(await (await fetch(master)).text(), master));
          if (!variant) throw new Error('no renditions listed');
          const media = parseMedia(await (await fetch(variant.url)).text(), variant.url);
          if (resolving !== id) return;
          current = { id, variant, media };
          showReady();
        } catch (e) {
          if (resolving === id) setUI('err', '⚠ Could not read stream', String(e.message || e));
        }
        return;
      }
      await sleep(1500);
    }
    if (resolving === id) setUI('err', '⚠ Stream not found', 'press play once, then reload');
  }

  // ── download ──────────────────────────────────────────────────────

  async function onClick(ev) {
    ev.preventDefault();
    ev.stopPropagation();
    if (busy) { abortCtl?.abort(); return; }
    if (!current) return;
    const { variant, media } = current;
    const ext = media.init ? 'mp4' : 'ts';
    const name = `${pageTitle()} [${variant.h}p].${ext}`;
    const mime = ext === 'mp4' ? 'video/mp4' : 'video/mp2t';

    // The save dialog first, while the click still counts as a user gesture.
    let writable = null;
    let chunks = null;
    if (window.showSaveFilePicker) {
      try {
        const handle = await window.showSaveFilePicker({
          suggestedName: name,
          types: [{ description: 'Video', accept: { [mime]: [`.${ext}`] } }],
        });
        writable = await handle.createWritable();
      } catch (e) {
        if (e.name === 'AbortError') return;   // dialog cancelled
        chunks = [];
      }
    } else {
      chunks = [];
    }

    busy = true;
    abortCtl = new AbortController();
    const { signal } = abortCtl;
    const urls = (media.init ? [media.init] : []).concat(media.segs);
    let bytes = 0;
    let done = 0;
    const t0 = performance.now();

    const fetchOne = async (u) => {
      for (let a = 0; ; a++) {
        try {
          const r = await fetch(u, { signal });
          if (!r.ok) throw new Error(`HTTP ${r.status}`);
          return new Uint8Array(await r.arrayBuffer());
        } catch (e) {
          if (signal.aborted || a >= 4) throw e;
          await sleep(1000 * (a + 1));
        }
      }
    };
    const progress = () => {
      const secs = (performance.now() - t0) / 1000;
      setUI('busy', `⏳ ${((done / urls.length) * 100).toFixed(1)}% · click to cancel`,
        `${fmtBytes(bytes)}${secs > 0.5 ? ` · ${fmtBytes(bytes / secs)}/s` : ''}`);
    };
    progress();

    try {
      for (let i = 0; i < urls.length; i += CONCURRENCY) {
        const batch = await Promise.all(urls.slice(i, i + CONCURRENCY).map(fetchOne));
        for (const c of batch) {
          if (writable) await writable.write(c);
          else chunks.push(c);
          bytes += c.byteLength;
          done++;
        }
        progress();
      }
      if (writable) {
        await writable.close();
      } else {
        const url = URL.createObjectURL(new Blob(chunks, { type: mime }));
        const a = Object.assign(document.createElement('a'), { href: url, download: name });
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 60000);
      }
      setUI('ok', '✓ Saved', `${name} · ${fmtBytes(bytes)}`);
    } catch (e) {
      try { await writable?.abort(); } catch (e2) { /* ignore */ }
      if (signal.aborted) setUI('err', '✕ Cancelled', 'click to start again');
      else setUI('err', '⚠ Download failed', String(e.message || e));
    } finally {
      busy = false;
      abortCtl = null;
      chunks = null;
      setTimeout(() => { if (!busy && current) showReady(); }, 8000);
    }
  }

  // ── follow client-side navigation ─────────────────────────────────

  function tick() {
    if (location.pathname === lastPath || busy) return;   // a running download keeps the box
    lastPath = location.pathname;
    const id = videoIdFromPath(location.pathname);
    if (id) {
      resolve(id);
    } else {
      resolving = null;
      current = null;
      hideUI();
    }
  }
  setInterval(tick, 1000);
  tick();
})();
