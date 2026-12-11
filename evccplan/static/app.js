/* Charge planning: UI without a build step. All texts from data are set via textContent (no innerHTML with foreign data). */
(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const SVGNS = 'http://www.w3.org/2000/svg';
  const CAR_SVG = '<svg viewBox="0 0 320 120" aria-hidden="true"><path d="M14 86c0-9 4-15 12-18l34-10c10-14 22-24 40-30 20-6 52-6 76-2 28 5 44 18 60 34l44 8c14 3 26 8 32 16 5 7 4 12 4 16H14z"/><path class="glass" d="M82 56c8-9 16-16 30-19 20-4 40-3 56 0v21H82zM178 38c14 3 26 10 38 20h-38z"/><circle class="tyre" cx="84" cy="100" r="17"/><circle class="tyre" cx="244" cy="100" r="17"/><circle class="rim" cx="84" cy="100" r="7"/><circle class="rim" cx="244" cy="100" r="7"/></svg>';

  const S = { tab: 'plan', settings: null, status: null, pending: {}, cards: new Map(), sig: '', tz: 'Europe/Berlin', timer: null, liveTimer: null, stallSince: null, fmt: null, targets: [], lang: null, dict: {}, fallback: {}, languages: [] };

  // ------------------------------------------------------------ Helpers
  function icon(name) {
    const svg = document.createElementNS(SVGNS, 'svg');
    svg.setAttribute('class', 'ico');
    svg.setAttribute('aria-hidden', 'true');
    const use = document.createElementNS(SVGNS, 'use');
    use.setAttribute('href', '#i-' + name);
    svg.appendChild(use);
    return svg;
  }

  function el(tag, cls, ...kids) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    for (const k of kids) if (k != null) e.append(k);
    return e;
  }

  // ------------------------------------------------------------ Translations
  const LOCALES = { en: 'en-GB', de: 'de-DE' };
  const locale = () => LOCALES[S.lang] || S.lang || 'en-GB';

  function t(key, params) {
    let s = S.dict[key];
    if (s == null) s = S.fallback[key];
    if (s == null) s = key;
    if (!params) return s;
    return s.replace(/\{(\w+)\}/g, (m, name) => (name in params ? String(params[name]) : m));
  }

  async function fetchStrings(lang) {
    try {
      const r = await fetch('/locales/' + encodeURIComponent(lang) + '.json', { credentials: 'same-origin' });
      if (r.ok) return await r.json();
    } catch (e) { /* empty */ }
    return null;
  }

  // Loads the strings of a language (English as fallback) and re-renders everything.
  async function setLang(lang) {
    lang = lang || 'en';
    if (!S.fallback || !Object.keys(S.fallback).length) S.fallback = (await fetchStrings('en')) || {};
    S.dict = lang === 'en' ? S.fallback : ((await fetchStrings(lang)) || {});
    const changed = S.lang !== lang;
    S.lang = lang;
    document.documentElement.lang = lang;
    applyI18n();
    if (!changed) return;
    // Language switch: formatters, keyed cards and settings form must be rebuilt.
    S.cards.clear(); S.sig = ''; $('days').replaceChildren();
    S.inputs = null;
    if (S.fmt) S.fmt = makeFormatters(S.tz);
    if (S.status) render(S.status);
    if (S.liveData) renderLive(S.liveData);
    if (!$('view-main').hidden) {
      if (S.tab === 'history') loadHistory();
      if (S.tab === 'settings') loadSettings();
      if (S.tab === 'notify') loadNotify();
    }
  }

  // Text with `code` segments: built from text nodes and <code> elements only.
  function setRich(node, text) {
    node.replaceChildren();
    text.split('`').forEach((part, i) => { if (part) node.append(i % 2 ? el('code', null, part) : part); });
  }

  function applyI18n() {
    document.querySelectorAll('[data-i18n]').forEach((n) => { n.textContent = t(n.dataset.i18n); });
    document.querySelectorAll('[data-i18n-rich]').forEach((n) => setRich(n, t(n.dataset.i18nRich)));
    document.querySelectorAll('[data-i18n-title]').forEach((n) => { n.title = t(n.dataset.i18nTitle); });
    document.querySelectorAll('[data-i18n-aria-label]').forEach((n) => { n.setAttribute('aria-label', t(n.dataset.i18nAriaLabel)); });
    document.querySelectorAll('[data-i18n-placeholder]').forEach((n) => { n.placeholder = t(n.dataset.i18nPlaceholder); });
    document.title = t('ui.title');
    if (S.status) { $('version').textContent = S.status.version ? t('ui.version', { v: S.status.version }) : ''; }
  }

  const kwhText = (v) => Number(v).toLocaleString(locale(), { maximumFractionDigits: 1 });
  const num = (v) => { const x = v < 10 ? v.toFixed(1) : String(Math.round(v)); return S.lang === 'de' ? x.replace('.', ',') : x; };

  async function api(method, path, body) {
    const opt = { method, credentials: 'same-origin', headers: {} };
    if (method === 'POST') {
      opt.headers['Content-Type'] = 'application/json';
      opt.headers['X-CSRF'] = '1';
      opt.body = JSON.stringify(body || {});
    }
    let r;
    try { r = await fetch(path, opt); } catch (e) { return { ok: false, status: 0, data: { error: t('ui.err.unreachable') } }; }
    let data = null;
    try { data = await r.json(); } catch (e) { /* empty */ }
    return { ok: r.ok, status: r.status, data: data || {} };
  }

  let toastTimer = null;
  function toast(msg, isError) {
    const t = $('toast');
    t.textContent = msg;
    t.className = 'toast' + (isError ? ' error' : '');
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.hidden = true; }, isError ? 6000 : 2500);
  }

  // Shows the built-in graphic first, then the first loadable image from the list (e.g. custom image before default image).
  function art(box, ...srcs) {
    box.innerHTML = CAR_SVG;
    const next = (i) => {
      if (i >= srcs.length) return;
      const img = new Image();
      img.alt = '';
      img.addEventListener('load', () => box.replaceChildren(img));
      img.addEventListener('error', () => next(i + 1));
      img.src = srcs[i];
    };
    next(0);
  }

  function makeFormatters(tz) {
    const f = (o) => new Intl.DateTimeFormat(locale(), Object.assign({ timeZone: tz }, o));
    return {
      time: f({ hour: '2-digit', minute: '2-digit' }),
      dayKey: new Intl.DateTimeFormat('en-CA', { timeZone: tz, year: 'numeric', month: '2-digit', day: '2-digit' }),
      dayLong: f({ weekday: 'long', day: 'numeric', month: 'long' }),
      short: f({ weekday: 'short', day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' }),
    };
  }
  const d = (iso) => new Date(iso);

  // ------------------------------------------------------------ Login
  function showAuth(setupNeeded, minPw) {
    clearTimeout(S.timer);
    clearTimeout(S.liveTimer);
    S.liveData = null;
    $('live').hidden = true;
    $('view-main').hidden = true;
    $('view-auth').hidden = false;
    $('progress').hidden = true;
    art($('auth-art'), 'img/car.webp');
    const form = $('auth-form');
    form.dataset.mode = setupNeeded ? 'setup' : 'login';
    $('auth-lead').textContent = t(setupNeeded ? 'ui.auth.lead_setup' : 'ui.auth.lead_login');
    $('auth-submit').textContent = t(setupNeeded ? 'ui.auth.submit_setup' : 'ui.auth.submit_login');
    $('pw2-wrap').hidden = !setupNeeded;
    $('pw2').required = setupNeeded;
    $('pw1').autocomplete = setupNeeded ? 'new-password' : 'current-password';
    $('pw1').minLength = setupNeeded ? (minPw || 8) : 1;
    $('pw1').value = ''; $('pw2').value = '';
    $('auth-error').hidden = true;
    $('pw1').focus();
  }

  async function submitAuth(ev) {
    ev.preventDefault();
    const setup = $('auth-form').dataset.mode === 'setup';
    const err = (m) => { $('auth-error').textContent = m; $('auth-error').hidden = false; };
    if (setup && $('pw1').value !== $('pw2').value) return err(t('ui.auth.mismatch'));
    $('auth-submit').disabled = true;
    const r = await api('POST', setup ? '/api/setup' : '/api/login', { password: $('pw1').value });
    $('auth-submit').disabled = false;
    if (!r.ok) return err(r.data.error || t('ui.err.generic'));
    startMain();
  }

  async function boot() {
    const r = await api('GET', '/api/me');
    await applyServerLang(r.data);
    if (r.ok && r.data.authed) return startMain();
    showAuth(!!r.data.setup_needed, r.data.min_password);
  }

  async function applyServerLang(data) {
    if (Array.isArray(data.languages)) S.languages = data.languages;
    if (data.language && data.language !== S.lang) await setLang(data.language);
    else if (!S.lang) await setLang('en');
  }

  // ------------------------------------------------------------ Main view
  function startMain() {
    $('view-auth').hidden = true;
    $('view-main').hidden = false;
    art($('car-art'), 'api/personal/car', 'img/car.webp');   // custom image (logged in only) before the default image
    refresh();
    pollLive();
  }

  async function refresh() {
    clearTimeout(S.timer);
    const r = await api('GET', '/api/status');
    if (r.status === 401) { const me = await api('GET', '/api/me'); await applyServerLang(me.data); return showAuth(!!me.data.setup_needed, me.data.min_password); }
    if (r.ok) {
      if (!r.data.busy) S.pending = {};
      if (r.data.language && r.data.language !== S.lang) { S.status = null; await applyServerLang(r.data); }
      render(r.data);
    } else {
      toast(r.data.error || t('ui.err.status_load'), true);
    }
    if (S.tab === 'history' && r.ok && !r.data.busy) loadHistory();
    const busy = r.ok && r.data.busy;
    $('progress').hidden = !busy;
    $('btn-run').disabled = !!busy;
    S.timer = setTimeout(refresh, busy ? 1000 : (document.hidden ? 60000 : 15000));
  }

  const STATUS = {
    geplant: ['ui.status.geplant', 'plan', 'bolt', 'is-plan'],
    verkettet: ['ui.status.verkettet', '', 'car', ''],
    spaeter: ['ui.status.spaeter', '', 'clock', 'is-dim'],
    bahn: ['ui.status.bahn', '', 'train', 'is-bahn is-dim'],
    nah: ['ui.status.nah', '', 'walk', 'is-walk is-dim'],
    kein_ort: ['ui.status.kein_ort', '', 'pin', 'is-off is-dim'],
    adresse_unklar: ['ui.status.adresse_unklar', 'warn', 'alert', ''],
    zu_spaet: ['ui.status.zu_spaet', '', 'clock', 'is-dim'],
    unter_min: ['ui.status.unter_min', '', 'info', ''],
    ueberschneidung: ['ui.status.ueberschneidung', 'warn', 'alert', ''],
    manuell_aus: ['ui.status.manuell_aus', '', 'ban', 'is-off is-dim'],
    ziel_fehlt: ['ui.status.ziel_fehlt', 'bad', 'alert', ''],
    auto: ['ui.status.auto', '', 'car', ''],
  };

  function render(res) {
    S.status = res;
    S.tz = res.timezone || S.tz;
    S.fmt = makeFormatters(S.tz);
    S.targets = res.targets || [];
    $('version').textContent = res.version ? t('ui.version', { v: res.version }) : '';
    renderTop(res);
    renderVehicle(res);
    renderAlarm(res);
    renderItems(res);
    renderNotices(res);
  }

  function renderTop(res) {
    const evcc = $('btn-evcc');
    evcc.hidden = !res.evcc_ui_url;
    if (res.evcc_ui_url) evcc.href = res.evcc_ui_url;
    const chip = $('mode-chip');
    chip.textContent = t(res.config_dry_run ? 'ui.mode.dry' : 'ui.mode.live');
    chip.className = 'chip ' + (res.config_dry_run ? 'dry' : 'live');
    $('stamp').textContent = res.time ? t(res.stale_since ? 'ui.stamp_stale' : 'ui.stamp', { time: S.fmt.time.format(d(res.time)) }) : t('ui.stamp.none');
  }

  function renderVehicle(res) {
    const v = res.vehicle || {};
    $('v-title').textContent = v.title || t('ui.vehicle.title');
    const soc = typeof v.soc === 'number' ? v.soc : null;
    $('v-soc').textContent = soc == null ? '–' : String(Math.round(soc));
    $('v-fill').style.setProperty('--w', (soc || 0) + '%');
    $('v-bar').setAttribute('aria-label', soc == null ? t('ui.soc.unknown') : t('ui.soc.aria', { n: Math.round(soc) }));
    const dz = res.desired;
    $('v-flag').hidden = !dz;
    if (dz) { $('v-flag').style.setProperty('--x', dz.soc + '%'); $('v-flag-label').textContent = t('ui.pct', { n: dz.soc }); }

    const facts = $('v-facts');
    facts.replaceChildren();
    const chip = (ic, txt) => facts.append(el('li', 'chip', ic ? icon(ic) : null, txt));
    const st = el('li', 'chip');
    st.id = 'status-chip';
    facts.append(st);
    setStatusChip();
    if (v.car_limit != null) {
      const fixing = v.limit_fix && v.limit_fix.state === 'pending';
      const lc = el('li', fixing ? 'chip stalled' : 'chip', t('ui.fact.car_limit', { n: v.car_limit }) + (fixing ? ' · ' + t('ui.fact.limit_fixing') : ''));
      facts.append(lc);
    }
    if (v.min_soc != null) chip(null, t('ui.fact.min_soc', { n: v.min_soc }));
    if (v.mode) chip(null, t('ui.fact.evcc_mode', { mode: v.mode }));

    const box = $('plan-box');
    box.replaceChildren();
    if (dz) {
      box.append(el('p', 'plan-main', t('ui.plan.main', { soc: dz.soc, time: S.fmt.short.format(d(dz.time)) })));
      box.append(el('p', 'plan-sub', t('ui.plan.for', { title: dz.title })));
      const a = res.action || {};
      const lines = {
        set: t(res.dry_run ? 'ui.plan.set_dry' : (a.done ? 'ui.plan.set_done' : 'ui.plan.set_pending')),
        none: t('ui.plan.none_change'),
        manual: t('ui.plan.manual'),
        delete: t(res.dry_run ? 'ui.plan.delete_dry' : 'ui.plan.delete_done'),
      };
      box.append(el('p', 'plan-meta', lines[a.kind] || ''));
      if (dz.capped_from) box.append(el('p', 'plan-meta', t('ui.plan.capped', { n: dz.capped_from })));
    } else {
      box.append(el('p', 'plan-main', t('ui.plan.none')));
      if (res.skipped_reason) box.append(el('p', 'plan-meta', res.skipped_reason));
    }
  }

  function renderAlarm(res) {
    const box = $('alarm');
    const probs = res.problems || [];
    box.hidden = !probs.length;
    if (!probs.length) return;
    const ul = el('ul');
    probs.forEach((p) => ul.append(el('li', null, p)));
    box.replaceChildren(el('strong', null, t('ui.alarm.title')), ul);
    if (res.stale_since) box.append(el('p', null, t('ui.alarm.stale', { time: S.fmt.short.format(d(res.stale_since)) })));
  }

  function renderNotices(res) {
    const list = res.notices || [];
    $('notices').hidden = !list.length;
    $('notices-title').textContent = t('ui.notices.title', { n: list.length });
    const ul = $('notices-list');
    ul.replaceChildren();
    list.forEach((n) => ul.append(el('li', null, n.text + ' ', el('small', null, '(' + n.status + ')'))));
  }

  // ------------------------------------------------------------ Live status
  // Reads the value cached by the server (/api/live); the server polls evcc, never the browser, and a poll never starts a run.
  async function pollLive() {
    clearTimeout(S.liveTimer);
    const r = await api('GET', '/api/live');
    if (r.status === 401) return boot();
    if (r.ok) renderLive(r.data);
    const every = Math.max(5, Number(r.ok && r.data.interval_s) || 10) * 1000;
    S.liveTimer = setTimeout(pollLive, document.hidden ? 60000 : every);
  }

  // Single status chip at the top: not plugged in / plugged in / charging / plan active but no power flowing.
  const STALL_MS = 3 * 60000;   // evcc may need a minute or two (enable delay) before power flows
  function setStatusChip() {
    const chip = $('status-chip');
    if (!chip) return;
    const live = S.liveData && S.liveData.reachable ? S.liveData : null;
    const lp = (live && live.loadpoint) || {};
    const v = (S.status && S.status.vehicle) || {};
    const connected = typeof lp.connected === 'boolean' ? lp.connected : v.connected;
    if (connected == null) { chip.hidden = true; return; }
    chip.hidden = false;
    const charging = lp.charging === true;
    const done = !!(live && live.charge && live.charge.state === 'done');
    const wants = connected && !charging && !done && lp.plan_active === true;
    S.stallSince = wants ? (S.stallSince || Date.now()) : null;
    const stalled = wants && Date.now() - S.stallSince >= STALL_MS;
    let ic = 'plug', txt, cls = 'chip';
    if (charging) {
      ic = 'bolt'; cls += ' charging';
      txt = typeof lp.power_kw === 'number' ? t('ui.status.charging_kw', { kw: num(lp.power_kw) }) : t('ui.live.charging');
    } else if (stalled) {
      ic = 'alert'; cls += ' stalled'; txt = t('ui.status.stalled');
    } else txt = t(connected ? 'ui.fact.connected' : 'ui.fact.disconnected');
    if (stalled) chip.title = t('ui.status.stalled_title'); else chip.removeAttribute('title');
    chip.className = cls;
    chip.replaceChildren(icon(ic), txt);
  }

  function renderLive(live) {
    S.liveData = live;
    setStatusChip();
    refreshChargePanels();
    const box = $('live');
    box.hidden = false;
    const list = $('live-list'), note = $('live-note');
    list.replaceChildren();
    note.className = 'live-note';
    box.classList.toggle('is-down', live.reachable === false);
    if (live.reachable == null) { note.textContent = t('ui.live.loading'); return; }
    if (live.reachable === false) {
      note.className = 'live-note is-error';
      note.textContent = t('ui.live.unreachable') + (live.ok_time && S.fmt ? ' · ' + t('ui.live.unreachable_since', { time: S.fmt.short.format(d(live.ok_time)) }) : '')
        + (live.mqtt_error ? ' · ' + t('ui.live.mqtt_fallback', { error: live.mqtt_error }) : '');
      return;
    }
    const lp = live.loadpoint || {}, site = live.site || {};
    let rows = 0;
    const row = (label, value, unit, cls) => { rows++; list.append(el('div', 'live-row' + (cls ? ' ' + cls : ''), el('dt', null, label), el('dd', null, num(value) + ' ' + unit))); };
    if (typeof lp.power_kw === 'number') row(t('ui.live.power'), lp.power_kw, t('ui.unit.kw'));
    if (typeof lp.soc === 'number') row(t('ui.live.soc'), lp.soc, t('ui.unit.pct'));
    if (typeof lp.energy_kwh === 'number') row(t('ui.live.energy'), lp.energy_kwh, t('ui.unit.kwh'));
    let first = true;
    const siteRow = (label, value, unit) => { row(label, value, unit, first ? 'site-first' : ''); first = false; };
    if (typeof site.pv_kw === 'number') siteRow(t('ui.live.pv'), site.pv_kw, t('ui.unit.kw'));
    if (typeof site.grid_kw === 'number') siteRow(t(site.grid_kw < 0 ? 'ui.live.grid_export' : 'ui.live.grid_import'), Math.abs(site.grid_kw), t('ui.unit.kw'));
    if (typeof site.home_kw === 'number') siteRow(t('ui.live.home'), site.home_kw, t('ui.unit.kw'));
    if (!rows) note.textContent = t('ui.live.no_data');
    else if (live.time && S.fmt) note.textContent = t('ui.live.updated', { time: S.fmt.time.format(d(live.time)) });
    else note.textContent = '';
    if (live.mqtt_error) {
      note.className = 'live-note is-error';
      note.textContent += (note.textContent ? ' · ' : '') + t('ui.live.mqtt_fallback', { error: live.mqtt_error });
    } else if (live.source) {
      note.textContent += (note.textContent ? ' · ' : '') + t(live.source === 'mqtt' ? 'ui.live.source_mqtt' : 'ui.live.source_http');
    }
  }


  // ------------------------------------------------------------ Planned charge (window, progress, cost)
  // All numbers come from the server: the live view (evcc state) for the charge that is next, an estimate for the other
  // planned ones. This only draws them. A panel sits in the calendar card of the planned charge.
  const minutesText = (m) => (m >= 60 ? t('ui.charge.hours_minutes', { h: Math.floor(m / 60), m: m % 60 }) : t('ui.charge.minutes', { m }));

  function money(value, currency, digits) {
    try {
      return new Intl.NumberFormat(locale(), { style: 'currency', currency: currency || 'EUR', minimumFractionDigits: 2, maximumFractionDigits: digits || 2 }).format(value);
    } catch (e) { return num(value) + ' ' + (currency || ''); }
  }

  // A bubble whose explanation shows on hover (native tooltip, no script).
  function chipTip(text, tip) { const li = el('li', 'chip', text); li.title = tip; return li; }

  function buildChargePanel(title) {
    const p = {};
    p.root = el('section', 'cp');
    p.root.hidden = true;
    p.root.setAttribute('aria-label', t('ui.charge.aria'));
    p.facts = el('ul', 'facts');
    p.window = el('p', 'cp-window');
    p.window.hidden = !title;                       // in a calendar card the times are in its "charged" line
    p.note = el('p', 'live-note');
    p.root.append(...(title ? [el('h3', null, t('ui.charge.title'))] : []), p.facts, p.window, p.note);
    return p;
  }

  function renderChargePanel(p, c, tripKwh) {
    if (!c || !S.fmt) { p.root.hidden = true; return; }
    p.root.hidden = false;
    const f = S.fmt, w = c.window || {};
    p.facts.replaceChildren(el('li', 'chip' + (c.state === 'charging' ? ' charging' : ''), t('ui.charge.state_' + c.state)));
    if (w.hours > 0 && c.state !== 'done') p.facts.append(el('li', 'chip', t('ui.charge.duration', { h: num(w.hours) })));
    p.window.textContent = c.state === 'done' ? t('ui.charge.target_at', { soc: c.target, time: f.time.format(d(c.deadline)) })
      : t(w.estimated ? 'ui.charge.window_est' : 'ui.charge.window', { start: f.short.format(d(w.start)), end: f.time.format(d(w.end)) });

    // bubbles: state, duration, energy planned for the trip (there, back, reserve), cost
    if (typeof tripKwh === 'number') p.facts.append(chipTip(t('ui.charge.kwh_trip', { kwh: kwhText(tripKwh) }), t('ui.charge.tip_trip')));
    const cost = c.cost;
    if (cost) {
      p.facts.append(cost.est != null
        ? chipTip(t('ui.charge.cost_pv', { est: money(cost.est, cost.currency), max: money(cost.max, cost.currency) }),
          cost.est_free != null ? t('ui.charge.tip_cost_pv_feedin', { free: money(cost.est_free, cost.currency), feed: money(cost.feedin, cost.currency, 3) }) : t('ui.charge.tip_cost_pv'))
        : chipTip(t('ui.charge.cost', { cost: money(cost.max, cost.currency) }), t('ui.charge.tip_cost')));
    }
    p.note.hidden = !cost;
    if (!cost) return;
    const src = cost.source === 'forecast' ? ' (' + t('ui.charge.price_forecast') + ')' : '';
    p.note.textContent = t('ui.charge.cost_detail', { kwh: kwhText(cost.kwh), price: money(cost.price, cost.currency, 3) }) + src
      + (cost.pv_kwh ? '. ' + t('ui.charge.pv_note', { kwh: kwhText(cost.pv_kwh) }) : '')
      + (cost.estimated_start ? '. ' + t('ui.charge.cost_est', { soc: num(c.start_soc) }) : '');
  }

  // Actual ("Ist", current state of charge) and expected ("Soll", where the plan wants it right now) on the card's own bar,
  // next to the target flag, so a deviation is visible at once.
  function setMarkers(c, live) {
    const mark = (node, label, v) => {
      node.hidden = typeof v !== 'number';
      if (node.hidden) return;
      node.style.setProperty('--x', Math.min(100, Math.max(0, v)) + '%');
      node.lastChild.textContent = t(label, { n: num(v) });
    };
    mark(c.ist, 'ui.charge.mark_ist', live ? live.soc : null);
    mark(c.soll, 'ui.charge.mark_soll', live && live.progress ? live.progress.expected_soc : null);
    c.bar.classList.toggle('has-marks', !c.ist.hidden || !c.soll.hidden);
  }

  // Energy planned for the trip: there, back and the reserve, in kWh (null when there is no computed demand).
  function tripKwh(it) {
    const cap = S.status && S.status.vehicle && S.status.vehicle.capacity;
    const target = it.target_chain != null ? it.target_chain : it.target_alone;      // what the bar shows: there, back, reserve incl. rounding
    return it.need_soc != null && cap && target != null ? target / 100 * cap : null;
  }

  // "Planned charge a % → b %, from - to (+n late)" instead of "charged by": levels and charging window, delay against the plan time.
  function setReadyLine(c, it, view) {
    if (!view || !view.window || !view.window.start || !it.ready_by || view.state === 'done') return;
    // the car cannot charge while it is out on an earlier trip: the window starts when it is back
    const b = d(view.window.end);
    let a = d(view.window.start);
    for (const o of items()) {
      if (o.key !== it.key && o.depart && o.back_home && d(o.depart) <= a && a < d(o.back_home) && d(o.back_home) < b) a = d(o.back_home);
    }
    const f = S.fmt;
    const sameDay = f.dayKey.format(a) === f.dayKey.format(b);
    const late = Math.round((b - d(it.ready_by)) / 60000);
    const s = view.split;                           // part of it has to be charged before a trip inside the window
    const text = s ? t('ui.card.charged_split', { from: num(Math.round(view.start_soc)), mid: num(s.soc), until: f.short.format(d(s.time)), trip: s.title, after: num(s.after ?? s.soc), to: num(view.target), start: f.time.format(d(s.back)), end: f.time.format(b) })
      : t('ui.card.charged_from_to', { from: num(Math.round(view.start_soc)), to: num(view.target), start: f.short.format(a), end: (sameDay ? f.time : f.short).format(b) });
    c.ready.replaceChildren(icon('clock'), text
      + (late >= 3 ? ' (' + t('ui.card.late', { m: minutesText(late) }) + ')' : ''));
  }

  // Live view for the first planned item (if it is the plan evcc charges for), estimates for the others. A live view
  // that belongs to no card (e.g. a repeating plan in evcc) gets a panel of its own above the calendar.
  function refreshChargePanels() {
    if (!S.status || !S.fmt) return;
    if (!S.standalone) { S.standalone = buildChargePanel(true); $('charge-slot').append(S.standalone.root); }
    const list = items();
    const live = S.liveData && S.liveData.reachable ? S.liveData.charge : null;
    const first = list.find((i) => i.status === 'geplant');
    let used = false;
    for (const it of list) {
      const c = S.cards.get(it.key);
      if (!c) continue;
      let view = it.charge_est || null;
      if (live && it === first && it.ready_by && Math.abs(d(live.deadline) - d(it.ready_by)) < 120000) { view = live; used = true; }
      renderChargePanel(c.cp, view, tripKwh(it));
      setMarkers(c, view === live ? live : null);
      setReadyLine(c, it, view);
    }
    renderChargePanel(S.standalone, live && !used ? live : null);
  }

  // ------------------------------------------------------------ Events
  // Appointments that need no charging are hidden by default; problems and everything planned stay visible.
  const QUIET = new Set(['unter_min', 'bahn', 'nah', 'kein_ort', 'manuell_aus']);
  function renderItems(res) {
    const all = res.items || [];
    // not yet planned (later / after a no-charge head) and fine on the default charge: evcc charges it anyway
    const min = res.vehicle && res.vehicle.min_soc;
    const isQuiet = (i) => QUIET.has(i.status)
      || ((i.status === 'auto' || i.status === 'spaeter') && i.target_alone != null && min != null && i.target_alone <= min);
    const quiet = all.filter(isQuiet).length;
    const items = S.showAll ? all : all.filter((i) => !isQuiet(i));
    const btn = $('btn-filter');
    btn.hidden = quiet === 0;
    btn.textContent = S.showAll ? t('ui.filter.hide') : t('ui.filter.show', { n: quiet });
    const fresh = S.cards.size === 0;
    const seen = new Set();
    for (const it of items) {
      seen.add(it.key);
      let c = S.cards.get(it.key);
      if (!c) { c = buildCard(it.key); c.root.classList.add('fresh'); S.cards.set(it.key, c); }
      updateCard(c, it);
    }
    for (const [k, c] of S.cards) if (!seen.has(k)) { c.root.remove(); S.cards.delete(k); }

    const sig = items.map((i) => S.fmt.dayKey.format(d(i.start)) + i.key).join('|');
    if (sig !== S.sig) {
      S.sig = sig;
      const wrap = document.createDocumentFragment();
      const today = S.fmt.dayKey.format(d(res.now || res.time));
      const tomorrow = S.fmt.dayKey.format(new Date(d(res.now || res.time).getTime() + 86400000));
      let curDay = null, rail = null;
      for (const it of items) {
        const day = S.fmt.dayKey.format(d(it.start));
        if (day !== curDay) {
          curDay = day;
          const sec = el('section', 'day');
          const rel = day === today ? t('ui.day.today') : day === tomorrow ? t('ui.day.tomorrow') : '';
          sec.append(el('div', 'day-head', el('h2', null, S.fmt.dayLong.format(d(it.start))), rel ? el('span', null, rel) : null));
          rail = el('div', 'rail');
          sec.append(rail);
          wrap.append(sec);
        }
        rail.append(S.cards.get(it.key).root);
      }
      $('days').replaceChildren(wrap);
    }
    const empty = $('empty');
    empty.hidden = items.length > 0;
    if (!items.length) empty.textContent = t(res.error ? 'ui.empty.calendar_error' : quiet ? 'ui.empty.filtered' : 'ui.empty.none');
    if (fresh) setTimeout(() => S.cards.forEach((c) => c.root.classList.remove('fresh')), 1200);
    refreshChargePanels();
  }

  function buildCard(key) {
    const r = {};
    r.root = el('article', 'card');
    r.when = el('span', 'when');
    r.title = el('h3');
    r.badge = el('span', 'badge');
    r.meta = el('div', 'meta');
    r.detail = el('p', 'detail');
    r.charge = el('div', 'charge');
    r.bar = el('div', 'bar');
    r.bar.setAttribute('role', 'img');
    r.flag = el('span', 'flag', (r.flagLabel = el('span', 'flag-label')));
    r.ist = el('span', 'mark ist', el('i'), el('span', 'mark-label'));
    r.soll = el('span', 'mark soll', el('i'), el('span', 'mark-label'));
    r.ist.hidden = r.soll.hidden = true;
    r.legend = el('div', 'legend');
    r.ready = el('span', 'ready');
    r.charge.append(r.bar, r.legend, r.ready);
    r.cp = buildChargePanel(false);

    // Bedienung
    r.mode = el('div', 'seg-ctl');
    r.mode.setAttribute('role', 'radiogroup');
    r.mode.setAttribute('aria-label', t('ui.card.mode_aria'));
    r.modeBtns = {};
    [['', t('ui.card.mode_auto'), null], ['car', t('ui.card.mode_car'), 'car'], ['none', t('ui.card.mode_none'), 'ban']].forEach(([val, txt, ic]) => {
      const b = el('button', null, ic ? icon(ic) : null, txt);
      b.type = 'button';
      b.setAttribute('role', 'radio');
      b.addEventListener('click', () => change(key, { mode: val || null, target: val === 'none' ? null : cur(key).target }));
      r.modeBtns[val] = b;
      r.mode.append(b);
    });
    r.sel = el('select', 'sel');
    r.sel.id = 'sel-' + btoa(unescape(encodeURIComponent(key))).replace(/[^A-Za-z0-9]/g, '').slice(0, 40);
    r.optAuto = el('option');
    r.optAuto.value = '';
    r.sel.append(r.optAuto);
    S.targets.forEach((t) => { const o = el('option', null, t + ' %'); o.value = String(t); r.sel.append(o); });
    r.sel.addEventListener('change', () => {
      const t = r.sel.value === '' ? null : parseInt(r.sel.value, 10);
      const m = cur(key).mode;
      change(key, { mode: t != null && !m ? 'car' : m, target: t });
    });
    const lab = el('label', 'ctl', t('ui.card.target'), r.sel);
    lab.htmlFor = r.sel.id;
    r.reset = el('button', 'link', t('ui.card.reset'));
    r.reset.type = 'button';
    r.reset.addEventListener('click', () => change(key, { mode: null, target: null }));
    r.pre = el('input');
    r.pre.type = 'checkbox';
    r.pre.addEventListener('change', () => togglePrecond(key, r.pre));
    r.preText = el('span');
    r.preLab = el('label', 'precond', r.pre, r.preText);
    r.controls = el('div', 'controls', r.mode, lab, r.preLab, r.reset);

    r.root.append(el('div', 'head', r.when, r.title, r.badge), r.meta, r.detail, r.charge, r.cp.root, r.controls);
    r.key = key;
    return r;
  }

  const items = () => (S.status && S.status.items) || [];
  function cur(key) {
    if (S.pending[key]) return S.pending[key];
    const it = items().find((i) => i.key === key) || {};
    return { mode: it.override_mode || null, target: it.override_target == null ? null : it.override_target };
  }

  function updateCard(c, it) {
    const st = STATUS[it.status] || [null, '', 'info', ''];
    const stLabel = st[0] ? t(st[0]) : it.status;
    const o = cur(it.key);
    c.root.className = 'card ' + st[3] + (c.root.classList.contains('fresh') ? ' fresh' : '');
    c.when.textContent = S.fmt.time.format(d(it.start)) + '–' + S.fmt.time.format(d(it.end));
    c.title.replaceChildren(it.title || t('ui.card.untitled'));
    if (it.calendar) c.title.append(' ', el('span', 'cal', it.calendar));
    c.badge.className = 'badge ' + st[1];
    c.badge.replaceChildren(icon(st[2]), it.unclear ? t('ui.card.unclear', { label: stLabel }) : stLabel);

    // Meta row
    c.meta.replaceChildren();
    const where = it.place || it.location;
    if (where) { const s = el('span', null, icon('pin'), where); s.title = it.location || ''; c.meta.append(s); }
    if (it.leg_in_km != null) c.meta.append(el('span', null, icon('route'), t('ui.card.km_leg', { km: num(it.leg_in_km), from: it.leg_from, min: it.leg_in_min })));
    else if (it.km != null) c.meta.append(el('span', null, icon('route'), t(it.estimated ? 'ui.card.km_est' : 'ui.card.km', { km: num(it.km), min: it.drive_min })));
    if (it.kwh100 != null) c.meta.append(el('span', null, icon('temp'), it.temp_c == null ? t('ui.card.temp_unknown_kwh', { kwh: num(it.kwh100) }) : t('ui.card.temp_kwh', { temp: num(it.temp_c), kwh: num(it.kwh100) })));
    if (it.tour_size > 1) c.meta.append(el('span', null, icon('route'), t('ui.card.tour', { n: it.tour_size, km: num(it.tour_km) })));
    c.meta.hidden = !c.meta.children.length;

    // Charge bar
    const T = it.target_chain != null ? it.target_chain : it.target_alone;
    c.charge.hidden = T == null;
    let short = false;
    if (T != null) {
      c.bar.replaceChildren();
      c.legend.replaceChildren();
      const seg = (cls, w) => { const s = el('span', 'seg ' + cls); s.style.setProperty('--w', w + '%'); c.bar.append(s); };
      if (it.manual || it.need_soc == null) {
        seg('manual', T);
        c.legend.append(el('span', null, t('ui.card.manual_target')));
      } else {
        // Tour head: there, legs between the appointments, back; follower: its leg (and the way home when it is the last one)
        const isLeg = it.leg_in_soc != null;
        const parts = isLeg ? [['out', 'l-leg', t('ui.card.leg_between'), it.leg_in_soc]] : [['out', 'l-out', t('ui.card.leg_out'), it.tour_out_soc != null ? it.tour_out_soc : it.need_soc / 2]];
        if (it.tour_legs_soc && it.tour_legs_soc.length) parts.push(['leg', 'l-leg', t('ui.card.leg_between'), it.tour_legs_soc.reduce((a, b) => a + b, 0)]);
        const home = isLeg ? it.leg_home_soc : (it.tour_back_soc != null ? it.tour_back_soc : it.need_soc / 2);
        if (home != null) parts.push(['back', 'l-back', t('ui.card.leg_back'), home]);
        let used = parts.reduce((a, p) => a + p[3], 0);
        const free = T - used;
        short = free < 0;
        const scale = short ? T / used : 1;            // too low a target: squeeze the trip into the bar
        for (const p of parts) seg(p[0], p[3] * scale);
        seg('reserve', Math.max(0, free));
        const li = (cls, label, v) => { const s = el('span', cls, el('i'), label + ' '); s.append(el('b', null, num(v) + ' %')); c.legend.append(s); };
        for (const p of parts) li(p[1], p[2], p[3]);
        li('l-reserve', t('ui.card.leg_reserve'), Math.max(0, free));
      }
      c.flag.style.setProperty('--x', T + '%');
      c.flagLabel.textContent = t('ui.pct', { n: T });
      c.bar.append(c.flag, c.ist, c.soll);
      c.bar.setAttribute('aria-label', t('ui.card.target_aria', { n: T }));
      c.ready.replaceChildren();
      if (it.ready_by) c.ready.append(icon('clock'), t('ui.card.ready_by', { time: S.fmt.short.format(d(it.ready_by)) }));
    }

    c.detail.className = 'detail' + (short || it.status === 'ziel_fehlt' ? ' alert' : '');
    c.detail.textContent = short ? t('ui.card.too_low') : (it.detail || '');
    c.detail.hidden = !c.detail.textContent;

    // Bedienung
    const modeKey = o.mode || '';
    for (const [k, b] of Object.entries(c.modeBtns)) b.setAttribute('aria-checked', String(k === modeKey));
    const auto = it.target_alone;
    c.optAuto.textContent = auto != null ? t('ui.card.auto_pct', { n: auto }) : t(it.has_location ? 'ui.card.auto' : 'ui.card.pick');
    if (document.activeElement !== c.sel) c.sel.value = o.target == null ? '' : String(o.target);
    c.reset.hidden = !(o.mode || o.target != null);
    const pc = it.precond;
    c.preLab.hidden = !pc;
    if (pc) {
      if (document.activeElement !== c.pre) c.pre.checked = pc.on;
      const from = pc.on && pc.lead_min > 0 ? new Date(d(it.depart).getTime() - pc.lead_min * 60000) : null;
      c.preText.textContent = from ? t('ui.card.precond_from', { time: S.fmt.time.format(from) }) : t('ui.card.precond');
    }
  }

  async function change(key, v) {
    S.pending[key] = v;
    const c = S.cards.get(key);
    const it = items().find((i) => i.key === key);
    if (c && it) updateCard(c, it);
    $('progress').hidden = false;
    const r = await api('POST', '/api/override', { key, mode: v.mode, target: v.target });
    if (!r.ok) { delete S.pending[key]; toast(r.data.error || t('ui.err.override_save'), true); }
    refresh();
  }

  async function togglePrecond(key, box) {
    $('progress').hidden = false;
    const r = await api('POST', '/api/precondition', { key, on: box.checked });
    if (!r.ok) { box.checked = !box.checked; toast(r.data.error || t('ui.err.override_save'), true); }
    box.blur();
    refresh();
  }

  // ------------------------------------------------------------ Tabs
  function showTab(name) {
    S.tab = name;
    document.querySelectorAll('#tabs button').forEach((b) => {
      if (b.dataset.tab === name) b.setAttribute('aria-current', 'page'); else b.removeAttribute('aria-current');
    });
    $('tab-plan').hidden = name !== 'plan';
    $('tab-history').hidden = name !== 'history';
    $('tab-settings').hidden = name !== 'settings';
    $('tab-notify').hidden = name !== 'notify';
    if (name === 'history') loadHistory();
    if (name === 'settings') loadSettings();
    if (name === 'notify') loadNotify();
  }

  // ------------------------------------------------------------ History
  function runText(r) {
    if (r.kind === 'session') {
      const parts = [t('ui.hist.session', { kwh: kwhText(r.kwh), price: money(r.price, r.currency) })];
      if (typeof r.solar === 'number') parts.push(t('ui.hist.session_solar', { n: r.solar }));
      if (typeof r.soc_start === 'number' && typeof r.soc_end === 'number') parts.push(t('ui.hist.session_soc', { a: Math.round(r.soc_start), b: Math.round(r.soc_end) }));
      return ['ok', parts.join(' · ')];
    }
    if (!r.ok) return ['bad', t('ui.hist.error', { error: r.error || t('ui.hist.unknown') })];
    const plan = r.soc != null ? t('ui.hist.plan', { soc: r.soc, time: S.fmt.short.format(d(r.plan_time)), title: r.title }) : null;
    const a = r.action;
    if (a === 'set') return [r.done ? 'ok' : '', t(r.done ? 'ui.hist.set_done' : (r.dry_run ? 'ui.hist.set_dry' : 'ui.hist.set_failed'), { plan })];
    if (a === 'delete') return [r.done ? 'ok' : '', t(r.done ? 'ui.hist.delete_done' : 'ui.hist.delete_dry')];
    if (a === 'manual') return ['warn', t('ui.hist.manual')];
    return ['', plan ? t('ui.hist.no_change', { plan }) : t('ui.plan.none')];
  }

  const HIST_PAGE = 20;

  async function loadHistory(more) {
    const shown = $('runs-list').children.length;
    const offset = more ? shown : 0;
    const limit = more ? HIST_PAGE : Math.min(Math.max(HIST_PAGE, shown), 100);   // a refresh keeps the pages already loaded
    const r = await api('GET', '/api/history?limit=' + limit + '&offset=' + offset);
    if (r.status === 401) return boot();
    if (!r.ok) return toast(r.data.error || t('ui.err.history_load'), true);
    if (!S.fmt) S.fmt = makeFormatters(S.tz);
    const runs = r.data.runs || [];
    const ul = $('runs-list');
    if (!more) ul.replaceChildren();
    const last = r.data.last || {};
    $('runs-last').textContent = last.time ? t('ui.hist.last', { time: S.fmt.short.format(d(last.time)) }) : '';
    runs.forEach((run) => {
      const [cls, txt] = runText(run);
      const li = el('li', 'run ' + cls);
      li.append(el('span', 'run-time', S.fmt.short.format(d(run.time))),
        run.kind === 'session' ? el('span', 'chip', icon('bolt'), t('ui.hist.charge')) : el('span', 'chip ' + (run.dry_run ? 'dry' : 'live'), t(run.dry_run ? 'ui.hist.dry' : 'ui.hist.live')),
        el('span', 'run-text', txt));
      if (run.count > 1) li.append(el('span', 'run-note', t('ui.hist.repeat', { n: run.count, time: S.fmt.short.format(d(run.last_time)) })));
      if (run.problems) li.append(el('span', 'run-note', t(run.problems > 1 ? 'ui.hist.problems_many' : 'ui.hist.problems_one', { n: run.problems })));
      (run.problem_texts || []).forEach((p) => li.append(el('p', 'run-problem', p)));
      ul.append(li);
    });
    $('runs-empty').hidden = ul.children.length > 0;
    $('runs-more').hidden = ul.children.length >= (r.data.total || 0);
  }

  // ------------------------------------------------------------ Settings
  const GROUPS = [
    ['consumption', [['warm', 'kwh100'], ['cold', 'kwh100'], ['temp_threshold_c', 'c']]],
    ['charging', [['reserve_soc', 'pct'], ['unclear_cap_soc', 'pct'], ['charge_power_kw', 'kw'], ['charge_loss_margin', ''], ['vehicle_limit_min', 'pct'], ['limit_auto', '']]],
    ['trips', [['min_car_km', 'km'], ['manual_drive_min', 'min'], ['time_buffer_min', 'min'], ['return_buffer_min', 'min'], ['charge_buffer_min', 'min'], ['cold_buffer_min', 'min'], ['chain_window_h', 'h']]],
    ['planning', [['horizon_days', 'days'], ['run_every_min', 'min'], ['ors_min_confidence', '']]],
    ['precond', [['precond_threshold_c', 'c'], ['precond_target_c', 'c'], ['precond_heater_kw', 'kw']]],
    ['live', [['live_poll_s', 's']]],
    ['mqtt', [['mqtt_enabled', ''], ['mqtt_host', ''], ['mqtt_port', ''], ['mqtt_user', ''], ['mqtt_read', ''], ['mqtt_topic', ''],
              ['mqtt_publish', ''], ['mqtt_publish_topic', ''], ['mqtt_control', '']]],
  ];

  // Language name in its own language (fallback: the code).
  function langName(code) {
    try { return new Intl.DisplayNames([code], { type: 'language' }).of(code) || code; } catch (e) { return code; }
  }

  function buildSettings(data) {
    const box = $('settings-groups');
    box.replaceChildren();
    S.inputs = {};
    const langs = Array.isArray(data.languages) && data.languages.length ? data.languages : S.languages;
    const gen = el('fieldset', 'group', el('legend', null, t('ui.set.group.general')));
    const lsel = el('select', 'sel');
    lsel.id = 'set-language';
    langs.forEach((code) => { const o = el('option', null, langName(code)); o.value = code; lsel.append(o); });
    S.langSel = lsel;
    gen.append(el('label', 'field row', el('span', null, t('ui.set.language')), el('span', 'inp', lsel)));
    box.append(gen);
    GROUPS.forEach(([group, fields]) => {
      const fs = el('fieldset', 'group', el('legend', null, t('ui.set.group.' + group)));
      fields.forEach(([key, unitKey]) => {
        const label = t('ui.set.' + key), unit = unitKey ? t('ui.unit.' + unitKey) : '';
        const lim = data.limits[key];
        if (!lim || (lim.bool && key === 'limit_auto' && !data.limit_entity)) return;   // needs ha.charge_limit in config.yaml
        const inp = el('input');
        inp.id = 'set-' + key;
        if (lim.bool) {
          inp.type = 'checkbox';
        } else if (lim.text) {
          inp.type = 'text';
          inp.maxLength = lim.max;
          inp.autocomplete = 'off';
        } else {
          inp.type = 'number';
          inp.min = lim.min; inp.max = lim.max;
          inp.step = lim.int ? '1' : 'any';
          inp.required = true;
        }
        S.inputs[key] = inp;
        const lab = el('label', 'field row', el('span', null, label), el('span', 'inp', inp, el('em', null, unit || '')));
        fs.append(lab);
      });
      if (group === 'mqtt') fs.append(el('p', 'hint', t('ui.set.mqtt_hint')));
      box.append(fs);
    });
  }

  function fillSettings(data) {
    S.settings = data;
    if (S.langSel) S.langSel.value = data.values.language || S.lang;
    for (const [key, inp] of Object.entries(S.inputs)) {
      if (inp.type === 'checkbox') inp.checked = data.values[key] === true;
      else inp.value = String(data.values[key] == null ? '' : data.values[key]);
      inp.parentElement.parentElement.classList.toggle('changed', data.changed.includes(key));
    }
    const ul = $('rules-list');
    ul.replaceChildren();
    data.values.rules.forEach((r) => addRuleRow(r.match, r.mode));
      $('settings-reset').hidden = !data.changed.length;
  }

  function addRuleRow(match, mode) {
    const m = el('input');
    m.type = 'text'; m.maxLength = 40; m.value = match || ''; m.placeholder = t('ui.rules.placeholder');
    m.setAttribute('aria-label', t('ui.rules.keyword'));
    const sel = el('select');
    [['auto', t('ui.rules.auto')], ['bahn', t('ui.rules.bahn')]].forEach(([v, t]) => { const o = el('option', null, t); o.value = v; sel.append(o); });
    sel.value = mode || 'auto';
    sel.setAttribute('aria-label', t('ui.rules.class'));
    const rm = el('button', 'link', t('ui.rules.remove'));
    rm.type = 'button';
    const li = el('li', 'rule', m, sel, rm);
    rm.addEventListener('click', () => li.remove());
    $('rules-list').append(li);
    return m;
  }

  function readRules() {
    return Array.from($('rules-list').children).map((li) => ({ match: li.querySelector('input').value.trim(), mode: li.querySelector('select').value }))
      .filter((r) => r.match);
  }

  async function loadSettings() {
    const r = await api('GET', '/api/settings');
    if (r.status === 401) return boot();
    if (!r.ok) return toast(r.data.error || t('ui.err.settings_load'), true);
    if (!S.inputs) buildSettings(r.data);
    fillSettings(r.data);
    const c = await api('GET', '/api/climate');
    if (c.ok) renderClimate(c.data);
  }

  // One climate entity per evcc vehicle: pick from the list or type it (hidden entities).
  function renderClimate(data) {
    S.climate = data;
    const old = $('climate-group');
    if (old) old.remove();
    if (!data.available || !data.vehicles.length) return;
    const list = el('datalist');
    list.id = 'climate-list';
    data.entities.forEach((e) => { const o = el('option', null, e.name); o.value = e.id; list.append(o); });
    const fs = el('fieldset', 'group climate', el('legend', null, t('ui.set.group.climate')), list);
    fs.id = 'climate-group';
    data.vehicles.forEach((v) => {
      const inp = el('input');
      inp.type = 'text';
      inp.maxLength = 255;
      inp.autocomplete = 'off';
      inp.placeholder = 'climate.…';
      inp.setAttribute('list', 'climate-list');
      inp.value = data.mapping[v.name] || '';
      inp.dataset.vehicle = v.name;
      fs.append(el('label', 'field row', el('span', null, v.title), el('span', 'inp', inp)));
    });
    fs.append(el('p', 'hint', t('ui.set.climate_hint')));
    if (data.ha_error) fs.append(el('p', 'form-error', data.ha_error));
    $('settings-groups').append(fs);
  }

  function readClimate() {
    const out = {};
    document.querySelectorAll('#climate-group input').forEach((inp) => {
      const v = inp.value.trim();
      if (v !== (S.climate.mapping[inp.dataset.vehicle] || '')) out[inp.dataset.vehicle] = v;
    });
    return out;
  }

  async function saveSettings(ev) {
    ev.preventDefault();
    const cur = S.settings.values, values = {};
    for (const [key, inp] of Object.entries(S.inputs)) {
      const text = inp.type === 'text';
      const v = inp.type === 'checkbox' ? inp.checked : text ? inp.value.trim() : Number(inp.value);
      if (!text && inp.type !== 'checkbox' && (inp.value === '' || Number.isNaN(v))) continue;
      if (v !== cur[key]) values[key] = v;
    }
    if (S.langSel && S.langSel.value && S.langSel.value !== cur.language) values.language = S.langSel.value;
    const rules = readRules();
    if (JSON.stringify(rules) !== JSON.stringify(cur.rules)) values.rules = rules;
    const err = $('settings-error');
    err.hidden = true;
    const mapping = readClimate();
    if (!Object.keys(values).length && !Object.keys(mapping).length) return toast(t('ui.set.nothing'));
    const fail = (r) => { err.textContent = r.data.error || t('ui.err.generic'); err.hidden = false; };
    $('settings-save').disabled = true;
    if (Object.keys(mapping).length) {
      const c = await api('POST', '/api/climate', { mapping });
      if (!c.ok) { $('settings-save').disabled = false; return fail(c); }
      renderClimate(c.data);
    }
    const r = Object.keys(values).length ? await api('POST', '/api/settings', { values }) : null;
    $('settings-save').disabled = false;
    if (r && !r.ok) return fail(r);
    if (r) {
      await afterSettings(r.data);
      if (values.language) loadSettings();     // the rebuilt form needs the climate group again
    }
    toast(t('ui.set.saved'));
    refresh();
  }

  // Takes over saved settings; switches the UI language if it changed.
  async function afterSettings(data) {
    S.settings = data;
    const lang = data.values && data.values.language;
    if (lang && lang !== S.lang) {
      if (Array.isArray(data.languages)) S.languages = data.languages;
      await setLang(lang);   // rebuilds the settings form (S.inputs = null) when the settings tab is visible
      if (S.inputs) return;
      buildSettings(data);
    }
    fillSettings(data);
  }

  async function resetSettings() {
    const r = await api('POST', '/api/settings', { reset: true });
    if (!r.ok) return toast(r.data.error || t('ui.err.generic'), true);
    await afterSettings(r.data);
    toast(t('ui.set.reset_done'));
    refresh();
  }

  // ------------------------------------------------------------ Notifications
  async function loadNotify() {
    const r = await api('GET', '/api/notify');
    if (r.status === 401) return boot();
    if (!r.ok) return toast(r.data.error || t('ui.err.settings_load'), true);
    renderNotify(r.data);
  }

  function renderNotify(data) {
    S.notify = data;
    const tbl = $('notify-matrix');
    tbl.replaceChildren();
    const head = el('tr', null, el('td'));
    data.entities.forEach((e) => {
      const test = el('button', 'link', t('ui.ntf.test'));
      test.type = 'button';
      test.addEventListener('click', () => testNotify(e.id));
      const th = el('th', null, e.name, el('br'), test);
      th.scope = 'col'; th.title = e.id;
      head.append(th);
    });
    tbl.append(el('thead', null, head));
    const body = el('tbody');
    if (!data.entities.length) {
      const td = el('td', 'empty', t('ui.ntf.none'));
      td.colSpan = 2;
      body.append(el('tr', null, td));
    } else {
      data.categories.forEach((c) => {
        const th = el('th', null, t('ui.ntf.cat.' + c), el('small', null, t('ui.ntf.cat_hint.' + c)));
        th.scope = 'row';
        const row = el('tr', null, th);
        data.entities.forEach((e) => {
          const cb = el('input');
          cb.type = 'checkbox'; cb.dataset.cat = c; cb.dataset.ent = e.id;
          cb.checked = (data.routes[c] || []).includes(e.id);
          cb.setAttribute('aria-label', t('ui.ntf.cat.' + c) + ' - ' + e.name);
          row.append(el('td', null, cb));
        });
        body.append(row);
      });
    }
    tbl.append(body);
    $('ntf-quiet-on').checked = !!data.quiet.enabled;
    $('ntf-quiet-from').value = data.quiet.from;
    $('ntf-quiet-to').value = data.quiet.to;
    $('ntf-min-late').value = String(data.min_late_min);
    const he = $('notify-ha-error');
    he.hidden = !data.ha_error;
    he.textContent = data.ha_error || '';
    $('notify-reset').hidden = !data.custom;
  }

  async function saveNotify(ev) {
    ev.preventDefault();
    const routes = {};
    (S.notify ? S.notify.categories : []).forEach((c) => { routes[c] = []; });
    document.querySelectorAll('#notify-matrix input[type=checkbox]').forEach((cb) => {
      if (cb.checked) routes[cb.dataset.cat].push(cb.dataset.ent);
    });
    const quiet = { enabled: $('ntf-quiet-on').checked, from: $('ntf-quiet-from').value, to: $('ntf-quiet-to').value };
    const values = { routes, quiet, min_late_min: Number($('ntf-min-late').value) };
    const err = $('notify-error');
    err.hidden = true;
    const r = await api('POST', '/api/notify', { values });
    if (!r.ok) { err.textContent = r.data.error || t('ui.err.generic'); err.hidden = false; return; }
    renderNotify(r.data);
    toast(t('ui.set.saved'));
  }

  async function resetNotify() {
    const r = await api('POST', '/api/notify', { reset: true });
    if (!r.ok) return toast(r.data.error || t('ui.err.generic'), true);
    renderNotify(r.data);
    toast(t('ui.set.reset_done'));
  }

  async function testNotify(id) {
    const r = await api('POST', '/api/notify/test', { entity: id });
    if (!r.ok) return toast(r.data.error || t('ui.err.generic'), true);
    toast(t('ui.ntf.test_sent'));
  }

  // ------------------------------------------------------------ Header buttons
  $('auth-form').addEventListener('submit', submitAuth);
  $('tabs').addEventListener('click', (e) => { const b = e.target.closest('button[data-tab]'); if (b) showTab(b.dataset.tab); });
  $('settings-form').addEventListener('submit', saveSettings);
  $('settings-reset').addEventListener('click', resetSettings);
  $('runs-more').addEventListener('click', () => loadHistory(true));
  $('notify-form').addEventListener('submit', saveNotify);
  $('notify-reset').addEventListener('click', resetNotify);
  $('rule-add').addEventListener('click', () => addRuleRow('', 'auto').focus());
  try { S.showAll = localStorage.getItem('showAll') === '1'; } catch (e) { /* storage not available */ }
  $('btn-filter').addEventListener('click', () => {
    S.showAll = !S.showAll;
    try { localStorage.setItem('showAll', S.showAll ? '1' : '0'); } catch (e) { /* storage not available */ }
    if (S.status) renderItems(S.status);
  });
  $('btn-logout').addEventListener('click', async () => { await api('POST', '/api/logout', {}); S.cards.clear(); S.sig = ''; $('days').replaceChildren(); boot(); });
  $('btn-run').addEventListener('click', async () => {
    $('btn-run').disabled = true;
    $('progress').hidden = false;
    const r = await api('POST', '/api/run', {});
    if (!r.ok) toast(r.data.error || t('ui.err.run_start'), true);
    refresh();
  });
  document.addEventListener('visibilitychange', () => { if (!document.hidden && !$('view-main').hidden) { refresh(); pollLive(); } });

  boot();
})();
