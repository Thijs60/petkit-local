/*
 * petkit-card — a PetKit-app-style device page for Home Assistant.
 *
 * Shows, for one petkit-local device:
 *   - the live camera (HA's own picture-entity card, embedded),
 *   - status banners (offline, error, cat inside),
 *   - today's numbers (visits, average duration),
 *   - the Timeline (sensor.<prefix>_timeline, see ha/timeline.py) with filter
 *     chips, each card's Highlight playing inline once scrolling stops, its
 *     cleaning steps, a "who was this?" picker on the cat's name (one cat,
 *     both, or nobody), and a viewer with the Timelapse and Playback recordings
 *     and the waste-photo gallery,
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
 *   media_root: media-source://media_source/petkit   # HA media dir holding petkit-local's
 *                                                    # media root (see `media_dirs`)
 *   settings_path: /dashboard-petkit/litter-box-settings
 *   bar: [scoop, pack_waste, light]           # button keys or {entity, name, icon, confirm}
 *   more: [deodorize, level_litter, reset, pause, resume]
 *   kind: feeder                              # litter (default) or feeder; a `petkit_d4…`
 *                                             # prefix is a feeder without saying so
 *   language: tr                              # en or tr; default: each user's own
 *                                             # Home Assistant profile language
 *
 * English and Turkish. Each person sees the card in the language set in their
 * own Home Assistant profile, so a Turkish and an English speaker can share one
 * dashboard; petkit-local's event labels are translated in the card (`tl()`).
 *
 * While the live view connects -- the device only streams while someone
 * watches, and the first frame takes a few seconds -- the newest snapshot is
 * shown in its place, marked "Connecting…". To have the stream already running
 * by then, put an invisible `custom:petkit-warm` card (below) on the page you
 * open first: it asks petkit-local to start every camera, and the device page
 * that is then opened keeps its own and lets the others go.
 *
 * A feeder gets its own numbers (meals dispensed, eating and pet visits, not
 * toileting), an "Eating" pill instead of "Cat inside", and feeder buttons by
 * default.
 *
 * The Timeline shows one day at a time, today by default, with arrows and a
 * date picker for the others. Its cards start closed (time, kind and one line)
 * and open on a tap to show their media and steps. The sensor only holds the
 * newest cards, so the rest of a day is asked for page by page as the list is
 * scrolled: the card writes its request to `text.<prefix>_timeline_page_request`
 * (any HA user may; `mqtt.publish` is admin-only) and reads the answer off
 * `sensor.<prefix>_timeline_page`
 * (`ha/timeline.py::build_page`).
 */

const VERSION = '1.7.0';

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
  // Feeder (YumShare). A feed is confirmed so a stray tap while scrolling
  // does not drop food.
  feed: { name: 'Feed', icon: 'mdi:food', confirm: true },
  feed_hopper_1: { name: 'Hopper 1', icon: 'mdi:numeric-1-circle-outline', confirm: true },
  feed_hopper_2: { name: 'Hopper 2', icon: 'mdi:numeric-2-circle-outline', confirm: true },
  cancel_manual_feed: { name: 'Cancel feed', icon: 'mdi:cancel' },
  food_replenished: { name: 'Food refilled', icon: 'mdi:basket-fill' },
  reset_desiccant: { name: 'Reset desiccant', icon: 'mdi:water-off-outline', confirm: true },
  play_sound: { name: 'Play sound', icon: 'mdi:volume-high' },
};

// --- language ----------------------------------------------------------------
//
// English, or Turkish. The card follows the language each Home Assistant user
// picked in their own profile, so two people on one dashboard each read their
// own; `language: tr` (or `en`) in the card's config overrides that.
//
// UI strings are looked up whole. What petkit-local writes into the Timeline
// (kinds, event labels, facts) is English and built from a small vocabulary --
// "Auto cleaning completed", "spent 52s · weighed 4.60 kg" -- so `tl()`
// translates it phrase by phrase, which works because Turkish keeps the same
// word order for these. Anything it does not know is left in English.
const LANGS = ['en', 'tr'];
let LANG = 'en';

const TR = {
  // controls
  Scoop: 'Temizle',
  Pack: 'Paketle',
  Light: 'Işık',
  Deodorize: 'Koku gider',
  'Level litter': 'Kumu düzle',
  'Reset drum': 'Tamburu sıfırla',
  Pause: 'Duraklat',
  Resume: 'Devam et',
  'Open door': 'Kapıyı aç',
  'Power on': 'Aç',
  'Power off': 'Kapat',
  Feed: 'Mama ver',
  'Hopper 1': 'Hazne 1',
  'Hopper 2': 'Hazne 2',
  'Cancel feed': 'Beslemeyi iptal et',
  'Food refilled': 'Mama dolduruldu',
  'Reset desiccant': 'Nem alıcıyı sıfırla',
  'Play sound': 'Ses çal',
  More: 'Daha fazla',
  Settings: 'Ayarlar',
  'Tap again': 'Tekrar dokunun',
  // status and numbers
  'Cat inside': 'Kedi içeride',
  'pill:Eating': 'Yemek yiyor',
  Offline: 'Çevrimdışı',
  'Connecting…': 'Bağlanıyor…',
  'Device is offline. Check its Wi-Fi and petkit-local.':
    "Cihaz çevrimdışı. Wi-Fi bağlantısını ve petkit-local'i kontrol edin.",
  time: 'kez',
  times: 'kez',
  s: 'sn',
  Toileting: 'Tuvalet',
  'Toileting today': 'Bugün tuvalet',
  'Avg duration': 'Ort. süre',
  Meals: 'Öğün',
  'Meals today': 'Bugünkü öğün',
  Eating: 'Yemek',
  'Pet seen': 'Kedi görüldü',
  // the list
  Activity: 'Etkinlik',
  All: 'Tümü',
  Pet: 'Hayvan',
  Cleaning: 'Temizlik',
  Feeding: 'Besleme',
  Drinking: 'Su içme',
  Health: 'Sağlık',
  Alert: 'Uyarı',
  Today: 'Bugün',
  Yesterday: 'Dün',
  'Previous day': 'Önceki gün',
  'Next day': 'Sonraki gün',
  'Pick a day': 'Gün seç',
  'Loading…': 'Yükleniyor…',
  'Could not load. Tap to try again.': 'Yüklenemedi. Tekrar denemek için dokunun.',
  'Show more': 'Daha fazla göster',
  'No activity yet.': 'Henüz etkinlik yok.',
  'No activity this day.': 'Bu gün etkinlik yok.',
  'Older activity of today needs a newer petkit-local (the Timeline Page sensor is missing).':
    'Bugünün eski etkinlikleri için daha yeni bir petkit-local gerekiyor (Timeline Page sensörü yok).',
  'Other days need a newer petkit-local (the Timeline Page sensor is missing).':
    'Diğer günler için daha yeni bir petkit-local gerekiyor (Timeline Page sensörü yok).',
  'by weight': 'ağırlığa göre',
  corrected: 'düzeltildi',
  'Who was this?': 'Bu kimdi?',
  Nobody: 'Hiç kimse',
  'Saved: {x}': 'Kaydedildi: {x}',
  'Could not save: {x}': 'Kaydedilemedi: {x}',
  // media
  'Check waste': 'Dışkıyı kontrol et',
  'Open media': 'Medyayı aç',
  'Open recording': 'Kaydı aç',
  Timelapse: 'Hızlandırılmış',
  Playback: 'Kayıt',
  Close: 'Kapat',
  Previous: 'Önceki',
  Next: 'Sonraki',
  'This media is not available (yet).': 'Bu medya (henüz) mevcut değil.',
  processing: 'işleniyor',
};

/** A UI string in the card's language. `ctx` picks a variant where one
 * English word needs two translations ("Eating" the pill, "Eating" the count),
 * `{x}` in the string is replaced by `x`. */
function t(str, ctx = '', x = '') {
  let out = str;
  if (LANG === 'tr') out = TR[`${ctx}:${str}`] ?? TR[str] ?? str;
  return out.replace('{x}', x);
}

// petkit-local's Timeline vocabulary, longest first when matched. Keys are
// matched case-insensitively and as whole words.
const TL_TR = {
  'toilet visit': 'tuvalet ziyareti',
  toilet: 'tuvalet',
  appeared: 'göründü',
  motion: 'hareket',
  system: 'sistem',
  'pet detected': 'hayvan algılandı',
  'pet entered': 'hayvan girdi',
  'pet left the area': 'hayvan alandan ayrıldı',
  'pet left': 'hayvan çıktı',
  'pet nearby': 'hayvan yakında',
  'motion detected': 'hareket algılandı',
  'detection result': 'algılama sonucu',
  'weight check': 'ağırlık kontrolü',
  'recording event': 'kayıt olayı',
  'state update': 'durum güncellemesi',
  'config requested': 'ayar istendi',
  'upload requested': 'yükleme istendi',
  'error cleared': 'hata giderildi',
  error: 'hata',
  'bin full': 'atık kutusu dolu',
  'hall sensor': 'hall sensörü',
  'work started': 'çalışma başladı',
  'work paused': 'çalışma duraklatıldı',
  'work resumed': 'çalışma devam etti',
  'mechanism started': 'mekanizma başladı',
  'mechanism step': 'mekanizma adımı',
  'motor stop requested': 'motor durdurma istendi',
  'motor stop paused': 'motor durdurma duraklatıldı',
  'motor stop resumed': 'motor durdurma devam etti',
  'feeding cancelled': 'besleme iptal edildi',
  'feeding started': 'besleme başladı',
  'eating started': 'yemek başladı',
  'drinking started': 'su içme başladı',
  'light on': 'ışık açıldı',
  'light off': 'ışık kapandı',
  'reset max deodorant': 'koku giderici tam sıfırlama',
  'reset deodorant': 'koku giderici sıfırlama',
  'deodorant reset': 'koku giderici sıfırlama',
  'odor removal': 'koku giderme',
  deodorizing: 'koku giderme',
  'light cycle': 'ışık döngüsü',
  'litter correction': 'kum düzeltme',
  'litter level corrected': 'kum seviyesi düzeltildi',
  'litter emptied': 'kum boşaltıldı',
  'litter empty': 'kum boşaltma',
  'melt cycle': 'eritme döngüsü',
  'changing the water': 'su değişimi',
  'water change': 'su değişimi',
  cleaning: 'temizlik',
  dumping: 'boşaltma',
  resetting: 'sıfırlama',
  reset: 'sıfırlama',
  leveling: 'düzleme',
  calibrating: 'kalibrasyon',
  maintenance: 'bakım',
  bagging: 'torbalama',
  flushing: 'yıkama',
  flush: 'yıkama',
  refilling: 'doldurma',
  refill: 'doldurma',
  drinking: 'su içme',
  eating: 'yemek',
  feeding: 'besleme',
  alert: 'uyarı',
  'manual (app)': 'manuel (uygulama)',
  'manual (button)': 'manuel (düğme)',
  manual: 'manuel',
  auto: 'otomatik',
  periodic: 'periyodik',
  scheduled: 'planlı',
  'stopped (bin full)': 'durduruldu (atık kutusu dolu)',
  'canceled (kitten mode)': 'iptal edildi (yavru modu)',
  'blocked (outlet obstructed)': 'tıkandı (çıkış engellendi)',
  'failed (nothing dispensed)': 'başarısız (mama çıkmadı)',
  'failed (empty run)': 'başarısız (boş çalışma)',
  'skipped (hoppers empty)': 'atlandı (hazneler boş)',
  'skipped (bowl not empty)': 'atlandı (kase boş değil)',
  completed: 'tamamlandı',
  terminated: 'sonlandırıldı',
  failed: 'başarısız',
  canceled: 'iptal edildi',
  cancelled: 'iptal edildi',
  done: 'bitti',
  started: 'başladı',
  paused: 'duraklatıldı',
  resumed: 'devam etti',
  waste: 'dışkı',
  yowled: 'miyavladı',
  event: 'olay',
  mode: 'mod',
  result: 'sonuç',
};
const TL_RE = new RegExp(
  `(?<![A-Za-z])(${Object.keys(TL_TR)
    .sort((a, b) => b.length - a.length)
    .map(k => k.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'))
    .join('|')})(?![A-Za-z])`,
  'gi',
);
const TL_FACTS = [
  [/^spent (\d+)s$/i, '$1 sn kaldı'],
  [/^weighed ([\d.]+) kg$/i, '$1 kg'],
  [/^yowled (\d+)s$/i, '$1 sn miyavladı'],
  [/^litter ([\d.]+)%$/i, 'kum %$1'],
];

/** Text petkit-local wrote (a kind, an event label, a card's facts) in the
 * card's language. Facts are " · "-separated; each keeps its capitalisation. */
function tl(text) {
  if (LANG !== 'tr' || !text) return text || '';
  return String(text)
    .split(' · ')
    .map(part => {
      let out = null;
      for (const [re, to] of TL_FACTS) if (re.test(part)) out = part.replace(re, to);
      if (out === null) out = part.replace(TL_RE, m => TL_TR[m.toLowerCase()]);
      const up = part[0] && part[0] !== part[0].toLowerCase();
      return up ? out[0].toLocaleUpperCase('tr') + out.slice(1) : out;
    })
    .join(' · ');
}

// Per device kind: default buttons, the "someone is here" sensor and its pill,
// and the two numbers under the camera (read from the timeline's `today`).
const KINDS = {
  litter: {
    bar: ['scoop', 'pack_waste', 'light'],
    more: ['deodorize', 'level_litter', 'reset', 'pause', 'resume'],
    presence: ['toilet_occupied', 'Cat inside'],
    // `when` is " today" or "" (another day is named by the picker above).
    stats: (day, when) => [
      [day.visits ?? 0, day.visits === 1 ? 'time' : 'times', `Toileting${when}`],
      [day.avg_duration ?? '–', 's', 'Avg duration'],
    ],
  },
  feeder: {
    bar: ['feed', 'feed_hopper_1', 'feed_hopper_2'],
    more: ['cancel_manual_feed', 'food_replenished', 'reset_desiccant', 'play_sound'],
    presence: ['eating', 'Eating'],
    // Meals dispensed and a cat eating are separate counts: eating used to be
    // filed as a feed, so a cat finishing the bowl counted as a meal.
    stats: (day, when) => {
      const c = day.counts || {};
      const n = v => [v ?? 0, v === 1 ? 'time' : 'times'];
      return [
        [...n(c.feeding), `Meals${when}`],
        [...n(c.eating), 'Eating'],
        [...n(c.pet), 'Pet seen'],
      ];
    },
  },
};

const CHIPS = [
  ['all', 'All'],
  ['pet', 'Pet'],
  ['toileting', 'Toileting'],
  ['cleaning', 'Cleaning'],
  ['feeding', 'Feeding'],
  ['eating', 'Eating'],
  ['drinking', 'Drinking'],
  ['health_alert', 'Health'],
  ['fault', 'Alert'],
];

// --- stream warm-up ------------------------------------------------------------
//
// A device streams only while someone watches, so a live view waits seconds
// for its first frame. petkit-local can hold a camera's stream open ahead of
// time (`media/go2rtc.py::warm`) when asked through the device's Stream
// Request text entity. The overview page asks for every camera
// (`petkit-warm`); a device page asks for its own and lets the others go.
// Asked again every minute while on screen, each ask holding for 90 s.
const WARM_SECONDS = 90;
const WARM_EVERY_MS = 60 * 1000;

function warmStream(hass, prefix, exclusive) {
  const entity = `text.${prefix}_stream_request`;
  const st = hass && hass.states[entity];
  if (!st || st.state === 'unavailable') return;
  hass
    .callService('text', 'set_value', {
      entity_id: entity,
      value: JSON.stringify({ warm: WARM_SECONDS, exclusive }),
    })
    .catch(() => {});
}

/** The first <video> under `root`, through any shadow roots. */
function deepVideo(root) {
  const stack = [root];
  while (stack.length) {
    const n = stack.pop();
    if (!n) continue;
    if (n.tagName === 'VIDEO') return n;
    if (n.shadowRoot) stack.push(n.shadowRoot);
    for (const c of n.children || []) stack.push(c);
  }
  return null;
}

// The data-* attributes a click acts on; anything else (an <img>'s data-path)
// is passed over so the tap reaches the button around it.
const CLICK_KEYS = [
  'filter',
  'toggle',
  'shift',
  'loadmore',
  'press',
  'more',
  'nav',
  'media',
  'tab',
  'step',
  'close',
  'who',
  'pick',
];

// The recordings the viewer offers, first one opened by default. Keys are the
// sensor's (`ha/timeline.py::media_entry`). The ~4 s Highlight (`clip`) is not
// among them: it plays inline in the list, and the viewer shows it only for a
// card that has nothing longer.
const VIDEO_TABS = [
  ['lapse', 'Timelapse'],
  ['full', 'Playback'],
];

const hasVideo = m => !!(m.clip || m.lapse || m.full || m.wait);

// How long the list must sit still before a highlight starts playing.
const AUTOPLAY_DELAY_MS = 300;

// A page request that has not been answered by then is given up on, and the
// list offers to try again (another viewer's request can overwrite ours).
const PAGE_TIMEOUT_MS = 6000;

// Local `YYYY-MM-DD`, the format the add-on cuts its days by.
const ymd = d =>
  `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;

// Every media path of a card and its steps, prefixed with the folder they were
// sent without, so cards from the sensor and from pages resolve the same way.
const withDir = (s, dir) => {
  if (!dir) return s;
  const fix = m => {
    if (!m) return m;
    const out = {};
    for (const [k, v] of Object.entries(m))
      out[k] =
        typeof v === 'string' && k !== 'wait'
          ? `${dir}/${v}`
          : Array.isArray(v)
            ? v.map(p => `${dir}/${p}`)
            : v;
    return out;
  };
  return {
    ...s,
    m: fix(s.m),
    steps: (s.steps || []).map(st => ({ ...st, m: fix(st.m) })),
  };
};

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
  .poster { position: absolute; inset: 0; z-index: 1; transition: opacity .4s; pointer-events: none; }
  .poster img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .poster span { position: absolute; bottom: 8px; right: 8px; font-size: 12px; padding: 2px 10px;
    border-radius: 999px; background: rgba(0,0,0,.55); color: #fff; }
  .poster.gone { opacity: 0; }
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
  .row { display: grid; grid-template-columns: 46px 1fr; gap: 10px; align-items: start;
    padding: 8px 16px; border-top: 1px solid var(--divider-color); }
  .row .time { line-height: 20px; }
  .hero { position: relative; display: block; width: 100%; max-width: 520px; aspect-ratio: 16 / 9;
    margin: 6px 0 4px; border: 0; padding: 0; border-radius: 10px; overflow: hidden; cursor: pointer;
    background: var(--secondary-background-color); }
  .hero img, .hero video { width: 100%; height: 100%; object-fit: cover; display: block; pointer-events: none; }
  .hero ha-icon { position: absolute; inset: 0; margin: auto; width: 44px; height: 44px; --mdc-icon-size: 44px;
    color: #fff; filter: drop-shadow(0 0 4px rgba(0,0,0,.7)); transition: opacity .2s; }
  .hero.playing ha-icon { opacity: 0; }
  .day + .row { border-top: 0; }
  .time { font-size: 13px; font-weight: 600; color: var(--secondary-text-color); }
  .what { min-width: 0; }
  .head { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; font-size: 14px; }
  .head ha-icon { --mdc-icon-size: 18px; color: var(--primary-color); }
  .head .kind-error ha-icon, .kind-error { color: var(--error-color, #db4437); }
  .tag { font-size: 11px; padding: 1px 6px; border-radius: 6px; background: var(--secondary-background-color);
    color: var(--secondary-text-color); }
  .who { display: inline-flex; align-items: center; border: 0; background: none; padding: 0; font: inherit;
    color: inherit; cursor: pointer; border-bottom: 1px dashed var(--divider-color); }
  .who ha-icon { --mdc-icon-size: 16px; color: var(--secondary-text-color); }
  .who.none { color: var(--secondary-text-color); }
  .sub { font-size: 13px; color: var(--secondary-text-color); margin-top: 2px; }
  .thumb { position: relative; width: 84px; height: 56px; border-radius: 8px; overflow: hidden; cursor: pointer;
    background: var(--secondary-background-color); border: 0; padding: 0; flex: none; }
  .thumb img, .thumb video { width: 100%; height: 100%; object-fit: cover; display: block; pointer-events: none; }
  .thumb ha-icon { position: absolute; inset: 0; margin: auto; width: 24px; height: 24px; color: #fff;
    filter: drop-shadow(0 0 3px rgba(0,0,0,.7)); }
  .thumb .n { position: absolute; top: 3px; right: 3px; min-width: 16px; padding: 0 4px; border-radius: 9px;
    background: rgba(0,0,0,.65); color: #fff; font-size: 11px; line-height: 16px; }
  .thumb .cap { position: absolute; left: 0; right: 0; bottom: 0; padding: 1px 4px; font-size: 10px; color: #fff;
    background: linear-gradient(transparent, rgba(0,0,0,.7)); text-align: center; }
  .steps { padding: 0 16px 8px 72px; }
  .step { display: grid; grid-template-columns: 52px 1fr; gap: 6px; padding: 3px 0; font-size: 13px;
    color: var(--secondary-text-color); }
  .step .lbl { color: var(--primary-text-color); }
  .tiles { display: flex; gap: 6px; margin-top: 4px; }
  .empty { padding: 16px; color: var(--secondary-text-color); text-align: center; }
  .dayrow { display: flex; align-items: center; gap: 4px; margin: 4px 12px 8px; }
  .dayrow .nav { border: 0; background: none; color: var(--primary-text-color); cursor: pointer;
    width: 36px; height: 36px; border-radius: 50%; padding: 0; }
  .dayrow .nav ha-icon { --mdc-icon-size: 24px; }
  .dayrow .nav[disabled] { opacity: .3; cursor: default; }
  .dpick { position: relative; flex: 1; text-align: center; font-weight: 600; font-size: 15px;
    padding: 6px 0; border-radius: 10px; background: var(--secondary-background-color); cursor: pointer; }
  .dpick ha-icon { --mdc-icon-size: 18px; margin-right: 6px; color: var(--secondary-text-color); vertical-align: -3px; }
  .dpick input { position: absolute; inset: 0; width: 100%; height: 100%; opacity: 0; cursor: pointer;
    border: 0; padding: 0; }
  .row.fold { cursor: pointer; -webkit-tap-highlight-color: transparent; }
  .row .chev { margin-left: auto; --mdc-icon-size: 20px; color: var(--secondary-text-color); transition: transform .2s; }
  .row.open .chev { transform: rotate(180deg); }
  .row:not(.open) .sub { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .head .has { --mdc-icon-size: 15px; color: var(--secondary-text-color); }
  .loadmore { display: block; width: calc(100% - 32px); margin: 8px 16px; padding: 10px; border: 0;
    border-radius: 10px; background: var(--secondary-background-color); color: var(--secondary-text-color);
    font: inherit; font-size: 14px; cursor: pointer; }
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
  .ptitle { font-weight: 600; font-size: 16px; margin: 0 8px 8px; }
  .plist { display: flex; flex-direction: column; gap: 2px; }
  .pick { display: flex; justify-content: space-between; align-items: center; border: 0; background: none;
    font: inherit; font-size: 15px; color: var(--primary-text-color); padding: 12px; border-radius: 10px;
    text-align: left; cursor: pointer; }
  .pick.on { background: rgba(var(--rgb-primary-color, 3,169,244), .12); color: var(--primary-color); font-weight: 600; }
  .grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; }
  .viewer { position: fixed; inset: 0; z-index: 8; background: rgba(0,0,0,.92); display: flex;
    flex-direction: column; }
  .vhead { display: flex; align-items: center; gap: 8px; padding: calc(8px + env(safe-area-inset-top)) 8px 8px 12px; }
  .vtab { border: 1px solid rgba(255,255,255,.25); background: none; color: #fff; font: inherit; font-size: 14px;
    border-radius: 8px; padding: 6px 12px; cursor: pointer; }
  .vtab.on { background: rgba(255,255,255,.18); border-color: rgba(255,255,255,.5); }
  .vtab[disabled] { opacity: .45; cursor: default; }
  .vbody { flex: 1; min-height: 0; display: flex; align-items: center; justify-content: center; position: relative; }
  .vbody img, .vbody video { width: 100%; height: 100%; object-fit: contain; }
  .vmsg { color: #ccc; padding: 24px; text-align: center; }
  .vnav { position: absolute; top: 50%; transform: translateY(-50%); border: 0; background: rgba(0,0,0,.4);
    color: #fff; border-radius: 50%; width: 44px; height: 44px; cursor: pointer; }
  .vnav.prev { left: 8px; } .vnav.next { right: 8px; }
  .vcount { color: #ccc; font-size: 13px; text-align: center; padding: 8px 0 calc(12px + env(safe-area-inset-bottom)); }
  .close { margin-left: auto; border: 0; background: none; color: #fff; cursor: pointer; padding: 8px; }
  .close ha-icon { --mdc-icon-size: 28px; }
`;

class PetkitCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this._filter = 'all';
    this._day = null; // `YYYY-MM-DD`, or null for today
    this._expanded = new Set(); // ids of the cards shown open
    this._resetPages();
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
    const kind = config.kind || (/^petkit_d4/.test(config.prefix) ? 'feeder' : 'litter');
    if (!KINDS[kind]) throw new Error(`petkit-card: unknown kind "${kind}" (litter or feeder)`);
    this._kind = KINDS[kind];
    this._config = {
      media_root: 'media-source://media_source/local/Petkit',
      bar: this._kind.bar,
      more: this._kind.more,
      ...config,
    };
    this._sig = null;
    if (this._hass) this._render();
  }

  set hass(hass) {
    this._hass = hass;
    if (this._camCard) this._camCard.hass = hass;
    this._keepWarm();
    if (!this._config) return;
    if (this._takePage()) this._sig = null; // a page arrived: draw it
    const lang = LANG;
    this._useLang();
    if (lang !== LANG) {
      this._sig = null;
      if (this._portal) this._renderPortal();
    }
    this._render();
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

  /** While this page shows the live view, keep its stream held open and let
   * any other camera the overview warmed go. */
  _keepWarm() {
    if (this._warmTimer || !this._hass || !this._config || !this.isConnected) return;
    if (!this._config.camera || !this._st(this._config.camera)) return;
    const go = () => warmStream(this._hass, this._config.prefix, true);
    go();
    this._warmTimer = setInterval(go, WARM_EVERY_MS);
  }

  disconnectedCallback() {
    clearInterval(this._warmTimer);
    this._warmTimer = null;
    window.removeEventListener('scroll', this._onScroll);
    document.removeEventListener('scroll', this._onScroll, { capture: true });
    window.removeEventListener('resize', this._place);
    if (this._ro) this._ro.disconnect();
    if (this._io) this._io.disconnect();
    clearTimeout(this._playTimer);
    clearTimeout(this._pageTimer);
    if (this._moreIo) this._moreIo.disconnect();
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
      this._id('binary_sensor', this._kind.presence[0]),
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
    this.shadowRoot.addEventListener('change', e => {
      const t = e.composedPath()[0];
      if (t && t.classList && t.classList.contains('date') && t.value) this._setDay(t.value);
    });
    this._mountCamera();

    this._portal = document.createElement('div');
    this._portal.attachShadow({ mode: 'open' });
    this._portal.shadowRoot.innerHTML = `<style>${PORTAL_CSS}</style>
      <div class="bar"></div><div class="scrim"></div><div class="sheet more"></div><div class="sheet who"></div><div class="viewer-slot"></div>`;
    this._portal.shadowRoot.addEventListener('click', e => this._click(e));
    if (this.isConnected) document.body.appendChild(this._portal);
  }

  async _mountCamera() {
    // A camera that does not exist (yet) falls back to the last snapshot rather
    // than an "entity not available" box where the picture should be.
    const cfg =
      this._config.camera && this._st(this._config.camera)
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
      if (cfg.camera_view === 'live') this._posterUntilLive(card);
    } catch (err) {
      console.warn('petkit-card: camera card failed', err);
    }
  }

  /** The device only starts streaming when someone watches, and its first
   * frame takes seconds to reach the browser. Until then, show the newest
   * snapshot over the live view, marked as such, instead of a black box. */
  _posterUntilLive(card) {
    const snap = this._st(this._id('image', 'last_snapshot'));
    const src = snap && snap.attributes && snap.attributes.entity_picture;
    if (!src) return;
    const poster = document.createElement('div');
    poster.className = 'poster';
    poster.innerHTML = `<img alt="" src="${esc(src)}"><span>${esc(this._t('Connecting…'))}</span>`;
    this._cam.prepend(poster);
    const started = Date.now();
    const done = () => {
      clearInterval(timer);
      poster.classList.add('gone');
      setTimeout(() => poster.remove(), 500);
    };
    // Media events do not leave a shadow root, so look for the playing video.
    const timer = setInterval(() => {
      const v = deepVideo(card);
      if ((v && v.readyState >= 2 && v.currentTime > 0) || Date.now() - started > 20000) done();
    }, 250);
  }

  _renderBody() {
    const timeline = this._st(this._id('sensor', 'timeline'));
    const attrs = (timeline && timeline.attributes) || {};
    // Who a visit can be put on, and the device to send that for.
    this._pets = attrs.pets || [];
    this._device = attrs.device;
    this._refs = [];
    const isToday = this._isToday();
    // Today: the sensor's newest cards (live), then whatever pages were loaded
    // below them. Another day: pages only. The sensor's cards can reach into
    // yesterday; that day is one tap back, so they are left out here.
    const midnight = new Date().setHours(0, 0, 0, 0) / 1000;
    const live = isToday
      ? (attrs.sessions || [])
          .filter(s => s.ts >= midnight)
          .map(s => withDir(s, attrs.dir || ''))
          .filter(s => this._filter === 'all' || (s.filters || []).includes(this._filter))
      : [];
    const liveIds = new Set(live.map(s => s.id));
    const shown = live.concat(this._older.filter(s => !liveIds.has(s.id)));
    // The day's numbers and chip counts cover the whole day, not just what is
    // loaded: today's come with the sensor, another day's with its pages.
    const summary = isToday ? attrs.today || {} : this._summary || {};
    const counts = (isToday ? summary.counts : this._counts) || {};
    if (this._more === undefined && isToday) {
      const total = counts[this._filter] ?? counts.all ?? 0;
      this._more = total > shown.length;
    }
    const err = this._st(this._id('sensor', 'error'));
    const [presenceKey, presenceLabel] = this._kind.presence;
    const occupied = this._st(this._id('binary_sensor', presenceKey));

    let html = '';
    // Pills on the camera, like the app's status under the title.
    let pills = '';
    if (this._offline()) pills += `<span class="pill">${t('Offline')}</span>`;
    if (occupied && occupied.state === 'on')
      pills += `<span class="pill warn">${esc(t(presenceLabel, 'pill'))}</span>`;
    this._setPills(pills);

    if (this._offline()) {
      html += this._banner('mdi:alert', t('Device is offline. Check its Wi-Fi and petkit-local.'));
    }
    if (err && !BAD.includes(err.state))
      html += this._banner('mdi:alert-circle', tl(err.state), 'err');

    html += this._dayRow();

    html += `<div class="stats">${this._kind
      .stats(summary, isToday ? ' today' : '')
      .map(
        ([value, unit, label]) =>
          `<div class="stat"><b>${esc(value)}</b><small>${esc(t(unit))}</small><div>${esc(t(label))}</div></div>`,
      )
      .join('')}</div>`;

    const chips = CHIPS.filter(([k]) => k === 'all' || counts[k] || k === this._filter);
    html += `<h3>${t('Activity')}</h3><div class="chips">${chips
      .map(
        ([k, label]) =>
          `<button class="chip${k === this._filter ? ' on' : ''}" data-filter="${k}">${esc(t(label))}<span>${counts[k] || 0}</span></button>`,
      )
      .join('')}</div>`;

    for (const s of shown) html += this._row(s);
    // Paging needs a petkit-local with the Timeline Page sensor. Against an
    // older one there is nothing to answer, so say so instead of offering a
    // button that times out.
    const pageable = !!this._st(this._id('sensor', 'timeline_page'));
    if (!pageable && (this._more || !isToday))
      html += `<div class="empty">${t(
        isToday
          ? 'Older activity of today needs a newer petkit-local (the Timeline Page sensor is missing).'
          : 'Other days need a newer petkit-local (the Timeline Page sensor is missing).',
      )}</div>`;
    else if (this._loading) html += `<div class="empty">${t('Loading…')}</div>`;
    else if (this._failed)
      html += `<button class="loadmore" data-loadmore="1">${t('Could not load. Tap to try again.')}</button>`;
    else if (this._more)
      html += `<button class="loadmore" data-loadmore="1">${t('Show more')}</button>`;
    else if (!shown.length)
      html += `<div class="empty">${t(isToday ? 'No activity yet.' : 'No activity this day.')}</div>`;
    this._root.innerHTML = html;
    this._loadThumbs();
    this._watchVideos();
    this._watchMore();
  }

  /** "‹ [Today] ›": the arrows step a day, the middle opens the browser's own
   * date picker (an invisible <input type="date"> over the label). */
  _dayRow() {
    const today = ymd(new Date());
    const day = this._day || today;
    const label = this._isToday()
      ? t('Today')
      : this._dayLabel(new Date(`${day}T12:00:00`).getTime() / 1000);
    return `<div class="dayrow">
      <button class="nav" data-shift="-1" aria-label="${t('Previous day')}"><ha-icon icon="mdi:chevron-left"></ha-icon></button>
      <label class="dpick"><ha-icon icon="mdi:calendar"></ha-icon>${esc(label)}<input class="date" type="date" max="${today}" value="${day}" aria-label="${t('Pick a day')}"></label>
      <button class="nav" data-shift="1" aria-label="${t('Next day')}"${this._isToday() ? ' disabled' : ''}><ha-icon icon="mdi:chevron-right"></ha-icon></button>
    </div>`;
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
    const by = t(s.by === 'weight' ? 'by weight' : s.by === 'manual' ? 'corrected' : '');
    const tag = s.pet && by ? `<span class="tag">${by}</span>` : '';
    let pet = s.pet ? `<b>${esc(s.pet)}</b>` : '';
    // On a visit the name is the "who was this?" picker, like the panel's.
    if (s.pids && this._pets.length && this._device != null) {
      const ref = this._refs.push(s) - 1;
      pet = `<button class="who${s.pet ? '' : ' none'}" data-who="${ref}">${pet || t('Who was this?')}<ha-icon icon="mdi:menu-down"></ha-icon></button>`;
    }
    pet += tag;
    // Closed: time, kind, who and one line, with a small mark when there is a
    // recording to open. Open: the media and the steps as well. Nothing is
    // fetched for a closed card.
    const open = this._expanded.has(String(s.id));
    const hasMedia = s.m && (hasVideo(s.m) || s.m.still);
    const mark =
      !open && (hasMedia || (s.steps || []).length)
        ? `<ha-icon class="has" icon="${hasMedia && hasVideo(s.m) ? 'mdi:video-outline' : 'mdi:image-outline'}"></ha-icon>`
        : '';
    const steps = open
      ? (s.steps || [])
          .map(
            st => `<div class="step"><span>${esc(this._time(st.ts, true))}</span><div>
          <span class="lbl">${esc(tl(st.label))}</span>${st.m ? `<div class="tiles">${this._stepTiles(st.m)}</div>` : ''}</div></div>`,
          )
          .join('')
      : '';
    return `<div class="row fold${open ? ' open' : ''}" data-toggle="${esc(s.id)}">
      <div class="time">${esc(this._time(s.ts))}</div>
      <div class="what">
        <div class="head ${s.kind === 'error' ? 'kind-error' : ''}"><ha-icon icon="${esc(s.icon)}"></ha-icon>${esc(tl(s.tag))}${pet}${mark}<ha-icon class="chev" icon="mdi:chevron-down"></ha-icon></div>
        ${open && s.m ? this._hero(s.m) : ''}
        <div class="sub">${esc(tl(s.title))}</div>
      </div>
    </div>${steps ? `<div class="steps">${steps}</div>` : ''}`;
  }

  /** The card's own media, full width under its first line: the Highlight,
   * muted and looping, started by `_autoplay` once the list sits still, over
   * the event photo until then. A tap opens the Timelapse and Playback. */
  _hero(m) {
    const ref = this._refs.push(m) - 1;
    let face = '';
    if (m.clip) {
      // With a photo to show, nothing is fetched until it plays.
      const poster = m.still ? ` data-poster="${esc(m.still)}"` : '';
      const preload = m.still ? 'none' : 'metadata';
      face = `<video class="auto" data-path="${esc(m.clip)}"${poster} muted loop playsinline preload="${preload}"></video>`;
    } else if (m.still) {
      face = `<img data-path="${esc(m.still)}" alt="">`;
    } else if (m.lapse || m.full) {
      face = `<video data-path="${esc(m.lapse || m.full)}" muted preload="metadata" playsinline></video>`;
    }
    const play = hasVideo(m) ? '<ha-icon icon="mdi:play-circle"></ha-icon>' : '';
    return `<button class="hero" data-media="${ref}" data-mode="video" aria-label="${t('Open recording')}">${face}${play}</button>`;
  }

  // A cleaning step, like the panel: its recording, and its waste photos as a
  // separate gallery tile ("Check waste" with a count).
  _stepTiles(m) {
    let html = '';
    const ownStill = m.still && !(m.waste || []).includes(m.still);
    if (hasVideo(m)) html += this._tile(m, 'video', !ownStill);
    else if (ownStill) html += this._tile(m, 'video');
    for (const [key, cap] of [
      ['waste', 'Check waste'],
      ['health', 'Health'],
    ]) {
      if (m[key] && m[key].length) html += this._tile(m, key, false, cap);
    }
    return html;
  }

  /** One tile. `mode` is what it opens: `video` (or the photo, with none),
   * or a gallery (`waste`/`health`). `frame` shows the recording's first
   * frame instead of a photo, for a step whose only still is a waste photo
   * that already has a tile of its own. */
  _tile(m, mode, frame = false, cap = '') {
    const ref = this._refs.push(m) - 1;
    const gallery = mode !== 'video';
    const still = gallery ? m[mode][0] : m.still;
    const video = m.clip || m.lapse || m.full;
    let face = '';
    if (frame && video)
      face = `<video data-path="${esc(video)}" muted preload="metadata" playsinline></video>`;
    else if (still) face = `<img data-path="${esc(still)}" alt="">`;
    const play = !gallery && (video || m.wait) ? '<ha-icon icon="mdi:play-circle"></ha-icon>' : '';
    const n = gallery && m[mode].length > 1 ? `<span class="n">${m[mode].length}</span>` : '';
    return `<button class="thumb" data-media="${ref}" data-mode="${mode}" aria-label="${esc(t(cap || 'Open media'))}">
      ${face}${play}${n}${cap ? `<span class="cap">${esc(t(cap))}</span>` : ''}</button>`;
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
      `<button class="act more" data-more="1"><ha-icon icon="mdi:chevron-up"></ha-icon>${t('More')}</button>`;
    const more = this._config.more
      .map(a => this._action(a))
      .filter(a => a.exists)
      .map(a => this._actButton(a, off))
      .join('');
    const settings = this._config.settings_path
      ? `<button class="act" data-nav="${esc(this._config.settings_path)}"><ha-icon icon="mdi:cog"></ha-icon>${t('Settings')}</button>`
      : '';
    root.querySelector('.sheet.more').innerHTML =
      `<div class="grab"></div><div class="grid">${more}${settings}</div>`;
    this._place();
  }

  _actButton(a, off) {
    const armed = this._armed === a.entity;
    return `<button class="act${armed ? ' armed' : ''}" data-press="${esc(a.entity)}" data-confirm="${a.confirm ? 1 : ''}"${off ? ' disabled' : ''}>
      <ha-icon icon="${esc(a.icon)}"></ha-icon>${esc(t(armed ? 'Tap again' : a.name))}</button>`;
  }

  // Line the bar and the sheet up with the card, so on a wide screen they sit
  // under it rather than across the sidebar.
  _place() {
    if (!this._portal) return;
    const r = this.getBoundingClientRect();
    const wide = r.width > 0 && window.innerWidth > 700;
    for (const el of this._portal.shadowRoot.querySelectorAll('.bar, .sheet')) {
      el.style.left = wide ? `${r.left}px` : '0';
      el.style.width = wide ? `${r.width}px` : '100%';
    }
  }

  _onScroll(e) {
    this._queueAutoplay();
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
      if (d.filter === this._filter) return;
      this._filter = d.filter;
      this._resetPages();
      this._refresh();
    } else if (d.toggle !== undefined) {
      const id = d.toggle;
      if (this._expanded.has(id)) this._expanded.delete(id);
      else this._expanded.add(id);
      this._refresh(false);
    } else if (d.shift) {
      const base = new Date(`${this._day || ymd(new Date())}T12:00:00`);
      base.setDate(base.getDate() + Number(d.shift));
      this._setDay(ymd(base));
    } else if (d.loadmore) {
      this._loadMore();
    } else if (d.press) {
      if (el.disabled) return;
      this._press(d.press, !!d.confirm);
    } else if (d.more) {
      this._sheet(true);
    } else if (d.nav) {
      this._sheet(false);
      history.pushState(null, '', d.nav);
      window.dispatchEvent(new CustomEvent('location-changed', { detail: { replace: false } }));
    } else if (d.media !== undefined) {
      const m = this._refs[Number(d.media)];
      if (m) this._open(m, d.mode || 'video');
    } else if (d.tab) {
      this._viewer.tab = d.tab;
      this._renderViewer();
    } else if (d.step) {
      const v = this._viewer;
      const n = v.m[v.mode].length;
      v.i = (v.i + Number(d.step) + n) % n;
      this._renderViewer();
    } else if (d.close) {
      this._viewer = null;
      this._portal.shadowRoot.querySelector('.viewer-slot').innerHTML = '';
      this._queueAutoplay();
    } else if (d.who !== undefined) {
      const s = this._refs[Number(d.who)];
      if (s) this._openWho(s);
    } else if (d.pick !== undefined) {
      this._pick(Number(d.pick));
    }
  }

  /** Open `which` sheet (`more` or `who`), or close every sheet. */
  _sheet(open, which = 'more') {
    const root = this._portal.shadowRoot;
    for (const el of root.querySelectorAll('.sheet'))
      el.classList.toggle('open', open && el.classList.contains(which));
    root.querySelector('.scrim').classList.toggle('open', open);
  }

  // --- days and pages ------------------------------------------------------
  //
  // A page is asked for over HA's MQTT (any signed-in user may publish; the
  // panel's own API is for admins only) and answered on the Timeline Page
  // sensor, whose state is the request id. `before` is the time of the last
  // card shown, so cards arriving at the top of today do not shift the pages.

  _isToday() {
    return !this._day || this._day === ymd(new Date());
  }

  _resetPages() {
    this._older = [];
    this._more = undefined; // unknown until the day's counts or a page says
    this._counts = null;
    this._summary = null;
    this._loading = false;
    this._failed = false;
    this._req = null;
    clearTimeout(this._pageTimer);
  }

  /** Redraw now. `pages` false only redraws (opening a card); otherwise a day
   * with nothing loaded yet asks for its first page. */
  _refresh(pages = true) {
    this._sig = null;
    if (pages && !this._isToday() && !this._older.length && this._more !== false) this._loadMore();
    if (this._hass) this._render();
  }

  _setDay(day) {
    const today = ymd(new Date());
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day) || day > today) return;
    const next = day === today ? null : day;
    if (next === this._day) return;
    this._day = next;
    this._expanded.clear();
    this._resetPages();
    this._refresh();
  }

  _loadMore() {
    if (this._loading || !this._hass) return;
    if (!this._st(this._id('sensor', 'timeline_page'))) return; // nothing would answer
    const timeline = this._st(this._id('sensor', 'timeline'));
    const attrs = (timeline && timeline.attributes) || {};
    // Read here rather than off the last render, which a day change precedes.
    const device = attrs.device;
    if (device == null) return;
    // The oldest card on screen, live or loaded: the next page starts below it.
    const midnight = new Date().setHours(0, 0, 0, 0) / 1000;
    const onScreen = (this._isToday() ? (attrs.sessions || []).filter(s => s.ts >= midnight) : [])
      .filter(s => this._filter === 'all' || (s.filters || []).includes(this._filter))
      .concat(this._older);
    const before = onScreen.length ? Math.min(...onScreen.map(s => s.ts)) : null;
    this._req = `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;
    this._loading = true;
    this._failed = false;
    clearTimeout(this._pageTimer);
    this._pageTimer = setTimeout(() => {
      if (!this._loading) return;
      this._loading = false;
      this._failed = true;
      this._refresh(false);
    }, PAGE_TIMEOUT_MS);
    this._request(device, 'timeline_page', {
      req: this._req,
      date: this._day || ymd(new Date()),
      before,
      filter: this._filter,
    }).catch(() => {
      this._loading = false;
      this._failed = true;
      this._refresh(false);
    });
  }

  /** Send petkit-local one of the card's requests (`timeline_page`,
   * `timeline_pet`). Written to its request text entity where there is one:
   * `mqtt.publish` is admin-only in Home Assistant, so publishing it ourselves
   * answered "Unauthorized" to everyone but the owner. An older petkit-local,
   * without those entities, still gets the publish. */
  _request(device, name, body) {
    const payload = JSON.stringify(body);
    const entity = this._id('text', `${name}_request`);
    if (this._st(entity))
      return this._hass.callService('text', 'set_value', { entity_id: entity, value: payload });
    return this._hass.callService('mqtt', 'publish', {
      topic: `petkit-local/${device}/cmd/${name}`,
      payload,
    });
  }

  /** Take our page off the Timeline Page sensor, if it has arrived. Returns
   * whether it did. Another viewer's answer (a different id) is ignored. */
  _takePage() {
    if (!this._loading || !this._req) return false;
    const st = this._st(this._id('sensor', 'timeline_page'));
    if (!st || st.state !== this._req) return false;
    const a = st.attributes || {};
    if (a.filter !== this._filter || a.date !== (this._day || ymd(new Date()))) return false;
    clearTimeout(this._pageTimer);
    const have = new Set(this._older.map(s => s.id));
    for (const s of a.sessions || [])
      if (!have.has(s.id)) this._older.push(withDir(s, a.dir || ''));
    this._more = !!a.more;
    this._counts = a.counts || null;
    this._summary = a.summary || null;
    this._loading = false;
    this._req = null;
    return true;
  }

  /** Load the next page when "Show more" scrolls into view. */
  _watchMore() {
    if (this._moreIo) this._moreIo.disconnect();
    const btn = this._root.querySelector('.loadmore');
    if (!btn || this._failed) return;
    this._moreIo = new IntersectionObserver(
      entries => {
        if (entries.some(e => e.isIntersecting)) this._loadMore();
      },
      { rootMargin: '300px' },
    );
    this._moreIo.observe(btn);
  }

  // --- who was this? -------------------------------------------------------
  //
  // The same correction as the panel's picker: one cat, two cats who were in
  // the box together, or nobody. It goes to petkit-local over HA's own MQTT
  // (`ha/publisher.py::apply_pet_command`), which republishes this sensor.

  _openWho(s) {
    const opts = this._pets.map(([id, name]) => [[id], name]);
    this._pets.forEach(([a, an], i) =>
      this._pets.slice(i + 1).forEach(([b, bn]) => opts.push([[a, b], `${an} & ${bn}`])),
    );
    opts.push([[], t('Nobody')]);
    const cur = s.pids || [];
    const isCur = ids =>
      s.by != null && ids.length === cur.length && ids.every(id => cur.includes(id));
    this._who = { s, opts };
    this._portal.shadowRoot.querySelector('.sheet.who').innerHTML =
      `<div class="grab"></div><div class="ptitle">${t('Who was this?')}</div><div class="plist">${opts
        .map(
          ([ids, label], i) =>
            `<button class="pick${isCur(ids) ? ' on' : ''}" data-pick="${i}"><span>${esc(label)}</span>${isCur(ids) ? '<ha-icon icon="mdi:check"></ha-icon>' : ''}</button>`,
        )
        .join('')}</div>`;
    this._sheet(true, 'who');
  }

  _pick(i) {
    const { s, opts } = this._who || {};
    if (!s || !opts[i]) return;
    const [pets, label] = opts[i];
    this._sheet(false);
    this._request(this._device, 'timeline_pet', { event: s.id, pets })
      .then(() => this._toast(t('Saved: {x}', '', label)))
      .catch(err => this._toast(t('Could not save: {x}', '', err.message || err)));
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

  // --- the media viewer ------------------------------------------------------
  //
  // A recording opens on its Timelapse, with a tab for the full Playback; a
  // gallery (waste/health photos) pages through its photos. A Playback that is
  // still being stitched is shown as a disabled tab rather than offered as a
  // 4-second fragment. A card with only a Highlight opens that, without tabs.

  _open(m, mode) {
    const tab = VIDEO_TABS.map(([k]) => k).find(k => m[k]) || (m.clip ? 'clip' : null);
    this._viewer = { m, mode, tab, i: 0 };
    this._autoplay(); // pauses the list behind it
    this._renderViewer();
  }

  async _renderViewer() {
    const v = this._viewer;
    if (!v) return;
    const slot = this._portal.shadowRoot.querySelector('.viewer-slot');
    const m = v.m;
    let tabs = '';
    let path = null;
    let kind = 'img';
    let count = '';
    let nav = '';
    if (v.mode === 'video') {
      tabs = VIDEO_TABS.filter(([k]) => m[k] || (k === 'full' && m.wait))
        .map(([k, label]) =>
          m[k]
            ? `<button class="vtab${k === v.tab ? ' on' : ''}" data-tab="${k}">${t(label)}</button>`
            : `<button class="vtab" disabled>${t(label)} (${t('processing')})</button>`,
        )
        .join('');
      if (v.tab) {
        path = m[v.tab];
        kind = 'video';
      } else {
        path = m.still;
      }
    } else {
      const list = m[v.mode];
      path = list[v.i];
      if (list.length > 1) {
        count = `<div class="vcount">${v.i + 1} / ${list.length}</div>`;
        nav = `<button class="vnav prev" data-step="-1" aria-label="${t('Previous')}">‹</button>
          <button class="vnav next" data-step="1" aria-label="${t('Next')}">›</button>`;
      }
    }
    const head = `<div class="vhead">${tabs}<button class="close" data-close="1" aria-label="${t('Close')}"><ha-icon icon="mdi:close"></ha-icon></button></div>`;
    const url = path ? await this._resolve(path) : '';
    if (this._viewer !== v) return; // closed or moved on while signing
    const poster = kind === 'video' && m.still ? await this._resolve(m.still) : '';
    let body;
    if (!url) body = `<div class="vmsg">${t('This media is not available (yet).')}</div>`;
    else if (kind === 'video')
      body = `<video src="${esc(url)}"${poster ? ` poster="${esc(poster)}"` : ''} controls autoplay playsinline></video>`;
    else body = `<img src="${esc(url)}" alt="">`;
    slot.innerHTML = `<div class="viewer">${head}<div class="vbody">${body}${nav}</div>${count}</div>`;
  }

  // --- media ---------------------------------------------------------------

  async _resolve(rel) {
    const path = this._dir ? `${this._dir}/${rel}` : rel;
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
    for (const el of this._root.querySelectorAll('img[data-path], video[data-path]')) {
      // A signed URL is no proof the file is there: HA signs any path. A
      // missing file (or a media folder HA cannot see) hides the photo
      // rather than showing a broken-image icon.
      el.addEventListener('error', () => el.remove(), { once: true });
      const auto = el.classList.contains('auto');
      if (el.dataset.poster) this._resolve(el.dataset.poster).then(url => url && (el.poster = url));
      this._resolve(el.dataset.path).then(url => {
        if (!url) return el.remove();
        if (auto) {
          el.src = url;
          this._queueAutoplay();
          return;
        }
        // A recording's tile shows a frame from half a second in, which is
        // what the panel's server-side thumbnail is too.
        el.src = el.tagName === 'VIDEO' ? `${url}#t=0.5` : url;
      });
    }
  }

  // --- inline highlights ---------------------------------------------------
  //
  // One highlight plays at a time: the first one mostly on screen, and only
  // once the list has stopped scrolling for AUTOPLAY_DELAY_MS, so flicking
  // through the list does not start (and download) every clip on the way.

  _watchVideos() {
    if (this._io) this._io.disconnect();
    this._visible = new Set();
    this._io = new IntersectionObserver(
      entries => {
        for (const en of entries) {
          if (en.isIntersecting) this._visible.add(en.target);
          else {
            this._visible.delete(en.target);
            en.target.pause();
          }
        }
        this._queueAutoplay();
      },
      { threshold: 0.6 },
    );
    for (const v of this._root.querySelectorAll('video.auto')) {
      const hero = v.parentElement;
      v.addEventListener('playing', () => hero.classList.add('playing'));
      v.addEventListener('pause', () => hero.classList.remove('playing'));
      this._io.observe(v);
    }
  }

  _queueAutoplay() {
    clearTimeout(this._playTimer);
    this._playTimer = setTimeout(() => this._autoplay(), AUTOPLAY_DELAY_MS);
  }

  _autoplay() {
    if (!this._root) return;
    const videos = [...this._root.querySelectorAll('video.auto')];
    const pick = this._viewer ? null : videos.find(v => this._visible.has(v) && v.src);
    for (const v of videos) {
      if (v === pick) {
        if (v.paused) v.play().catch(() => {}); // a browser may refuse; the photo stays
      } else if (!v.paused) v.pause();
    }
  }

  // --- time ----------------------------------------------------------------

  _lang() {
    return (
      this._config.language ||
      (this._hass.locale && this._hass.locale.language) ||
      this._hass.language ||
      undefined
    );
  }

  /** Set the module's language from the config or this user's profile. */
  _useLang() {
    const want = String(this._lang() || 'en')
      .toLowerCase()
      .split('-')[0];
    LANG = LANGS.includes(want) ? want : 'en';
  }

  _t(str) {
    return t(str);
  }

  _time(ts, seconds = false) {
    return new Date(ts * 1000).toLocaleTimeString(this._lang(), {
      hour: '2-digit',
      minute: '2-digit',
      ...(seconds ? { second: '2-digit' } : {}),
    });
  }

  _dayLabel(ts) {
    const d = new Date(ts * 1000);
    const start = x => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
    const days = Math.round((start(new Date()) - start(d)) / 86400000);
    if (days === 0) return t('Today');
    if (days === 1) return t('Yesterday');
    return d.toLocaleDateString(this._lang(), { weekday: 'long', day: 'numeric', month: 'long' });
  }
}

/** Invisible: warms the camera streams of `prefixes` while its page is open,
 * so the live view is already running when one of them is opened.
 *
 *   type: custom:petkit-warm
 *   prefixes: [petkit_t6_20241114tb0758, petkit_d4sh_20241203da0344]
 */
class PetkitWarm extends HTMLElement {
  setConfig(config) {
    const list = (config && (config.prefixes || (config.prefix ? [config.prefix] : []))) || [];
    if (!list.length) throw new Error('petkit-warm: `prefixes` is required');
    this._prefixes = list;
  }

  set hass(hass) {
    this._hass = hass;
    this._start();
  }

  connectedCallback() {
    this.style.display = 'none';
    this._start();
  }

  disconnectedCallback() {
    clearInterval(this._timer);
    this._timer = null;
  }

  _start() {
    if (this._timer || !this._hass || !this._prefixes || !this.isConnected) return;
    const go = () => this._prefixes.forEach(p => warmStream(this._hass, p, false));
    go();
    this._timer = setInterval(go, WARM_EVERY_MS);
  }

  getCardSize() {
    return 0;
  }
}

if (!customElements.get('petkit-warm')) customElements.define('petkit-warm', PetkitWarm);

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
