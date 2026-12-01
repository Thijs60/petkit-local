/*
 * petkit-card — a PetKit-app-style device page for Home Assistant.
 *
 * Shows, for one petkit-local device:
 *   - the live camera (HA's own picture-entity card, embedded),
 *   - status banners (offline, error, cat inside),
 *   - today's numbers (visits, average duration),
 *   - the Timeline (sensor.<prefix>_timeline, see ha/timeline.py) with filter
 *     chips, photos and playable clips inline,
 *   - a bottom bar with the main actions that hides while scrolling down,
 *     and a "More" sheet with every other action.
 *
 * Photos and clips live in HA's media folder, which HA only serves on a signed
 * URL. The card asks HA for one (`media_source/resolve_media`) as the viewer,
 * so any signed-in HA user sees them and nobody else does.
 *
 * Install: copy to /config/www/petkit-card.js and add `/local/petkit-card.js`
 * as a dashboard resource (JavaScript module). Bump `?v=` when updating.
 *
 *   type: custom:petkit-card
 *   prefix: petkit_t6_20241114tb0758          # entity id prefix (required)
 *   camera: camera.my_litterbox_camera        # live view; default: last snapshot
 *   media_root: media-source://media_source/local/Petkit
 *   settings_path: /dashboard-petkit/litter-box-settings
 *   bar: [scoop, pack_waste, light]           # button keys or {entity, name, icon, confirm}
 *   more: [deodorize, level_litter, reset, pause, resume]
 */

const VERSION = '1.0.1';

// Defaults for the litter-box buttons petkit-local publishes. `confirm` asks
// for a second tap, like the app's "double click to pack".
const BUTTONS = {
  scoop: { name: 'Scoop', icon: 'mdi:broom', confirm: true },
  pack_waste: { name: 'Pack', icon: 'mdi:package-variant-closed', confirm: true },
  light: { name: 'Light', icon: 'mdi:lightbulb-on-outline' },
  deodorize: { name: 'Deodorize', icon: 'mdi:spray', confirm: true },
  level_litter: { name: 'Level litter', icon: 'mdi:waves', confirm: true },
  reset: { name: 'Reset drum', icon: 'mdi:restore', confirm: true },
  pause: { name: 'Pause', icon: 'mdi:pause' },
  resume: { name: 'Resume', icon: 'mdi:play' },
  open_sealed_door: { name: 'Open door', icon: 'mdi:door-open', confirm: true },
  power_on: { name: 'Power on', icon: 'mdi:power' },
  power_off: { name: 'Power off', icon: 'mdi:power-off', confirm: true },
};

const CHIPS = [
  ['all', 'All'],
  ['pet', 'Pet'],
  ['toileting', 'Toileting'],
  ['cleaning', 'Cleaning'],
  ['feeding', 'Feeding'],
  ['drinking', 'Drinking'],
  ['health_alert', 'Health'],
  ['fault', 'Alert'],
];

// The data-* attributes a click acts on; anything else (an <img>'s data-path)
// is passed over so the tap reaches the button around it.
const CLICK_KEYS = ['filter', 'press', 'more', 'nav', 'snapshot', 'clip', 'close'];

const BAD = ['', 'unknown', 'unavailable', 'none', 'None', 'normal', 'Normal', 'OK', 'ok'];

const esc = s =>
  String(s ?? '').replace(
    /[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c],
  );

const CARD_CSS = `
  :host { display: block; }
  ha-card { overflow: hidden; padding-bottom: 8px; }
  .cam { position: relative; }
  .cam > * { display: block; }
  .chips-top { position: absolute; top: 8px; left: 8px; display: flex; gap: 6px; z-index: 1; }
  .pill { font-size: 12px; padding: 2px 10px; border-radius: 999px; background: rgba(0,0,0,.55); color: #fff; }
  .pill.warn { background: var(--warning-color, #ff9800); }
  .banner { display: flex; align-items: center; gap: 12px; margin: 12px 16px 0; padding: 12px 14px;
    border-radius: 12px; background: var(--secondary-background-color); color: var(--primary-text-color); }
  .banner ha-icon { color: var(--warning-color, #ff9800); flex: none; }
  .banner.err ha-icon { color: var(--error-color, #db4437); }
  .stats { display: flex; gap: 12px; padding: 16px 16px 4px; }
  .stat { flex: 1; }
  .stat b { font-size: 28px; font-weight: 600; }
  .stat small { font-size: 13px; margin-left: 2px; color: var(--secondary-text-color); }
  .stat div { color: var(--secondary-text-color); font-size: 14px; }
  h3 { margin: 16px 16px 8px; font-size: 18px; }
  .chips { display: flex; gap: 8px; overflow-x: auto; padding: 0 16px 8px; scrollbar-width: none; }
  .chip { flex: none; border: 0; border-radius: 999px; padding: 6px 14px; font: inherit; font-size: 14px;
    background: var(--secondary-background-color); color: var(--secondary-text-color); cursor: pointer; }
  .chip.on { background: rgba(var(--rgb-primary-color, 3,169,244), .15); color: var(--primary-color); font-weight: 600; }
  .chip span { margin-left: 4px; font-size: 12px; }
  .day { margin: 12px 16px 4px; font-size: 13px; font-weight: 600; color: var(--secondary-text-color); }
  .row { display: grid; grid-template-columns: 46px 1fr auto; gap: 10px; align-items: center;
    padding: 8px 16px; border-top: 1px solid var(--divider-color); }
  .day + .row { border-top: 0; }
  .time { font-size: 13px; font-weight: 600; color: var(--secondary-text-color); }
  .what { min-width: 0; }
  .head { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; font-size: 14px; }
  .head ha-icon { --mdc-icon-size: 18px; color: var(--primary-color); }
  .head .kind-error ha-icon, .kind-error { color: var(--error-color, #db4437); }
  .tag { font-size: 11px; padding: 1px 6px; border-radius: 6px; background: var(--secondary-background-color);
    color: var(--secondary-text-color); }
  .sub { font-size: 13px; color: var(--secondary-text-color); margin-top: 2px; }
  .thumb { position: relative; width: 84px; height: 56px; border-radius: 8px; overflow: hidden; cursor: pointer;
    background: var(--secondary-background-color); border: 0; padding: 0; }
  .thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .thumb ha-icon { position: absolute; inset: 0; margin: auto; width: 24px; height: 24px; color: #fff;
    filter: drop-shadow(0 0 3px rgba(0,0,0,.7)); }
  .empty { padding: 16px; color: var(--secondary-text-color); text-align: center; }
  .spacer { height: 72px; }
`;

// The bar, the sheet and the media viewer live in a node on <body>, outside
// HA's layout, so `position: fixed` means the viewport and nothing clips it.
// HA puts its theme variables on <html>, so they still apply here.
const PORTAL_CSS = `
  .bar { position: fixed; bottom: 0; z-index: 5; display: flex; justify-content: space-around;
    padding: 6px 8px calc(6px + env(safe-area-inset-bottom)); box-sizing: border-box;
    background: var(--card-background-color, #fff); border-radius: 16px 16px 0 0;
    box-shadow: 0 -2px 12px rgba(0,0,0,.12); transition: transform .25s ease; }
  .bar.hidden { transform: translateY(110%); }
  .act { flex: 1; display: flex; flex-direction: column; align-items: center; gap: 2px; border: 0;
    background: none; font: inherit; font-size: 12px; color: var(--primary-text-color); cursor: pointer;
    padding: 6px 2px; border-radius: 12px; -webkit-tap-highlight-color: transparent; }
  .act ha-icon { --mdc-icon-size: 28px; color: var(--primary-color); }
  .act.armed { background: rgba(var(--rgb-primary-color, 3,169,244), .15); }
  .act[disabled] { opacity: .4; cursor: default; }
  .act.more ha-icon { color: #fff; background: var(--primary-color); border-radius: 50%; padding: 3px;
    --mdc-icon-size: 24px; }
  .scrim { position: fixed; inset: 0; z-index: 6; background: rgba(0,0,0,.45); display: none; }
  .scrim.open { display: block; }
  .sheet { position: fixed; bottom: 0; z-index: 7; box-sizing: border-box; padding: 8px 12px
    calc(16px + env(safe-area-inset-bottom)); background: var(--card-background-color, #fff);
    border-radius: 20px 20px 0 0; transform: translateY(105%); transition: transform .25s ease;
    color: var(--primary-text-color); }
  .sheet.open { transform: none; }
  .grab { width: 40px; height: 4px; border-radius: 2px; background: var(--divider-color); margin: 4px auto 12px; }
  .grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; }
  .viewer { position: fixed; inset: 0; z-index: 8; background: rgba(0,0,0,.92); display: flex;
    align-items: center; justify-content: center; }
  .viewer img, .viewer video { max-width: 100%; max-height: 100%; }
  .close { position: absolute; top: calc(8px + env(safe-area-inset-top)); right: 8px; border: 0; background: none;
    color: #fff; cursor: pointer; padding: 8px; }
  .close ha-icon { --mdc-icon-size: 28px; }
`;

class PetkitCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this._filter = 'all';
    this._media = new Map(); // media-source path -> {url, at}
    this._armed = null;
    this._lastY = 0;
    this._onScroll = this._onScroll.bind(this);
    this._place = this._place.bind(this);
  }

  static getStubConfig() {
    return { prefix: 'petkit_t6_xxxx' };
  }

  setConfig(config) {
    if (!config || !config.prefix) throw new Error('petkit-card: `prefix` is required');
    this._config = {
      media_root: 'media-source://media_source/local/Petkit',
      bar: ['scoop', 'pack_waste', 'light'],
      more: ['deodorize', 'level_litter', 'reset', 'pause', 'resume'],
      ...config,
    };
    this._sig = null;
    if (this._hass) this._render();
  }

  set hass(hass) {
    this._hass = hass;
    if (this._camCard) this._camCard.hass = hass;
    if (this._config) this._render();
  }

  getCardSize() {
    return 12;
  }

  getGridOptions() {
    return { columns: 'full', min_columns: 12 };
  }

  connectedCallback() {
    window.addEventListener('scroll', this._onScroll, { passive: true });
    document.addEventListener('scroll', this._onScroll, { passive: true, capture: true });
    window.addEventListener('resize', this._place);
    if (this._portal) document.body.appendChild(this._portal);
    this._ro = new ResizeObserver(this._place);
    this._ro.observe(this);
  }

  disconnectedCallback() {
    window.removeEventListener('scroll', this._onScroll);
    document.removeEventListener('scroll', this._onScroll, { capture: true });
    window.removeEventListener('resize', this._place);
    if (this._ro) this._ro.disconnect();
    if (this._portal) this._portal.remove();
  }

  // --- entities ------------------------------------------------------------

  _id(domain, key) {
    return `${domain}.${this._config.prefix}_${key}`;
  }

  _st(id) {
    return this._hass && this._hass.states[id];
  }

  _offline() {
    const t = this._st(this._id('sensor', 'timeline'));
    return !t || t.state === 'unavailable';
  }

  _action(item) {
    const spec = typeof item === 'string' ? { key: item } : { ...item };
    const key = spec.key || (spec.entity ? spec.entity.split('.').pop() : '');
    const base = BUTTONS[key] || {};
    const entity = spec.entity || this._id('button', key);
    const st = this._st(entity);
    return {
      entity,
      exists: !!st,
      name: spec.name || base.name || (st && st.attributes.friendly_name) || key,
      icon: spec.icon || base.icon || (st && st.attributes.icon) || 'mdi:gesture-tap-button',
      confirm: spec.confirm ?? base.confirm ?? false,
    };
  }

  // --- rendering -----------------------------------------------------------

  _render() {
    const ids = [
      this._id('sensor', 'timeline'),
      this._id('sensor', 'error'),
      this._id('binary_sensor', 'toilet_occupied'),
      ...[...this._config.bar, ...this._config.more].map(a => this._action(a).entity),
    ];
    const sig = ids.map(id => this._st(id)).concat([this._filter, this._hass.locale]);
    if (this._sig && sig.length === this._sig.length && sig.every((v, i) => v === this._sig[i]))
      return;
    this._sig = sig;

    if (!this._root) this._build();
    this._renderBody();
    this._renderPortal();
  }

  _build() {
    this.shadowRoot.innerHTML = `<style>${CARD_CSS}</style>
      <ha-card><div class="cam"></div><div class="body"></div><div class="spacer"></div></ha-card>`;
    this._root = this.shadowRoot.querySelector('.body');
    this._cam = this.shadowRoot.querySelector('.cam');
    this.shadowRoot.addEventListener('click', e => this._click(e));
    this._mountCamera();

    this._portal = document.createElement('div');
    this._portal.attachShadow({ mode: 'open' });
    this._portal.shadowRoot.innerHTML = `<style>${PORTAL_CSS}</style>
      <div class="bar"></div><div class="scrim"></div><div class="sheet"></div><div class="viewer-slot"></div>`;
    this._portal.shadowRoot.addEventListener('click', e => this._click(e));
    if (this.isConnected) document.body.appendChild(this._portal);
  }

  async _mountCamera() {
    const cfg = this._config.camera
      ? { type: 'picture-entity', entity: this._config.camera, camera_view: 'live' }
      : { type: 'picture-entity', entity: this._id('image', 'last_snapshot') };
    try {
      const helpers = await window.loadCardHelpers();
      const card = await helpers.createCardElement({
        ...cfg,
        show_name: false,
        show_state: false,
        tap_action: { action: 'more-info' },
      });
      card.hass = this._hass;
      this._camCard = card;
      this._cam.prepend(card);
    } catch (err) {
      console.warn('petkit-card: camera card failed', err);
    }
  }

  _renderBody() {
    const timeline = this._st(this._id('sensor', 'timeline'));
    const attrs = (timeline && timeline.attributes) || {};
    const sessions = attrs.sessions || [];
    const today = attrs.today || {};
    const err = this._st(this._id('sensor', 'error'));
    const occupied = this._st(this._id('binary_sensor', 'toilet_occupied'));

    let html = '';
    // Pills on the camera, like the app's status under the title.
    let pills = '';
    if (this._offline()) pills += '<span class="pill">Offline</span>';
    if (occupied && occupied.state === 'on') pills += '<span class="pill warn">Cat inside</span>';
    this._setPills(pills);

    if (this._offline()) {
      html += this._banner('mdi:alert', 'Device is offline. Check its Wi-Fi and petkit-local.');
    }
    if (err && !BAD.includes(err.state)) html += this._banner('mdi:alert-circle', err.state, 'err');

    const avg = today.avg_duration;
    html += `<div class="stats">
      <div class="stat"><b>${today.visits ?? 0}</b><small>${today.visits === 1 ? 'time' : 'times'}</small><div>Toileting today</div></div>
      <div class="stat"><b>${avg == null ? '–' : avg}</b><small>s</small><div>Avg duration</div></div>
    </div>`;

    // Chip counts come from the list itself, so a chip's number is what it shows.
    const counts = { all: sessions.length };
    for (const s of sessions) for (const f of s.filters || []) counts[f] = (counts[f] || 0) + 1;
    const chips = CHIPS.filter(([k]) => k === 'all' || counts[k] || k === this._filter);
    html += `<h3>Activity</h3><div class="chips">${chips
      .map(
        ([k, label]) =>
          `<button class="chip${k === this._filter ? ' on' : ''}" data-filter="${k}">${label}<span>${counts[k] || 0}</span></button>`,
      )
      .join('')}</div>`;

    const shown = sessions.filter(
      s => this._filter === 'all' || (s.filters || []).includes(this._filter),
    );
    if (!shown.length) html += '<div class="empty">No activity yet.</div>';
    let day = '';
    for (const s of shown) {
      const d = this._dayLabel(s.ts);
      if (d !== day) {
        day = d;
        html += `<div class="day">${esc(d)}</div>`;
      }
      html += this._row(s);
    }
    this._root.innerHTML = html;
    this._loadThumbs();
  }

  _setPills(html) {
    let el = this._cam.querySelector('.chips-top');
    if (!el) {
      el = document.createElement('div');
      el.className = 'chips-top';
      this._cam.appendChild(el);
    }
    if (el.innerHTML !== html) el.innerHTML = html;
  }

  _banner(icon, text, cls = '') {
    return `<div class="banner ${cls}"><ha-icon icon="${icon}"></ha-icon><span>${esc(text)}</span></div>`;
  }

  _row(s) {
    const by = s.by === 'weight' ? 'by weight' : s.by === 'manual' ? 'corrected' : '';
    const pet = s.pet ? `<b>${esc(s.pet)}</b>${by ? `<span class="tag">${by}</span>` : ''}` : '';
    const media = s.snapshot || s.clip;
    const thumb = media
      ? `<button class="thumb" data-snapshot="${esc(s.snapshot || '')}" data-clip="${esc(s.clip || '')}" aria-label="Open media">
          ${s.snapshot ? `<img data-path="${esc(s.snapshot)}" alt="">` : ''}
          ${s.clip ? '<ha-icon icon="mdi:play-circle"></ha-icon>' : ''}</button>`
      : '<span></span>';
    return `<div class="row">
      <div class="time">${esc(this._time(s.ts))}</div>
      <div class="what">
        <div class="head ${s.kind === 'error' ? 'kind-error' : ''}"><ha-icon icon="${esc(s.icon)}"></ha-icon>${esc(s.tag)}${pet}</div>
        <div class="sub">${esc(s.title)}</div>
      </div>
      ${thumb}
    </div>`;
  }

  _renderPortal() {
    const root = this._portal.shadowRoot;
    const off = this._offline();
    const bar = this._config.bar
      .map(a => this._action(a))
      .filter(a => a.exists)
      .map(a => this._actButton(a, off))
      .join('');
    root.querySelector('.bar').innerHTML =
      bar +
      `<button class="act more" data-more="1"><ha-icon icon="mdi:chevron-up"></ha-icon>More</button>`;
    const more = this._config.more
      .map(a => this._action(a))
      .filter(a => a.exists)
      .map(a => this._actButton(a, off))
      .join('');
    const settings = this._config.settings_path
      ? `<button class="act" data-nav="${esc(this._config.settings_path)}"><ha-icon icon="mdi:cog"></ha-icon>Settings</button>`
      : '';
    root.querySelector('.sheet').innerHTML =
      `<div class="grab"></div><div class="grid">${more}${settings}</div>`;
    this._place();
  }

  _actButton(a, off) {
    const armed = this._armed === a.entity;
    return `<button class="act${armed ? ' armed' : ''}" data-press="${esc(a.entity)}" data-confirm="${a.confirm ? 1 : ''}"${off ? ' disabled' : ''}>
      <ha-icon icon="${esc(a.icon)}"></ha-icon>${armed ? 'Tap again' : esc(a.name)}</button>`;
  }

  // Line the bar and the sheet up with the card, so on a wide screen they sit
  // under it rather than across the sidebar.
  _place() {
    if (!this._portal) return;
    const r = this.getBoundingClientRect();
    const wide = r.width > 0 && window.innerWidth > 700;
    for (const sel of ['.bar', '.sheet']) {
      const el = this._portal.shadowRoot.querySelector(sel);
      if (!el) continue;
      el.style.left = wide ? `${r.left}px` : '0';
      el.style.width = wide ? `${r.width}px` : '100%';
    }
  }

  _onScroll(e) {
    const t = e && e.target;
    const y = t && t !== document && typeof t.scrollTop === 'number' ? t.scrollTop : window.scrollY;
    const dy = y - this._lastY;
    this._lastY = y;
    if (Math.abs(dy) < 6 || !this._portal) return;
    const bar = this._portal.shadowRoot.querySelector('.bar');
    if (bar) bar.classList.toggle('hidden', dy > 0 && y > 60);
  }

  // --- interaction ---------------------------------------------------------

  _click(e) {
    const el = e.composedPath().find(n => n.dataset && CLICK_KEYS.some(k => k in n.dataset));
    if (!el) {
      if (e.composedPath().some(n => n.classList && n.classList.contains('scrim')))
        this._sheet(false);
      return;
    }
    const d = el.dataset;
    if (d.filter) {
      this._filter = d.filter;
      this._render();
    } else if (d.press) {
      if (el.disabled) return;
      this._press(d.press, !!d.confirm);
    } else if (d.more) {
      this._sheet(true);
    } else if (d.nav) {
      this._sheet(false);
      history.pushState(null, '', d.nav);
      window.dispatchEvent(new CustomEvent('location-changed', { detail: { replace: false } }));
    } else if (d.snapshot !== undefined || d.clip !== undefined) {
      this._view(d.snapshot, d.clip);
    } else if (d.close) {
      this._portal.shadowRoot.querySelector('.viewer-slot').innerHTML = '';
    }
  }

  _sheet(open) {
    const root = this._portal.shadowRoot;
    root.querySelector('.sheet').classList.toggle('open', open);
    root.querySelector('.scrim').classList.toggle('open', open);
  }

  _press(entity, confirm) {
    if (confirm && this._armed !== entity) {
      this._armed = entity;
      clearTimeout(this._armTimer);
      this._armTimer = setTimeout(() => {
        this._armed = null;
        this._renderPortal();
      }, 3000);
      this._renderPortal();
      return;
    }
    this._armed = null;
    clearTimeout(this._armTimer);
    this._renderPortal();
    this._sheet(false);
    const spec = [...this._config.bar, ...this._config.more]
      .map(a => this._action(a))
      .find(a => a.entity === entity);
    const name = spec ? spec.name : entity;
    this._hass
      .callService('button', 'press', { entity_id: entity })
      .then(() => this._toast(`${name} sent`))
      .catch(err => this._toast(`${name} failed: ${err.message || err}`));
  }

  _toast(message) {
    this.dispatchEvent(
      new CustomEvent('hass-notification', { detail: { message }, bubbles: true, composed: true }),
    );
  }

  async _view(snapshot, clip) {
    const slot = this._portal.shadowRoot.querySelector('.viewer-slot');
    const path = clip || snapshot;
    if (!path) return;
    const url = await this._resolve(path);
    if (!url) return this._toast('Could not open this media');
    const poster = clip && snapshot ? await this._resolve(snapshot) : '';
    slot.innerHTML = `<div class="viewer" data-close="1">
      ${
        clip
          ? `<video src="${esc(url)}" ${poster ? `poster="${esc(poster)}"` : ''} controls autoplay playsinline></video>`
          : `<img src="${esc(url)}" alt="">`
      }
      <button class="close" data-close="1" aria-label="Close"><ha-icon icon="mdi:close"></ha-icon></button></div>`;
    // A tap on the video itself must not close the viewer.
    const media = slot.querySelector('video, img');
    if (media) media.addEventListener('click', ev => ev.stopPropagation());
  }

  // --- media ---------------------------------------------------------------

  async _resolve(path) {
    const hit = this._media.get(path);
    if (hit && Date.now() - hit.at < 45 * 60 * 1000) return hit.url;
    const root = this._config.media_root.replace(/\/$/, '');
    try {
      const res = await this._hass.callWS({
        type: 'media_source/resolve_media',
        media_content_id: `${root}/${path}`,
      });
      const url = this._hass.hassUrl(res.url);
      this._media.set(path, { url, at: Date.now() });
      return url;
    } catch (err) {
      console.warn('petkit-card: cannot resolve', path, err);
      this._media.set(path, { url: '', at: Date.now() });
      return '';
    }
  }

  _loadThumbs() {
    for (const img of this._root.querySelectorAll('img[data-path]')) {
      // A signed URL is no proof the file is there: HA signs any path. A
      // missing file (or a media folder HA cannot see) hides the photo
      // rather than showing a broken-image icon.
      img.addEventListener('error', () => img.remove(), { once: true });
      this._resolve(img.dataset.path).then(url => {
        if (url) img.src = url;
        else img.remove();
      });
    }
  }

  // --- time ----------------------------------------------------------------

  _lang() {
    return (this._hass.locale && this._hass.locale.language) || this._hass.language || undefined;
  }

  _time(ts) {
    return new Date(ts * 1000).toLocaleTimeString(this._lang(), {
      hour: '2-digit',
      minute: '2-digit',
    });
  }

  _dayLabel(ts) {
    const d = new Date(ts * 1000);
    const start = x => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
    const days = Math.round((start(new Date()) - start(d)) / 86400000);
    if (days === 0) return 'Today';
    if (days === 1) return 'Yesterday';
    return d.toLocaleDateString(this._lang(), { weekday: 'long', day: 'numeric', month: 'long' });
  }
}

if (!customElements.get('petkit-card')) {
  customElements.define('petkit-card', PetkitCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: 'petkit-card',
    name: 'PetKit device',
    description: 'A petkit-local device page in the style of the PetKit app.',
  });
  console.info(`%c petkit-card ${VERSION} `, 'background:#03a9f4;color:#fff;border-radius:4px');
}
