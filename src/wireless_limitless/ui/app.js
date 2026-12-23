'use strict';
/* Wireless Limitless UI. Renders the hub snapshot pushed by Python through
   window.WL.onState and calls window.pywebview.api.* for every change.
   Device-provided strings are always inserted with textContent. */
(() => {
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

  const KIND = {
    earbuds: ['이어버드', 'k-earbuds'], headphones: ['헤드폰', 'k-headphones'], headset: ['헤드셋', 'k-headphones'],
    handsfree: ['헤드셋', 'k-headphones'], audio: ['오디오', 'k-headphones'], speaker: ['스피커', 'k-speaker'],
    car: ['차량 오디오', 'k-speaker'], microphone: ['마이크', 'k-speaker'], phone: ['휴대폰', 'k-phone'],
    keyboard: ['키보드', 'k-keyboard'], mouse: ['마우스', 'k-mouse'], input: ['입력 장치', 'k-keyboard'],
    wearable: ['웨어러블', 'k-watch'], computer: ['컴퓨터', 'k-computer'], other: ['블루투스 기기', 'k-other'],
  };
  const SCENES = [
    ['adaptive', '적응형', '소음에 맞춰 자동 조절'], ['indoor', '실내', '사무실·카페'], ['commute', '출퇴근', '버스·지하철'],
    ['noisy', '시끄러운 곳', '비행기·공사장'], ['wind', '바람 소음', '야외 바람 소리 줄이기'],
  ];
  const LEVELED = new Set(['indoor', 'commute', 'noisy']);
  const TOUCH_FUNCS = [
    ['none', '없음'], ['play_pause', '재생 / 일시정지'], ['previous', '이전 곡'], ['next', '다음 곡'],
    ['voice_assistant', '음성 비서'], ['volume_up', '볼륨 크게'], ['volume_down', '볼륨 작게'],
    ['game_mode', '게임 모드 켜기/끄기'], ['anc', '소음 제어 전환'],
  ];
  const TONE_LEVELS = [[4, '낮음'], [6, '보통'], [8, '높음'], [10, '최대']];
  const QCY_TABS = [['qcy-home', '컨트롤'], ['qcy-touch', '터치 조작'], ['qcy-settings', '기기 설정']];
  const MODE_ICON = { off: 'i-normal', normal: 'i-normal', anc: 'i-anc', ambient: 'i-ambient', transparency: 'i-ambient', adaptive: 'i-adaptive', wind: 'i-anc' };
  const FREQ_LABEL = (f) => (f >= 1000 ? `${f / 1000}k` : `${f}`);

  let H = null;         // hub snapshot
  let api = null;       // pywebview api (or preview mock)
  let selKey = null;    // selected device key
  let page = 'device';  // 'device' | 'app'
  let qcyTab = 'qcy-home';
  let S = null;         // QCY state of the selected device (when it is a QCY)
  let caps = null;      // QCY caps currently built into the DOM
  let pendingUpdate = null;
  const memo = { anc: { scene: 'adaptive', level: 2 }, trans: { vocal: false, level: 4 }, gains: new Array(10).fill(0) };
  const drag = { eq: false, balance: false, ambient: false, volume: false, level: false };

  // ------------------------------------------------------------ plumbing
  async function call(method, ...args) {
    if (!api || typeof api[method] !== 'function') { toast('앱이 아직 준비되지 않았어요.', 'error'); return { ok: false }; }
    try {
      const res = (await api[method](...args)) || { ok: true };
      if (res.ok === false && res.error) toast(res.error, 'error');
      return res;
    } catch (err) {
      toast('요청을 처리하지 못했어요.', 'error');
      return { ok: false };
    }
  }
  const vcall = (action, ...args) => call('vendor', selKey, action, args);

  function toast(text, kind = 'ok') {
    const el = document.createElement('div');
    el.className = `toast ${kind}`;
    el.innerHTML = `<svg><use href="#i-${kind === 'error' ? 'warn' : 'check'}"/></svg><span></span>`;
    el.querySelector('span').textContent = text;
    $('#toasts').append(el);
    setTimeout(() => el.remove(), kind === 'error' ? 6000 : 3200);
  }
  function debounce(fn, ms) { let t = 0; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; }
  function icon(id) { return `<svg><use href="#${id}"/></svg>`; }
  function kindOf(d) { return KIND[d.kind] || KIND.other; }
  const device = () => (H && H.devices.find((d) => d.key === selKey)) || null;

  // -------------------------------------------------------- static build
  function buildStatic() {
    const scenes = $('#ancScenes');
    for (const [key, label, tip] of SCENES) {
      const b = document.createElement('button');
      b.type = 'button'; b.className = 'chip'; b.dataset.scene = key; b.setAttribute('role', 'radio');
      b.textContent = label; b.title = tip;
      scenes.append(b);
    }
    for (const sel of $$('#touchGrid select')) for (const [key, label] of TOUCH_FUNCS) sel.add(new Option(label, key));
    const tone = $('#toneSeg');
    for (const [level, label] of TONE_LEVELS) {
      const b = document.createElement('button');
      b.type = 'button'; b.dataset.level = level; b.setAttribute('role', 'radio'); b.textContent = label;
      tone.append(b);
    }
  }

  function buildQcyCaps(c) {
    caps = c;
    const presets = $('#eqPresets');
    presets.replaceChildren();
    for (const p of [...c.eqPresets, { key: 'custom', label: '사용자 지정' }]) {
      const b = document.createElement('button');
      b.type = 'button'; b.className = 'chip'; b.dataset.preset = p.key; b.setAttribute('role', 'radio');
      b.textContent = p.label;
      presets.append(b);
    }
    const bands = $('#eqBands');
    bands.replaceChildren();
    c.eqFreqs.forEach((f, i) => {
      const band = document.createElement('div');
      band.className = 'eq-band';
      band.innerHTML = `<output>0</output><input type="range" class="range" min="-${c.eqGainLimit}" max="${c.eqGainLimit}" step="1" value="0"><label></label>`;
      band.querySelector('label').textContent = FREQ_LABEL(f);
      const input = band.querySelector('input');
      input.dataset.band = i;
      input.setAttribute('aria-label', `${FREQ_LABEL(f)}Hz`);
      bands.append(band);
    });
    buildGrid();
  }

  // --------------------------------------------------------------- render
  function render() {
    if (!H) return;
    $('#hubBanner').hidden = !H.error;
    $('#hubBannerText').textContent = H.error || '';
    if (!selKey || !H.devices.some((d) => d.key === selKey)) {
      const preferred = H.selected && H.devices.find((d) => d.key === H.selected);
      selKey = (preferred || H.devices.find((d) => d.connected) || H.devices[0] || {}).key || null;
    }
    renderDeviceList();
    renderDiscovery();
    const d = device();
    const target = page === 'app' ? 'app' : (d ? 'device' : 'empty');
    for (const p of $$('.page')) p.classList.toggle('active', p.id === `page-${target}`);
    $('#navApp').classList.toggle('active', page === 'app');
    if (target === 'empty') renderEmpty();
    if (target === 'device') { renderHero(d); renderVendor(d); }
  }

  function renderDeviceList() {
    const list = $('#deviceList');
    const items = H.devices.map((d) => {
      const [label, ico] = kindOf(d);
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'dev-item';
      btn.dataset.key = d.key;
      btn.setAttribute('role', 'option');
      btn.classList.toggle('active', d.key === selKey && page === 'device');
      btn.classList.toggle('on', d.connected);
      btn.classList.toggle('busy', !!d.busy);
      btn.innerHTML = `<span class="dev-ico">${icon(ico)}</span><span class="dev-text"><b></b><small></small></span><i class="dev-dot"></i>`;
      btn.querySelector('b').textContent = d.name;
      const battery = batteryList(d);
      const level = battery.length ? Math.min(...battery.map((b) => b.level)) : null;
      btn.querySelector('small').textContent = d.busy === 'connecting' ? '연결 중…' : d.busy === 'disconnecting' ? '연결 해제 중…'
        : d.connected ? `연결됨${level != null ? ` · ${level}%` : ''}` : `${label} · 연결 안 됨`;
      return btn;
    });
    list.replaceChildren(...items);
  }

  function vendorBattery(v) {
    if (!v || !v.state) return null;
    return v.ui === 'qcy' ? v.state.battery : (v.state.state && v.state.state.battery) || v.state.battery || null;
  }

  function batteryList(d) {
    const vb = vendorBattery(d.vendor);
    const out = [];
    if (vb && d.connected) {
      for (const [side, label] of [['left', 'L'], ['right', 'R'], ['case', '케이스'], ['single', '']]) {
        if (vb[side] != null) out.push({ label, level: vb[side], charging: !!vb[`${side}Charging`] });
      }
    }
    if (!out.length && d.battery != null && d.connected) out.push({ label: '', level: d.battery, charging: false });
    return out;
  }

  function renderHero(d) {
    const [, ico] = kindOf(d);
    $('#hero').classList.toggle('off', !d.connected);
    $('#heroIcon').innerHTML = `<use href="#${ico}"/>`;
    $('#heroName').textContent = d.name;
    const chip = $('#heroStatus');
    chip.className = `status-chip${d.connected ? ' on' : ''}${d.busy ? ' busy' : ''}`;
    $('#heroStatusText').textContent = d.busy === 'connecting' ? '연결 중…' : d.busy === 'disconnecting' ? '연결 해제 중…'
      : d.connected ? '연결됨' : '연결 안 됨';
    const v = d.vendor;
    const badge = $('#heroVendor');
    badge.hidden = !v;
    if (v) {
      badge.className = `vendor-badge${v.experimental ? ' exp' : ''}`;
      badge.innerHTML = v.experimental ? icon('i-flask') : '';
      badge.append(document.createTextNode(`${v.name} 전용 기능${v.experimental ? ' · 실험적' : ''}`));
    }
    const pills = batteryList(d).map((b) => {
      const el = document.createElement('span');
      el.className = `bpill${b.level <= 20 ? ' low' : ''}`;
      el.innerHTML = `${b.label ? '<small></small>' : ''}<span class="bar"><i></i></span><span class="pct"></span>${b.charging ? icon('i-bolt') : ''}`;
      if (b.label) el.querySelector('small').textContent = b.label;
      el.querySelector('.bar i').style.setProperty('--w', `${b.level}%`);
      el.querySelector('.pct').textContent = `${b.level}%`;
      return el;
    });
    $('#heroBattery').replaceChildren(...pills);

    const a = d.audio || {};
    const btnConnect = $('#btnConnect');
    btnConnect.hidden = !a.canConnect;
    btnConnect.disabled = !!d.busy;
    btnConnect.className = `btn ${d.connected ? 'soft' : 'primary'}`;
    btnConnect.innerHTML = icon(d.connected ? 'i-unlink' : 'i-link');
    btnConnect.append(document.createTextNode(d.busy === 'connecting' ? '연결 중…' : d.busy === 'disconnecting' ? '해제 중…' : d.connected ? '연결 해제' : '연결'));
    const live = d.connected && a.active;
    $('#btnOutput').hidden = !live || a.isOutput;
    $('#outputChip').hidden = !live || !a.isOutput;
    $('#btnFind').hidden = !(v && v.ui === 'qcy' && v.status === 'connected');
    $('#heroVolume').hidden = !live || a.volume == null;
    if (live && a.volume != null && !drag.volume) {
      const r = $('#volumeRange');
      r.value = Math.round(a.volume * 100);
      paintRange(r);
      $('#volumeOut').textContent = r.value;
    }
    $('#btnMute').innerHTML = icon(a.muted ? 'i-mute' : 'i-sound');
    $('#btnMute').setAttribute('aria-label', a.muted ? '음소거 해제' : '음소거');
  }

  function renderVendor(d) {
    const v = d.vendor;
    const area = $('#vendorArea');
    const status = $('#vendorStatus');
    let view = 'generic';
    area.classList.remove('idle');
    if (!v) {
      $('#genericHint').textContent = d.audio && d.audio.isAudio
        ? '연결, 소리 출력 전환, 볼륨은 위에서 바꿀 수 있어요.' : 'Windows가 직접 관리하는 기기예요. 연결 상태와 배터리를 보여 드려요.';
      status.hidden = true;
      $('#vendorTabs').replaceChildren();
    } else {
      const connected = v.status === 'connected';
      area.classList.toggle('idle', !connected);
      status.hidden = connected;
      status.classList.toggle('error', v.status === 'error' && d.connected);
      $('#btnVendorRetry').hidden = !(v.status === 'error' && d.connected);
      $('#vendorStatusText').textContent = !d.connected ? '기기를 연결하면 전용 기능을 쓸 수 있어요.'
        : v.status === 'error' ? (v.message || '전용 기능에 연결하지 못했어요.') : '전용 기능에 연결하는 중…';
      status.querySelector('.spinner').hidden = !d.connected || v.status === 'error';
      if (v.ui === 'qcy') {
        view = qcyTab;
        renderTabs(QCY_TABS, qcyTab);
        S = v.state;
        if (S) renderQcy(); else renderEq();  // no session yet: model unknown, keep only what every QCY has
      } else {
        view = 'schema';
        $('#vendorTabs').replaceChildren();
        renderSchema(v);
      }
    }
    for (const p of $$('.vpage')) p.classList.toggle('active', p.dataset.v === view);
  }

  function renderTabs(tabs, active) {
    const nav = $('#vendorTabs');
    if (nav.childElementCount !== tabs.length) {
      nav.replaceChildren(...tabs.map(([key, label]) => {
        const b = document.createElement('button');
        b.type = 'button'; b.dataset.tab = key; b.textContent = label;
        return b;
      }));
    }
    for (const b of $$('button', nav)) b.classList.toggle('active', b.dataset.tab === active);
  }

  function renderEmpty() {
    const loading = !H.ready;
    $('#emptyTitle').textContent = loading ? '기기를 불러오는 중' : '페어링된 블루투스 기기가 없어요';
    $('#emptyText').textContent = loading ? '' : '기기 추가로 새 기기를 연결해 보세요.';
    $('#btnEmptyAdd').hidden = loading;
  }

  // ------------------------------------------------------- QCY renderers
  const seenNotice = {};  // per device: id of the last failure already shown
  function renderNotice() {
    const n = S.notice;
    if (n && seenNotice[selKey] !== n.id) { seenNotice[selKey] = n.id; toast(n.text, 'error'); }
  }

  function renderQcy() {
    renderNotice();
    if (S.caps && (!caps || caps.vendorId !== S.caps.vendorId)) buildQcyCaps(S.caps);
    renderAnc();
    renderEq();
    renderBalance();
    setCheck('#gameToggle', S.toggles && S.toggles.game);
    renderTouch();
    renderQcySettings();
    $('#findModal').classList.toggle('finding', !!S.finding);
    $('#findToggle').textContent = S.finding ? '소리 멈추기' : '소리 울리기';
  }

  function setCheck(sel, value) { const el = $(sel); if (value !== null && value !== undefined) el.checked = !!value; }

  function renderAnc() {
    const anc = S.anc;
    $('#ancPending').hidden = !S.ancPending;
    for (const tile of $$('#ancModes .mode-tile')) {
      const on = !!anc && tile.dataset.mode === anc.mode;
      tile.classList.toggle('active', on);
      tile.setAttribute('aria-checked', on);
    }
    for (const d of $$('.card-anc .anc-detail')) d.classList.toggle('active', !!anc && d.dataset.for === anc.mode);
    if (!anc) return;
    if (anc.mode === 'anc') { memo.anc.scene = anc.scene; if (anc.level) memo.anc.level = anc.level; }
    else if (anc.mode === 'transparency') { memo.trans.vocal = anc.vocal; if (anc.level) memo.trans.level = anc.level; }
    const scene = anc.mode === 'anc' ? anc.scene : memo.anc.scene;
    for (const chip of $$('#ancScenes .chip')) {
      chip.classList.toggle('active', chip.dataset.scene === scene);
      chip.setAttribute('aria-checked', chip.dataset.scene === scene);
    }
    $('#ancLevelRow').hidden = !LEVELED.has(scene);
    const level = anc.mode === 'anc' ? anc.level : memo.anc.level;
    for (const b of $$('#ancLevels button')) b.classList.toggle('active', Number(b.dataset.level) === level);
    const vocal = anc.mode === 'transparency' ? anc.vocal : memo.trans.vocal;
    $('#vocalToggle').checked = !!vocal;
    $('#ambientBlock').classList.toggle('disabled', !!vocal);
    const range = $('#ambientRange');
    range.disabled = !!vocal;
    if (!drag.ambient) { range.value = memo.trans.level; paintRange(range); $('#ambientOut').textContent = memo.trans.level; }
  }

  function renderEq() {
    // Models whose EQ wire format is unverified (caps.eq === false) keep only the balance slider.
    // Before the first connection the model (and so caps) is unknown: don't show an EQ that may not exist.
    const eqOk = !!(S && S.caps && S.caps.eq !== false);
    for (const sel of ['#eqPresets', '.card-sound .eq-graph', '.card-sound .divider']) $(sel).hidden = !eqOk;
    $('.card-sound .card-head h2').lastChild.textContent = eqOk ? '이퀄라이저' : '좌우 밸런스';
    $('#balanceName').hidden = !eqOk;  // the card title already says it
    if (!eqOk) { $('#eqEditor').hidden = true; return; }
    const eq = S.eq;
    const active = eq ? eq.preset : null;
    for (const chip of $$('#eqPresets .chip')) {
      chip.classList.toggle('active', chip.dataset.preset === active);
      chip.setAttribute('aria-checked', chip.dataset.preset === active);
    }
    const custom = active === 'custom';
    $('#eqEditor').hidden = !custom;
    if (custom && eq.gains && !drag.eq) { memo.gains = eq.gains.slice(); setBandInputs(memo.gains); }
    drawCurve(eq ? (custom && drag.eq ? bandsFromGains(memo.gains) : eq.bands) : []);
  }

  function setBandInputs(gains) {
    $$('#eqBands .range').forEach((input, i) => {
      input.value = gains[i];
      paintCenter(input);
      input.closest('.eq-band').querySelector('output').textContent = fmtDb(gains[i]);
    });
  }
  const fmtDb = (g) => (g > 0 ? `+${g}` : `${g}`);
  const bandsFromGains = (gains) => (caps ? caps.eqFreqs.map((f, i) => [f, gains[i], 1.0, 0]) : []);

  function renderBalance() {
    if (S.balance == null || drag.balance) return;
    const r = $('#balanceRange');
    r.value = S.balance;
    paintCenter(r);
    $('#balanceOut').textContent = balanceLabel(S.balance);
  }
  const balanceLabel = (v) => (v === 50 ? '가운데' : v < 50 ? `왼쪽 +${50 - v}` : `오른쪽 +${v - 50}`);

  function renderTouch() {
    if (!S.touch) return;
    for (const sel of $$('#touchGrid select')) {
      const value = S.touch[sel.dataset.slot];
      if (value == null) continue;
      if (![...sel.options].some((o) => o.value === value)) sel.add(new Option(`알 수 없음 (${value})`, value));
      if (document.activeElement !== sel) sel.value = value;
    }
  }

  function renderQcySettings() {
    const wear = S.wear;
    if (wear) {
      $('#wearToggle').checked = wear.enabled;
      $('#ancOnWearToggle').checked = wear.ancOnWear;
      $('#ancOnWearRow').hidden = !wear.enabled;
    }
    const t = S.toggles || {};
    setCheck('#sleepToggle', t.sleep);
    setCheck('#ldacToggle', t.ldac);
    setCheck('#multiToggle', t.multipoint);
    for (const b of $$('#toneSeg button')) b.classList.toggle('active', Number(b.dataset.level) === S.toneVolume);
    const autoSel = $('#autoOffSel');
    if (S.autoOff && document.activeElement !== autoSel) {
      const m = S.autoOff.minutes;
      const preset = m == null ? 'off' : String(m);
      const known = [...autoSel.options].some((o) => o.value === preset);
      autoSel.value = known ? preset : 'custom';
      $('#autoOffCustomRow').hidden = known;
      if (!known && document.activeElement !== $('#autoOffCustom')) $('#autoOffCustom').value = m;
    }
    const discSel = $('#discOffSel');
    if (S.disconnectOff && document.activeElement !== discSel) discSel.value = S.disconnectOff.minutes == null ? 'off' : String(S.disconnectOff.minutes);
    const nameInput = $('#nameInput');
    if (document.activeElement !== nameInput && S.name != null) nameInput.value = S.name;
    nameInput.placeholder = S.device ? S.device.model : '';
    $('#factModel').textContent = S.device ? S.device.model : '-';
    $('#factFirmware').textContent = S.device && S.device.firmware ? S.device.firmware : '-';
    $('#factAddress').textContent = S.device ? S.device.address : '-';
  }

  // ---------------------------------------------------- schema renderer
  function renderSchema(v) {
    const snap = v.state || {};
    const c = snap.caps || {};
    const st = snap.state || {};
    const noise = c.noise;
    $('#schemaNoise').hidden = !noise;
    if (noise) {
      const tiles = $('#schemaModes');
      if (tiles.dataset.sig !== JSON.stringify(noise.modes)) {
        tiles.dataset.sig = JSON.stringify(noise.modes);
        tiles.replaceChildren(...noise.modes.map((m) => {
          const b = document.createElement('button');
          b.type = 'button'; b.className = 'mode-tile'; b.dataset.mode = m.key; b.setAttribute('role', 'radio');
          b.innerHTML = `<span class="tile-ico">${icon(MODE_ICON[m.key] || 'i-anc')}</span><span></span>`;
          b.querySelector('span:last-child').textContent = m.label;
          return b;
        }));
      }
      const cur = st.noise || {};
      for (const t of $$('.mode-tile', tiles)) t.classList.toggle('active', t.dataset.mode === cur.mode);
      const lv = noise.levels && noise.levels[cur.mode];
      $('#schemaLevelBlock').hidden = !lv;
      if (lv && !drag.level) {
        const r = $('#schemaLevel');
        r.min = lv.min; r.max = lv.max; r.value = cur.level != null ? cur.level : lv.min;
        paintRange(r);
        $('#schemaLevelLabel').textContent = lv.label || '레벨';
        $('#schemaLevelOut').textContent = r.value;
      }
    }
    const eq = c.eq;
    $('#schemaEq').hidden = !eq;
    if (eq) {
      const chips = $('#schemaEqPresets');
      if (chips.dataset.sig !== JSON.stringify(eq.presets)) {
        chips.dataset.sig = JSON.stringify(eq.presets);
        chips.replaceChildren(...eq.presets.map((p) => {
          const b = document.createElement('button');
          b.type = 'button'; b.className = 'chip'; b.dataset.preset = p.key; b.setAttribute('role', 'radio');
          b.textContent = p.label;
          return b;
        }));
      }
      const cur = st.eq && st.eq.preset;
      for (const b of $$('.chip', chips)) b.classList.toggle('active', b.dataset.preset === cur);
    }
    const toggles = c.toggles || [];
    $('#schemaToggles').hidden = !toggles.length;
    const rows = $('#schemaToggleRows');
    if (rows.dataset.sig !== JSON.stringify(toggles)) {
      rows.dataset.sig = JSON.stringify(toggles);
      rows.replaceChildren(...toggles.map((t) => {
        const row = document.createElement('label');
        row.className = 'row';
        row.innerHTML = '<span class="row-text"><b></b></span><input type="checkbox" class="switch">';
        row.querySelector('b').textContent = t.label;
        row.querySelector('input').dataset.toggle = t.key;
        return row;
      }));
    }
    for (const input of $$('input[data-toggle]', rows)) {
      const val = st.toggles ? st.toggles[input.dataset.toggle] : null;
      if (val != null) input.checked = !!val;
    }
    $('#schemaNote').textContent = c.note || '실험적 기능이에요. 모델에 따라 일부 동작하지 않을 수 있어요.';
  }

  // --------------------------------------------------------- discovery
  function renderDiscovery() {
    const disc = H.discovery || { running: false, found: [] };
    $('#scanState').classList.toggle('done', !disc.running);
    $('#scanStateText').textContent = disc.running ? '주변 기기를 찾는 중' : disc.found.length ? `${disc.found.length}개 찾았어요` : '찾은 기기가 없어요';
    $('#btnRescan').disabled = disc.running;
    const list = $('#foundList');
    const busy = new Set($$('button[data-pair]:disabled', list).map((b) => b.dataset.pair));
    list.replaceChildren(...disc.found.map((f) => {
      const row = document.createElement('div');
      row.className = 'found-item';
      row.innerHTML = `<span class="dev-ico">${icon('k-other')}</span><span><b></b><small></small></span><button class="btn primary sm" type="button">페어링</button>`;
      row.querySelector('b').textContent = f.name;
      row.querySelector('small').textContent = f.transport === 'le' ? 'Bluetooth LE' : 'Bluetooth';
      const b = row.querySelector('button');
      b.dataset.pair = f.id;
      if (busy.has(f.id)) { b.disabled = true; b.textContent = '페어링 중…'; }
      return row;
    }));
  }

  // ------------------------------------------------------ range painting
  function pct(input) { const min = Number(input.min), max = Number(input.max); return max === min ? 0 : ((Number(input.value) - min) / (max - min)) * 100; }
  function paintRange(input) { input.style.setProperty('--fill', `${pct(input)}%`); }
  function paintCenter(input) { const p = pct(input); input.style.setProperty('--lo', `${Math.min(p, 50)}%`); input.style.setProperty('--hi', `${Math.max(p, 50)}%`); }

  // --------------------------------------------------------- EQ curve SVG
  const FS = 48000, W = 600, HT = 160, DB_RANGE = 12;
  function biquadDb(f, [f0, gain, q, kind]) {
    const w0 = (2 * Math.PI * f0) / FS, alpha = Math.sin(w0) / (2 * Math.max(q, 0.1)), cos = Math.cos(w0);
    let b0, b1, b2, a0, a1, a2;
    if (kind === 4) { b0 = (1 + cos) / 2; b1 = -(1 + cos); b2 = (1 + cos) / 2; a0 = 1 + alpha; a1 = -2 * cos; a2 = 1 - alpha; }
    else {
      if (!gain) return 0;
      const A = Math.pow(10, gain / 40);
      b0 = 1 + alpha * A; b1 = -2 * cos; b2 = 1 - alpha * A; a0 = 1 + alpha / A; a1 = -2 * cos; a2 = 1 - alpha / A;
    }
    const w = (2 * Math.PI * f) / FS, c1 = Math.cos(w), s1 = Math.sin(w), c2 = Math.cos(2 * w), s2 = Math.sin(2 * w);
    const nr = b0 + b1 * c1 + b2 * c2, ni = -(b1 * s1 + b2 * s2), dr = a0 + a1 * c1 + a2 * c2, di = -(a1 * s1 + a2 * s2);
    return 10 * Math.log10((nr * nr + ni * ni) / (dr * dr + di * di));
  }
  const xOf = (f) => (Math.log10(f / 20) / Math.log10(1000)) * W;
  const yOf = (db) => HT / 2 - (Math.max(-DB_RANGE, Math.min(DB_RANGE, db)) / DB_RANGE) * (HT / 2 - 12);
  function buildGrid() {
    const lines = [];
    for (const f of [50, 100, 200, 500, 1000, 2000, 5000, 10000]) lines.push(`<line x1="${xOf(f)}" x2="${xOf(f)}" y1="0" y2="${HT}"/>`);
    for (const db of [-6, 6]) lines.push(`<line x1="0" x2="${W}" y1="${yOf(db)}" y2="${yOf(db)}"/>`);
    lines.push(`<line class="zero" x1="0" x2="${W}" y1="${yOf(0)}" y2="${yOf(0)}"/>`);
    $('#eqCurve .eq-grid').innerHTML = lines.join('');
  }
  function drawCurve(bands) {
    const pts = [];
    for (let i = 0; i <= 140; i++) {
      const f = 20 * Math.pow(1000, i / 140);
      pts.push(`${xOf(f).toFixed(1)},${yOf(bands.reduce((s, b) => s + biquadDb(f, b), 0)).toFixed(1)}`);
    }
    const line = `M${pts.join(' L')}`;
    $('#eqCurve .eq-line').setAttribute('d', line);
    $('#eqCurve .eq-fill').setAttribute('d', `${line} L${W},${HT} L0,${HT} Z`);
  }

  // --------------------------------------------------------------- events
  function ancPayload(mode) {
    if (mode === 'anc') return { mode, scene: memo.anc.scene, level: LEVELED.has(memo.anc.scene) ? memo.anc.level : null };
    if (mode === 'transparency') return { mode, vocal: memo.trans.vocal, level: memo.trans.vocal ? null : memo.trans.level };
    return { mode: 'normal' };
  }

  function bindGeneric() {
    $('#deviceList').addEventListener('click', (e) => {
      const item = e.target.closest('.dev-item');
      if (!item) return;
      if (selKey !== item.dataset.key) { selKey = item.dataset.key; caps = null; qcyTab = 'qcy-home'; call('select_device', selKey); }
      page = 'device';
      render();
      $('#main').scrollTop = 0;
    });
    $('#navApp').addEventListener('click', () => { page = 'app'; render(); });
    for (const id of ['#btnAddDevice', '#btnEmptyAdd']) $(id).addEventListener('click', openAddDevice);
    $('#btnRescan').addEventListener('click', () => call('discover'));
    $('#btnAddWinSettings').addEventListener('click', () => call('open_bluetooth_settings'));
    $('#btnBtSettings').addEventListener('click', () => call('open_bluetooth_settings'));
    $('#foundList').addEventListener('click', async (e) => {
      const b = e.target.closest('button[data-pair]');
      if (!b) return;
      b.disabled = true; b.textContent = '페어링 중…';
      const res = await call('pair', b.dataset.pair);
      if (res.ok) toast('페어링했어요.');
      else { b.disabled = false; b.textContent = '페어링'; }
    });
    $('#btnConnect').addEventListener('click', async () => {
      const d = device();
      if (!d) return;
      const res = await call('connect_device', d.key, !d.connected);
      if (res.ok) toast(d.connected ? '연결을 끊었어요.' : '연결했어요.');
    });
    $('#btnOutput').addEventListener('click', async () => {
      const d = device();
      if (d && (await call('set_output', d.key)).ok) toast('이 기기로 소리를 내보내요.');
    });
    const vol = $('#volumeRange');
    const sendVol = debounce(() => { call('set_volume', selKey, Number(vol.value) / 100); drag.volume = false; }, 150);
    vol.addEventListener('input', () => { drag.volume = true; paintRange(vol); $('#volumeOut').textContent = vol.value; sendVol(); });
    $('#btnMute').addEventListener('click', () => { const d = device(); if (d) call('set_mute', d.key, !(d.audio && d.audio.muted)); });
    $('#btnUnpair').addEventListener('click', async () => {
      const d = device();
      if (!d) return;
      const ok = await confirmBox({ title: '페어링 해제', text: `${d.name}을(를) 이 PC에서 지워요. 다시 쓰려면 새로 페어링해야 해요.`, okText: '해제', danger: true });
      if (ok && (await call('unpair', d.key)).ok) toast('페어링을 해제했어요.');
    });
    $('#btnVendorRetry').addEventListener('click', () => {
      const d = device();
      if (d && d.vendor) vcall(d.vendor.ui === 'qcy' ? 'reconnect' : 'refresh');
    });
    $('#vendorTabs').addEventListener('click', (e) => {
      const b = e.target.closest('button[data-tab]');
      if (b) { qcyTab = b.dataset.tab; render(); }
    });
    $('#schemaModes').addEventListener('click', (e) => {
      const t = e.target.closest('.mode-tile');
      if (t) vcall('set_noise', t.dataset.mode, null);
    });
    const lvl = $('#schemaLevel');
    lvl.addEventListener('input', () => { drag.level = true; paintRange(lvl); $('#schemaLevelOut').textContent = lvl.value; });
    lvl.addEventListener('change', () => {
      drag.level = false;
      const d = device();
      const cur = d && d.vendor && d.vendor.state && d.vendor.state.state && d.vendor.state.state.noise;
      vcall('set_noise', cur ? cur.mode : null, Number(lvl.value));
    });
    $('#schemaEqPresets').addEventListener('click', (e) => {
      const c = e.target.closest('.chip');
      if (c) vcall('set_eq', c.dataset.preset);
    });
    $('#schemaToggleRows').addEventListener('change', (e) => {
      const input = e.target.closest('input[data-toggle]');
      if (input) vcall('set_toggle', input.dataset.toggle, input.checked);
    });
  }

  function bindQcy() {
    $('#ancModes').addEventListener('click', (e) => { const t = e.target.closest('.mode-tile'); if (t) vcall('set_anc', ancPayload(t.dataset.mode)); });
    $('#ancScenes').addEventListener('click', (e) => { const c = e.target.closest('.chip'); if (!c) return; memo.anc.scene = c.dataset.scene; vcall('set_anc', ancPayload('anc')); });
    $('#ancLevels').addEventListener('click', (e) => { const b = e.target.closest('button'); if (!b) return; memo.anc.level = Number(b.dataset.level); vcall('set_anc', ancPayload('anc')); });
    $('#vocalToggle').addEventListener('change', (e) => { memo.trans.vocal = e.target.checked; vcall('set_anc', ancPayload('transparency')); });
    const ambient = $('#ambientRange');
    ambient.addEventListener('input', () => { drag.ambient = true; paintRange(ambient); $('#ambientOut').textContent = ambient.value; });
    ambient.addEventListener('change', () => { drag.ambient = false; memo.trans.level = Number(ambient.value); memo.trans.vocal = false; vcall('set_anc', ancPayload('transparency')); });
    $('#eqPresets').addEventListener('click', (e) => {
      const c = e.target.closest('.chip');
      if (!c) return;
      if (c.dataset.preset === 'custom') vcall('set_eq_custom', memo.gains.slice()); else vcall('set_eq_preset', c.dataset.preset);
    });
    const sendGains = debounce(() => { vcall('set_eq_custom', memo.gains.slice()); drag.eq = false; }, 220);
    $('#eqBands').addEventListener('input', (e) => {
      const input = e.target.closest('.range');
      if (!input) return;
      drag.eq = true;
      memo.gains[Number(input.dataset.band)] = Number(input.value);
      paintCenter(input);
      input.closest('.eq-band').querySelector('output').textContent = fmtDb(Number(input.value));
      drawCurve(bandsFromGains(memo.gains));
      sendGains();
    });
    $('#eqFlat').addEventListener('click', () => { memo.gains = new Array(10).fill(0); setBandInputs(memo.gains); vcall('set_eq_custom', memo.gains.slice()); });
    const bal = $('#balanceRange');
    const sendBalance = debounce(() => { vcall('set_balance', Number(bal.value)); drag.balance = false; }, 180);
    bal.addEventListener('input', () => {
      drag.balance = true;
      if (Math.abs(Number(bal.value) - 50) <= 2) bal.value = 50;
      paintCenter(bal);
      $('#balanceOut').textContent = balanceLabel(Number(bal.value));
      sendBalance();
    });
    bal.addEventListener('dblclick', () => { bal.value = 50; bal.dispatchEvent(new Event('input')); });
    $('#gameToggle').addEventListener('change', (e) => vcall('set_toggle', 'game', e.target.checked));
    $('#sleepToggle').addEventListener('change', (e) => vcall('set_toggle', 'sleep', e.target.checked));
    for (const [id, key, label] of [['#ldacToggle', 'ldac', 'LDAC 고음질'], ['#multiToggle', 'multipoint', '듀얼 기기 연결']]) {
      $(id).addEventListener('change', async (e) => {
        const want = e.target.checked;
        e.target.checked = !want;
        const ok = await confirmBox({ title: `${label} ${want ? '켜기' : '끄기'}`, text: '이어버드가 잠깐 다시 시작될 수 있어요.', okText: want ? '켜기' : '끄기' });
        if (ok) vcall('set_toggle', key, want);
      });
    }
    const sendWear = () => vcall('set_wear', $('#wearToggle').checked, $('#ancOnWearToggle').checked);
    $('#wearToggle').addEventListener('change', sendWear);
    $('#ancOnWearToggle').addEventListener('change', sendWear);
    $('#toneSeg').addEventListener('click', (e) => { const b = e.target.closest('button'); if (b) vcall('set_tone_volume', Number(b.dataset.level)); });
    $('#autoOffSel').addEventListener('change', (e) => {
      const v = e.target.value;
      $('#autoOffCustomRow').hidden = v !== 'custom';
      if (v === 'custom') { $('#autoOffCustom').focus(); return; }
      vcall('set_auto_off', v === 'off' ? null : Number(v));
    });
    $('#autoOffApply').addEventListener('click', () => {
      const m = Math.round(Number($('#autoOffCustom').value));
      if (!(m >= 1 && m <= 1440)) { toast('1~1440분 사이로 입력해 주세요.', 'error'); return; }
      vcall('set_auto_off', m);
    });
    $('#discOffSel').addEventListener('change', (e) => vcall('set_disconnect_off', e.target.value === 'off' ? null : Number(e.target.value)));
    $('#touchGrid').addEventListener('change', (e) => { const s = e.target.closest('select'); if (s) vcall('set_touch', Number(s.dataset.slot), s.value); });
    $('#nameSave').addEventListener('click', async () => {
      const name = $('#nameInput').value.trim();
      if (!name) { toast('이름을 입력해 주세요.', 'error'); return; }
      if (new TextEncoder().encode(name).length > 31) { toast('이름이 너무 길어요. (한글 10자까지)', 'error'); return; }
      if ((await vcall('rename', name)).ok) toast('이름을 바꿨어요. 다시 연결하면 반영돼요.');
    });
    $('#nameInput').addEventListener('keydown', (e) => { if (e.key === 'Enter') $('#nameSave').click(); });
    $('#btnFind').addEventListener('click', () => openModal('#findModal'));
    $('#findToggle').addEventListener('click', () => vcall('find', !(S && S.finding)));
    $('#btnResetDefault').addEventListener('click', async () => {
      const ok = await confirmBox({ title: '기본값 복원', text: '이어버드 설정을 출고 상태로 되돌려요. 페어링은 유지돼요.', okText: '복원' });
      if (ok && (await vcall('reset_default')).ok) toast('기본값으로 복원했어요.');
    });
    $('#btnFactoryReset').addEventListener('click', async () => {
      const ok = await confirmBox({ title: '공장 초기화', text: '모든 설정과 페어링 기록이 지워져요. 모든 기기에서 다시 페어링해야 해요.', ack: '페어링이 모두 지워지는 것을 이해했어요.', okText: '공장 초기화', danger: true });
      if (ok) vcall('factory_reset');
    });
  }

  function bindApp() {
    $('#btnCheckUpdate').addEventListener('click', () => checkUpdate(true));
    $('#autoUpdateToggle').addEventListener('change', (e) => call('set_auto_update_check', e.target.checked));
    $('#autostartToggle').addEventListener('change', async (e) => {
      const r = await call('set_autostart', e.target.checked);
      if (r && r.ok === false) e.target.checked = !e.target.checked;
    });
    $('#btnUpdateBanner').addEventListener('click', () => openUpdateModal());
    $('#btnUpdateDismiss').addEventListener('click', () => { $('#updateBanner').hidden = true; });
    $('#updateApply').addEventListener('click', applyUpdate);
    for (const modal of $$('.modal')) modal.addEventListener('click', (e) => { if (e.target === modal || e.target.closest('[data-close]')) closeModal(modal); });
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') $$('.modal').filter((m) => !m.hidden).forEach(closeModal); });
    window.addEventListener('focus', () => { if (api && api.refresh) api.refresh(); });
  }

  function openAddDevice() { openModal('#addModal'); if (!(H && H.discovery && H.discovery.running)) call('discover'); }

  // --------------------------------------------------------------- modals
  function openModal(sel) { $(sel).hidden = false; }
  function closeModal(modal) {
    modal.hidden = true;
    if (modal.id === 'findModal' && S && S.finding) vcall('find', false);
    if (modal._resolve) { modal._resolve(false); modal._resolve = null; }
  }
  function confirmBox({ title, text, okText = '확인', ack = null, danger = false }) {
    const modal = $('#confirmModal');
    $('#confirmTitle').textContent = title;
    $('#confirmText').textContent = text;
    const ok = $('#confirmOk');
    ok.textContent = okText;
    ok.className = `btn ${danger ? 'danger' : 'primary'}`;
    $('#confirmAckRow').hidden = !ack;
    $('#confirmAck').checked = false;
    ok.disabled = !!ack;
    if (ack) $('#confirmAckText').textContent = ack;
    $('#confirmAck').onchange = (e) => { ok.disabled = !e.target.checked; };
    modal.hidden = false;
    return new Promise((resolve) => {
      modal._resolve = resolve;
      ok.onclick = () => { modal._resolve = null; modal.hidden = true; resolve(true); };
    });
  }

  // -------------------------------------------------------------- updates
  async function checkUpdate(manual) {
    const status = $('#updateStatus');
    if (manual) status.textContent = '확인하는 중…';
    const res = await call('check_update');
    if (!res || res.ok === false) { status.textContent = '확인하지 못했어요'; return; }
    if (!res.available) { status.textContent = '최신 버전이에요'; if (manual) toast('이미 최신 버전이에요.'); return; }
    pendingUpdate = res;
    status.textContent = `새 버전 ${res.version}`;
    $('#navUpdateBadge').hidden = false;
    $('#updateBannerTitle').textContent = `새 버전 ${res.version}이 있어요`;
    $('#updateBanner').hidden = false;
    if (manual) openUpdateModal();
  }
  function openUpdateModal() {
    if (!pendingUpdate) return;
    $('#updateTitle').textContent = `v${pendingUpdate.version} 업데이트`;
    $('#updateLead').textContent = pendingUpdate.canApply ? '앱이 잠시 닫혔다가 새 버전으로 다시 열려요.' : '소스로 실행 중이라 자동 교체는 할 수 없어요.';
    $('#updateChangelog').textContent = pendingUpdate.changelog || '(변경 사항 없음)';
    $('#updateApply').hidden = !pendingUpdate.canApply;
    $('#updateProgress').hidden = true;
    openModal('#updateModal');
  }
  async function applyUpdate() {
    const btn = $('#updateApply');
    btn.disabled = true; btn.textContent = '내려받는 중…';
    $('#updateProgress').hidden = false;
    const res = await call('apply_update');
    if (!res.ok) { btn.disabled = false; btn.textContent = '다시 시도'; } else btn.textContent = '다시 시작하는 중…';
  }

  // ---------------------------------------------------------------- start
  window.WL = {
    onState(state) { H = state; render(); },
    onUpdateProgress(p) { $('#updateProgress i').style.width = `${Math.round(p * 100)}%`; },
  };

  async function attach(backend) {
    if (api || !backend || typeof backend.get_state !== 'function') return;
    api = backend;
    const info = await call('get_app_info');
    if (info && info.version) {
      $('#appVersion').textContent = `v${info.version}`;
      $('#appVersionFoot').textContent = `v${info.version}`;
      $('#autoUpdateToggle').checked = !!info.checkUpdatesOnStart;
    }
    const as = await call('get_autostart');
    if (as && as.available) { $('#autostartRow').hidden = false; $('#autostartToggle').checked = !!as.enabled; }
    const state = await call('get_state');
    if (state && state.devices) WL.onState(state);
    if (info && info.checkUpdatesOnStart) setTimeout(() => checkUpdate(false), 4000);
  }

  document.addEventListener('DOMContentLoaded', () => {
    buildStatic();
    bindGeneric();
    bindQcy();
    bindApp();
    const start = location.hash.replace('#', '');
    if (start === 'app') page = 'app';
    else if (['qcy-touch', 'qcy-settings'].includes(start)) qcyTab = start;
    if (window.pywebview && window.pywebview.api) attach(window.pywebview.api);
    else if (window.WL_PREVIEW) attach(window.WL_PREVIEW);
  });
  window.addEventListener('pywebviewready', () => attach(window.pywebview.api));
})();
