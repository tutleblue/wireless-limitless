'use strict';
/* Tray flyout: noise control + volume for the connected earbuds.
   Same backend bridge as the main window (window.pywebview.api). */
(() => {
  const $ = (s) => document.querySelector(s);
  const QCY_MODES = [['anc', '노이즈 캔슬링', 'i-anc'], ['transparency', '주변음', 'i-ambient'], ['normal', '일반', 'i-normal']];
  const ICON = { off: 'i-normal', normal: 'i-normal', anc: 'i-anc', adaptive: 'i-anc', ambient: 'i-ambient', transparency: 'i-ambient' };
  let api = null;
  let H = null;
  let key = null;
  let dragging = false;
  const lastAnc = {};  // per device: last noise-cancelling payload, reused when re-enabling ANC

  const call = async (m, ...a) => {
    try { return (await api[m](...a)) || { ok: true }; } catch (e) { return { ok: false }; }
  };

  function candidates() {
    if (!H) return [];
    return H.devices.filter((d) => d.connected && d.audio && d.audio.isAudio)
      .sort((a, b) => (b.audio.isOutput - a.audio.isOutput) || ((b.vendor ? 1 : 0) - (a.vendor ? 1 : 0)));
  }

  function batteryText(d) {
    const v = d.vendor;
    const b = v && v.state && (v.ui === 'qcy' ? v.state.battery : v.state.state && v.state.state.battery);
    const parts = [];
    if (b) for (const [k, l] of [['left', 'L'], ['right', 'R'], ['case', '케이스'], ['single', '']]) if (b[k] != null) parts.push(`${l ? `${l} ` : ''}${b[k]}%`);
    if (!parts.length && d.battery != null) parts.push(`${d.battery}%`);
    return parts.join(' · ') || '연결됨';
  }

  function noiseModel(d) {
    const v = d.vendor;
    if (!v) return null;
    if (v.ui === 'qcy') {
      const s = v.state || {};
      return { modes: QCY_MODES, current: s.anc ? s.anc.mode : null, pending: !!s.ancPending, live: v.status === 'connected', qcy: true, state: s };
    }
    const caps = v.state && v.state.caps;
    if (!caps || !caps.noise) return null;
    const st = (v.state.state && v.state.state.noise) || {};
    return { modes: caps.noise.modes.map((m) => [m.key, m.label, ICON[m.key] || 'i-anc']), current: st.mode, pending: false, live: v.status === 'connected', qcy: false };
  }

  function render() {
    const list = candidates();
    if (!list.some((d) => d.key === key)) key = list.length ? list[0].key : null;
    const d = list.find((x) => x.key === key);
    $('#empty').hidden = !!d;
    for (const id of ['#tiles', '#volRow', '.head']) document.querySelector(id).hidden = !d;
    $('#ancNote').hidden = true;
    if (!d) return;
    $('#devName').textContent = d.name;
    $('#devBattery').textContent = batteryText(d);
    $('#devSwitch').disabled = list.length < 2;
    $('#devSwitch').title = list.length > 1 ? '다른 기기로 바꾸기' : '';
    $('#devIcon').innerHTML = `<use href="#${d.kind === 'headphones' ? 'k-headphones' : 'k-earbuds'}"/>`;

    const nm = noiseModel(d);
    const tiles = $('#tiles');
    tiles.hidden = !nm;
    if (nm) {
      if (nm.qcy && nm.state.anc && nm.state.anc.mode === 'anc') lastAnc[d.key] = nm.state.anc;
      const sig = nm.modes.map((m) => m[0]).join();
      if (tiles.dataset.sig !== sig) {
        tiles.dataset.sig = sig;
        tiles.replaceChildren(...nm.modes.map(([k, label, ico]) => {
          const b = document.createElement('button');
          b.type = 'button'; b.className = 'tile'; b.dataset.mode = k;
          b.innerHTML = `<svg><use href="#${ico}"/></svg><span></span>`;
          b.querySelector('span').textContent = label;
          return b;
        }));
      }
      for (const b of tiles.children) {
        b.classList.toggle('on', b.dataset.mode === nm.current);
        b.classList.toggle('pending', nm.pending && b.dataset.mode === nm.current);
        b.disabled = !nm.live;
      }
      if (!nm.live) { $('#ancNote').hidden = false; $('#ancNote').textContent = '소음 제어에 연결하는 중…'; }
    }

    const q = d.vendor && d.vendor.ui === 'qcy' ? d.vendor.state : null;
    $('#toneRow').hidden = !(q && q.toneVolume != null);
    if (q) for (const b of $('#toneSeg').children) {
      b.classList.toggle('on', Number(b.dataset.level) === q.toneVolume);
      b.disabled = d.vendor.status !== 'connected';
    }

    const a = d.audio;
    $('#volRow').hidden = !a.active || a.volume == null;
    if (a.volume != null && !dragging) {
      $('#vol').value = Math.round(a.volume * 100);
      paint();
    }
    $('#btnMute').innerHTML = `<svg><use href="#${a.muted ? 'i-mute' : 'i-sound'}"/></svg>`;
  }

  function paint() {
    const v = $('#vol');
    v.style.setProperty('--fill', `${v.value}%`);
    $('#volVal').textContent = v.value;
  }

  function ancPayload(d, mode) {
    if (mode === 'anc') return lastAnc[d.key] || { mode: 'anc', scene: 'adaptive', level: null };
    if (mode === 'transparency') {
      const cur = d.vendor.state && d.vendor.state.anc;
      return cur && cur.mode === 'transparency' ? cur : { mode: 'transparency', vocal: false, level: 4 };
    }
    return { mode: 'normal' };
  }

  function bind() {
    $('#tiles').addEventListener('click', async (e) => {
      const b = e.target.closest('.tile');
      const d = H && H.devices.find((x) => x.key === key);
      if (!b || !d || b.disabled) return;
      const nm = noiseModel(d);
      const res = nm.qcy ? await call('vendor', key, 'set_anc', [ancPayload(d, b.dataset.mode)])
        : await call('vendor', key, 'set_noise', [b.dataset.mode, null]);
      if (res.ok === false && res.error) { $('#ancNote').hidden = false; $('#ancNote').textContent = res.error; }
    });
    $('#toneSeg').addEventListener('click', async (e) => {
      const b = e.target.closest('button');
      if (!b || b.disabled) return;
      const res = await call('vendor', key, 'set_tone_volume', [Number(b.dataset.level)]);
      if (res.ok === false && res.error) { $('#ancNote').hidden = false; $('#ancNote').textContent = res.error; }
    });
    let t = 0;
    $('#vol').addEventListener('input', () => {
      dragging = true; paint();
      clearTimeout(t);
      t = setTimeout(async () => { await call('set_volume', key, Number($('#vol').value) / 100); dragging = false; }, 120);
    });
    $('#btnMute').addEventListener('click', () => {
      const d = H.devices.find((x) => x.key === key);
      if (d) call('set_mute', key, !d.audio.muted);
    });
    $('#devSwitch').addEventListener('click', () => {
      const list = candidates();
      if (list.length < 2) return;
      key = list[(list.findIndex((d) => d.key === key) + 1) % list.length].key;
      $('#tiles').dataset.sig = '';
      render();
    });
    $('#btnOpen').addEventListener('click', () => call('show_main'));
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') call('hide_flyout'); });
    // Close like the Windows flyouts when focus moves elsewhere, but only after
    // the panel actually had focus (showing it can emit a stray blur first).
    let hadFocus = false;
    window.addEventListener('focus', () => { hadFocus = true; });
    window.addEventListener('blur', () => { if (hadFocus) { hadFocus = false; call('hide_flyout'); } });
  }

  window.WL = { onState(s) { H = s; render(); }, onUpdateProgress() {} };

  async function attach(backend) {
    if (api || !backend || typeof backend.get_state !== 'function') return;
    api = backend;
    const s = await call('get_state');
    if (s && s.devices) WL.onState(s);
  }
  document.addEventListener('DOMContentLoaded', () => {
    bind();
    if (window.pywebview && window.pywebview.api) attach(window.pywebview.api);
    else if (window.WL_PREVIEW) attach(window.WL_PREVIEW);
  });
  window.addEventListener('pywebviewready', () => attach(window.pywebview.api));
})();
