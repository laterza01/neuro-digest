'use strict';

const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
const clamp = (v, a = 0, b = 1) => Math.min(b, Math.max(a, v));
const lerp = (a, b, t) => a + (b - a) * t;
const ease = (t) => (t < .5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2);
const $ = (id) => document.getElementById(id);

// Seeded random: the page looks the same on every visit.
function seeded(seed) {
  let s = seed;
  return () => (s = (s * 16807) % 2147483647) / 2147483647;
}

/* ── EEG traces, one channel per topic colour ── */
function drawTraces(svg, colours, seed, opacity = .38) {
  const rnd = seeded(seed);
  const gap = 240 / (colours.length + 1);
  svg.innerHTML = colours.map((c, i) => {
    const y = gap * (i + 1);
    const spike = 200 + rnd() * 1000;
    let d = `M0 ${y}`;
    for (let x = 6; x <= 1440; x += 6) {
      const near = Math.abs(x - spike) < 24;
      const amp = near ? 28 : 5 + 3 * Math.sin(x / 90 + i);
      d += ` L${x} ${(y + (rnd() - .5) * amp + Math.sin(x / (26 + i * 3)) * 2.5).toFixed(1)}`;
    }
    return `<path pathLength="1" d="${d}" style="stroke:var(--${c});opacity:${opacity};animation-delay:${i * .12}s"/>`;
  }).join('');
}
drawTraces($('hero-traces'), ['stroke', 'epilepsy', 'als', 'ms', 'genetics', 'sleep', 'dementia'], 11, .55);
drawTraces($('cta-traces'), ['stroke', 'ms', 'genetics', 'sleep'], 29);

/* ── The 27 sources of the 7 December 2026 issue ── */
const TOPICS = [
  ['Stroke', 'stroke', ['Infectious Conditions and Stroke', 'Endemic Infections and Cerebrovascular Disease', 'Infection, Thromboinflammation, and Stroke', 'Hepatitis C Virus–Associated Cerebrovascular Disease', 'AI-Based Outcome Prediction After Thrombectomy', 'Choose Right for Left Hemispheric ICH', 'Predictors of Recovery From Aphasia After Stroke', 'Forecasting the Burden and Cost of Stroke', 'AI Outcome Prediction Using CT Imaging']],
  ['Epilepsy', 'epilepsy', ['Thalamic SEEG versus deep brain stimulation', 'Unreported seizures on subscalp EEG', 'Corpus callosotomy across epilepsy types', 'Burden of antiseizure medication side effects', 'The epilepsy treatment gap in Latin America', 'White matter abnormalities in seizure networks', 'Mechanistic categorization of first seizures']],
  ['Dementia', 'dementia', ['Tangle measures and co-pathologies in AD', 'Ultraprocessed foods and vascular brain injury', 'Plasma proteomics in REM sleep behaviour disorder']],
  ['Neurogenetics', 'genetics', ['The X chromosome in neurological disease', 'Genetic analysis of the X chromosome', 'MECP2 in health and disease']],
  ['MS', 'ms', ['MS and NMOSD treatment in Africa', 'Paramagnetic rim lesion heterogeneity']],
  ['ALS', 'als', ['Intraindividual NfL fluctuations in ALS', 'Antiretroviral therapy targeting HML-2']],
  ['Sleep', 'sleep', ['Oveporexton approved for narcolepsy type 1']],
];
const COLUMNS = [[0, 6, 4, 5], [1, 2, 3]]; // topic indexes per column

const field = $('field');
const mail = $('mail');
const rnd = seeded(7);

$('rows').innerHTML = TOPICS.map(([name, c]) =>
  `<div class="row"><span>${name}</span><div class="bar" style="background:color-mix(in srgb,var(--${c}) 16%,transparent)"></div></div>`).join('');
const bars = [...$('rows').querySelectorAll('.bar')];

const make = (cls, c, html) => {
  const el = document.createElement('div');
  el.className = cls;
  el.style.setProperty('--c', `var(--${c})`);
  el.innerHTML = html;
  field.appendChild(el);
  return el;
};
const labels = TOPICS.map(([name, c]) => make('group-label', c, `<i class="dot"></i>${name}`));
const chips = TOPICS.flatMap(([, c, titles], topic) => titles.map((title, n) => ({
  el: make('chip', c, `<i class="dot"></i><span>${title}</span>`),
  topic, n, rx: rnd(), ry: rnd(), tilt: (rnd() - .5) * 14,
})));

let geo = null;
function measure() {
  const W = field.clientWidth, H = field.clientHeight;
  const cw = Math.min(264, (W - 16) / 2), rowH = H / 18, ch = Math.min(26, rowH - 4);
  field.style.setProperty('--cw', `${cw}px`);
  field.style.setProperty('--ch', `${ch}px`);

  const groups = [], slots = [];
  COLUMNS.forEach((list, col) => {
    const x = col * (cw + 16) + Math.max(0, (W - (cw * 2 + 16)) / 2);
    let row = 0;
    list.forEach((t) => {
      groups[t] = { x, y: row * rowH + 4 };
      row += 1;
      slots[t] = TOPICS[t][2].map(() => ({ x, y: row++ * rowH }));
    });
  });

  // .mail is centred with translate(-50%,-50%): compute its box from layout sizes.
  const left = (W - mail.offsetWidth) / 2, top = (H - mail.offsetHeight) / 2;
  const targets = bars.map((b) => {
    let x = left, y = top;
    for (let el = b; el && el !== mail; el = el.offsetParent) { x += el.offsetLeft; y += el.offsetTop; }
    return { x, y, w: b.offsetWidth, h: b.offsetHeight };
  });
  geo = { W, H, cw, ch, groups, slots, targets };
}

const CAPTIONS = ['27 articles · 5 journals', 'Grouped into 7 topics', 'One action', 'One email, Monday'];
const steps = [...$('steps').children];

function renderHow(p) {
  const { W, H, cw, ch, groups, slots, targets } = geo;
  const t1 = ease(clamp((p - .16) / .2));
  const t2 = ease(clamp((p - .52) / .2));
  const t3 = ease(clamp((p - .8) / .12));

  chips.forEach((c) => {
    const from = { x: c.rx * (W - cw), y: c.ry * (H - ch) };
    const mid = slots[c.topic][c.n];
    const to = targets[c.topic];
    const x = lerp(lerp(from.x, mid.x, t1), to.x, t2);
    const y = lerp(lerp(from.y, mid.y, t1), to.y, t2);
    const sx = lerp(1, to.w / cw, t2), sy = lerp(1, to.h / ch, t2);
    c.el.style.transform = `translate(${x}px,${y}px) rotate(${c.tilt * (1 - t1)}deg) scale(${sx},${sy})`;
  });
  field.style.setProperty('--txt', clamp(1 - t2 * 3));
  field.style.setProperty('--solid', clamp(t2 * 2));
  field.classList.toggle('flat', t2 > .4);
  labels.forEach((l, i) => {
    l.style.transform = `translate(${groups[i].x}px,${groups[i].y}px)`;
    l.style.opacity = clamp(t1 * 2 - 1) * clamp(1 - t2 * 3);
  });
  mail.style.opacity = clamp(t2 * 1.6 - .3);
  $('mail-action').style.opacity = clamp((p - .64) / .1);
  $('mail-head').style.opacity = t3;

  const step = p < .24 ? 0 : p < .55 ? 1 : p < .78 ? 2 : 3;
  steps.forEach((li, i) => li.classList.toggle('on', i === step));
  $('counter').textContent = CAPTIONS[step];
}

/* ── Statement lights up word by word ── */
const statement = $('statement');
statement.innerHTML = statement.textContent.trim().split(/\s+/).map((w) => `<span>${w}</span>`).join(' ');
const words = [...statement.children];

/* ── One scroll loop for everything ── */
const nav = $('nav');
const issue = $('issue');
const how = $('how');

function onScroll() {
  const vh = innerHeight;
  nav.classList.toggle('solid', scrollY > 16);

  const h = reduced ? 1 : ease(clamp(scrollY / (vh * .55)));
  const flat = innerWidth <= 960;
  issue.style.transform = flat ? 'none'
    : `rotateY(${lerp(-13, 0, h)}deg) rotateX(${lerp(5, 0, h)}deg) scale(${lerp(1, 1.06, h)}) translateY(${h * 24}px)`;

  const r = how.getBoundingClientRect();
  renderHow(reduced ? 1 : clamp(-r.top / Math.max(1, r.height - vh)));

  const s = statement.getBoundingClientRect();
  const lit = Math.round(clamp((vh * .85 - s.top) / (s.height + vh * .3)) * words.length);
  words.forEach((w, i) => w.classList.toggle('lit', i < lit));
}

let queued = false;
const schedule = () => {
  if (queued) return;
  queued = true;
  requestAnimationFrame(() => { queued = false; onScroll(); });
};
const relayout = () => { measure(); onScroll(); };
addEventListener('scroll', schedule, { passive: true });
addEventListener('resize', relayout);
addEventListener('load', relayout);
relayout();

/* ── Seizure dots: 15 × 11 = 165, of which 56 were never reported ── */
const pick = seeded(165);
const order = Array.from({ length: 165 }, (_, i) => [pick(), i]).sort((a, b) => a[0] - b[0]).map(([, i]) => i);
const missed = new Map(order.slice(0, 56).map((i, n) => [i, n]));
$('seizures').innerHTML = Array.from({ length: 165 }, (_, i) =>
  (missed.has(i) ? `<i class="miss" style="--d:${600 + missed.get(i) * 18}ms"></i>` : '<i></i>')).join('');

/* ── Reveal on view + number count-up ── */
function countUp(el) {
  const target = Number(el.dataset.count);
  const start = performance.now();
  const tick = (now) => {
    const t = clamp((now - start) / 1200);
    el.textContent = (target * (1 - Math.pow(1 - t, 3))).toFixed(1);
    if (t < 1) requestAnimationFrame(tick);
  };
  if (!reduced) requestAnimationFrame(tick);
}
const seen = new IntersectionObserver((entries) => entries.forEach((e) => {
  if (!e.isIntersecting) return;
  e.target.classList.add('seen');
  e.target.querySelectorAll('[data-count]').forEach(countUp);
  seen.unobserve(e.target);
}), { threshold: .2 });
document.querySelectorAll('.reveal').forEach((el) => seen.observe(el));

/* ── Spotlight that follows the pointer on topic cards ── */
document.querySelectorAll('.cell').forEach((cell) => cell.addEventListener('pointermove', (e) => {
  const r = cell.getBoundingClientRect();
  cell.style.setProperty('--mx', `${e.clientX - r.left}px`);
  cell.style.setProperty('--my', `${e.clientY - r.top}px`);
}));

/* ── Subscribe (same API call as the live page) ── */
async function handleSubscribe(email, button, note) {
  const original = button.textContent;
  const fail = (message) => {
    note.textContent = message;
    note.className = 'note err';
    button.disabled = false;
    button.textContent = original;
  };
  button.disabled = true;
  button.textContent = 'Subscribing…';
  const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'Europe/Rome';

  try {
    const r = await fetch('/api/subscribe', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email, timezone }),
    });
    const data = await r.json();
    if (!r.ok) return fail(data.error || 'Something went wrong. Please try again.');
    if (data.preferences_url) { window.location.href = data.preferences_url; return; }
    note.textContent = '✓ Check your inbox to confirm your subscription.';
    note.className = 'note ok';
    button.closest('form').style.display = 'none';
  } catch (err) {
    console.error('subscribe failed', err);
    fail('Network error. Please try again.');
  }
}
document.querySelectorAll('form.signup').forEach((form) => form.addEventListener('submit', (e) => {
  e.preventDefault();
  handleSubscribe(form.querySelector('input').value, form.querySelector('button'), $(form.dataset.note));
}));
