'use strict';

// The short player on the cover and the detailed player share one recording.
function initAudio() {
  const audio = document.querySelector('#demo');
  const buttons = [...document.querySelectorAll('[data-audio-button]')];
  const progress = document.querySelector('.mini-progress');
  const sliders = [...document.querySelectorAll('[data-seek]')];
  const times = [...document.querySelectorAll('[data-time]')];
  const error = document.querySelector('.audio-error');
  const samples = document.querySelector('.samples');
  // Peak levels for evenly spaced windows of this specific recording.
  const peaks = [8,9,29,39,28,36,32,34,17,8,9,9,9,11,9,8,9,9,21,35,31,26,9,9,9,9,8,9,9,8,9,9,9,9,9,9,35,32,34,35,29,33,28,37,14,35,28,30,34,12,39,26,30,34,30,32,33,28,24,9,9,9];
  const bars = peaks.map(peak => {
    const bar = document.createElement('span');
    bar.style.setProperty('--bar', peak + 'px');
    samples.append(bar);
    return bar;
  });
  const duration = () => Number.isFinite(audio.duration) && audio.duration > 0 ? audio.duration : 18.475;
  const clock = time => '0:' + String(Math.floor(time)).padStart(2, '0');
  const syncTime = () => {
    const total = duration();
    const current = audio.currentTime;
    sliders.forEach(el => {
      el.max = total;
      el.value = current;
      el.setAttribute('aria-valuetext', clock(current) + ' / ' + clock(total));
    });
    times.forEach(el => { el.textContent = clock(current); });
    bars.forEach((el, i) => el.classList.toggle('played', i < current / total * bars.length));
  };
  const syncState = () => {
    const playing = !audio.paused && !audio.ended;
    const label = playing ? '暂停播放' : audio.ended ? '重新播放' : audio.currentTime ? '继续播放' : '听听客厅实录';
    buttons.forEach(button => {
      button.setAttribute('aria-label', label);
      button.querySelector('use').setAttribute('href', playing ? '#pause' : '#play');
    });
    document.querySelector('[data-action]').textContent = label;
    if (playing) {
      error.hidden = true;
      progress.hidden = false;
    }
    if (audio.ended) progress.hidden = true;
    syncTime();
  };
  function failed() {
    syncState();
    error.hidden = false;
    audio.controls = true;
    document.querySelector('.controls').hidden = true;
    document.querySelector('#recording').scrollIntoView();
  }
  async function toggle(event) {
    event.preventDefault();
    if (!audio.paused) { audio.pause(); return; }
    if (audio.ended) audio.currentTime = 0;
    try { await audio.play(); } catch (reason) {
      if (reason.name !== 'AbortError') failed();
    }
  }
  if (!(audio.canPlayType('audio/mp4') || audio.canPlayType('audio/mpeg'))) return;
  const cover = buttons[0];
  cover.setAttribute('role', 'button');
  cover.addEventListener('keydown', event => { if (event.key === ' ') { event.preventDefault(); cover.click(); } });
  buttons.forEach(b => b.addEventListener('click', toggle));
  sliders.forEach(slider => slider.addEventListener('input', () => {
    const value = Number(slider.value);
    if (audio.readyState === 0) {
      audio.addEventListener('loadedmetadata', () => { audio.currentTime = value; }, {once:true});
      if (audio.networkState !== audio.NETWORK_LOADING) audio.load();
    } else {
      audio.currentTime = value;
      syncTime();
    }
  }));
  ['play','pause','ended','playing'].forEach(ev => audio.addEventListener(ev, syncState));
  ['loadedmetadata','timeupdate','seeked'].forEach(ev => audio.addEventListener(ev, syncTime));
  audio.addEventListener('error', failed);
  document.querySelector('.controls').hidden = false;
  audio.controls = false;
  syncState();
}

function initNavigation() {
  const toggle = document.querySelector('.menu-button');
  const nav = document.querySelector('#menu');
  const header = document.querySelector('.site-head');
  toggle.hidden = false;
  function setOpen(open) {
    nav.classList.toggle('shown', open);
    toggle.setAttribute('aria-expanded', String(open));
    toggle.setAttribute('aria-label', open ? '关闭导航' : '打开导航');
  }
  toggle.addEventListener('click', () => {
    const willOpen = !nav.classList.contains('shown');
    setOpen(willOpen);
    if (willOpen) nav.querySelector('a').focus({ preventScroll: true });
  });
  document.addEventListener('click', e => {
    if (!header.contains(e.target) || e.target.closest('a')) setOpen(false);
  });
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && nav.classList.contains('shown')) { setOpen(false); toggle.focus(); }
  });
  header.addEventListener('focusout', e => { if (e.relatedTarget && !header.contains(e.relatedTarget)) setOpen(false); });
  const anchors = selector => [...document.querySelectorAll(selector)].map(a => [a, document.querySelector(a.hash)]);
  const sections = anchors('#menu a');
  const scenes = anchors('.timeline a');
  function activate(list, y) {
    let active = null;
    for (const [a, target] of list) if (target.getBoundingClientRect().top <= y) active = a;
    for (const [a] of list) {
      if (a === active) a.setAttribute('aria-current', 'location');
      else a.removeAttribute('aria-current');
    }
  }
  function update() {
    activate(sections, Math.max(innerHeight * 0.25, header.offsetHeight + 40));
    activate(scenes, innerHeight * 0.48);
    pending = false;
  }
  let pending = false;
  function schedule() {
    if (!pending) { pending = true; requestAnimationFrame(update); }
  }
  addEventListener('scroll', schedule, {passive:true});
  addEventListener('resize', schedule);
  document.querySelectorAll('details').forEach(el => el.addEventListener('toggle', schedule));
  update();
}

function initViewer() {
  const dialog = document.querySelector('#viewer');
  if (!dialog.showModal) return;
  const pan = dialog.querySelector('.pan');
  const large = pan.querySelector('img');
  const fit = document.querySelector('#fit');
  const fileLink = document.querySelector('#full');
  const magnify = (enable, fx = 0.5, fy = 0.5) => {
    pan.classList.toggle('magnified', enable);
    fit.textContent = enable ? '适应屏幕' : '放大';
    large.style.width = enable ? Math.max(large.naturalWidth, pan.clientWidth * 1.55) + 'px' : '';
    pan.scrollLeft = enable ? pan.scrollWidth * fx - pan.clientWidth / 2 : 0;
    pan.scrollTop = enable ? pan.scrollHeight * fy - pan.clientHeight / 2 : 0;
  };
  document.querySelectorAll('[data-zoom]').forEach((link, index) => {
    const picture = link.querySelector('img');
    picture.id = 'illustration-' + index;
    link.setAttribute('aria-describedby', picture.id);
    link.setAttribute('aria-haspopup', 'dialog');
    const badge = document.createElement('span');
    badge.className = 'expand';
    badge.innerHTML = '<svg aria-hidden="true"><use href="#expand"/></svg>';
    link.append(badge);
    link.addEventListener('click', event => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      fileLink.href = link.href;
      large.src = link.href;
      large.alt = link.querySelector('img').alt;
      magnify(false);
      dialog.showModal();
    });
  });
  fit.addEventListener('click', () => magnify(!pan.classList.contains('magnified')));
  large.addEventListener('click', e => {
    const r = large.getBoundingClientRect();
    magnify(!pan.classList.contains('magnified'), (e.clientX - r.left) / r.width, (e.clientY - r.top) / r.height);
  });
  dialog.querySelector('#close').addEventListener('click', () => dialog.close());
  dialog.addEventListener('click', e => { if (e.target === pan || e.target === dialog) dialog.close(); });
}

initAudio();
initNavigation();
initViewer();
