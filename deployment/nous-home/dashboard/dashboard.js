'use strict';

const REFRESH_MS = 30_000;
const TICK_MS = 10_000;
const TIMEOUT_MS = 8_000;
const STALE_SECONDS = 300;
const BACKUP_OVERDUE_SECONDS = 30 * 3600; // nightly, plus time to wait and finish
const DEPLOY_MIN_FREE_BYTES = 15 * 1024 ** 3; // NOUS_DEPLOY_MIN_FREE_MB default
const EVENTS_SHOWN = 10;
const COMMIT_URL = 'https://github.com/goodwiins/NOUS-Research-Assistant/commit/';

const SERVICES = {
  backend: ['Backend', 'API'],
  'celery-worker': ['Celery worker', 'Background jobs'],
  'celery-beat': ['Celery beat', 'Scheduled jobs'],
  postgres: ['PostgreSQL', 'Primary database'],
  redis: ['Redis', 'Cache and job queue'],
  neo4j: ['Neo4j', 'Knowledge graph'],
  minio: ['MinIO', 'Object storage'],
};

const FILTERS = {
  all: () => true,
  deployments: (event) => ['deploy', 'rollback'].includes(event.kind),
  repairs: (event) => ['restart', 'recreate', 'recovered'].includes(event.kind),
  checks: (event) => event.kind === 'check',
};

const EMPTY = {
  all: 'No activity in the retained log.',
  deployments: 'No deployments in the retained log.',
  repairs: 'No repairs in the retained log.',
  checks: 'No check interruptions in the retained log.',
};

const state = {
  data: null,
  receivedAt: 0, // Date.now(), so time spent asleep counts as age
  error: null,
  filter: 'all',
  showAll: false,
};

const $ = (id) => document.getElementById(id);
const rows = new Map();
const signatures = new Map();

// DOM helpers. Server data only ever reaches the page as text.

function el(tag, className, ...children) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  node.append(...children.filter((child) => child !== null && child !== undefined));
  return node;
}

function icon(name, className = '') {
  const namespace = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(namespace, 'svg');
  svg.setAttribute('aria-hidden', 'true');
  svg.append(document.createElementNS(namespace, 'use'));
  setIcon(svg, name, className);
  return svg;
}

function setIcon(svg, name, className = '') {
  svg.setAttribute('class', `icon ${className}`.trim());
  svg.firstElementChild.setAttribute('href', `#icon-${name}`);
}

// Writing only on change keeps live regions quiet and selections intact.
function setText(node, text) {
  if (node.textContent !== text) node.textContent = text;
  if (node.classList.contains('verdict-detail')) node.hidden = !text;
}

// Rebuild a container only when its inputs change, and keep keyboard focus.
function rebuild(container, signature, build) {
  const next = JSON.stringify(signature);
  if (signatures.get(container) === next) return;
  signatures.set(container, next);
  const focusKey = container.contains(document.activeElement)
    ? document.activeElement.dataset.key
    : null;
  container.replaceChildren(...build());
  if (focusKey) {
    [...container.querySelectorAll('[data-key]')]
      .find((node) => node.dataset.key === focusKey)
      ?.focus({ preventScroll: true });
  }
}

// Formatting

const isNumber = (value) => typeof value === 'number' && Number.isFinite(value);
const timeFormat = new Intl.DateTimeFormat(undefined, { hour: '2-digit', minute: '2-digit' });
const dayFormat = new Intl.DateTimeFormat(undefined, { weekday: 'long', day: 'numeric', month: 'long' });
const shortDayFormat = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short' });
const fullFormat = new Intl.DateTimeFormat(undefined, { dateStyle: 'full', timeStyle: 'long' });
const listFormat = new Intl.ListFormat('en', { type: 'conjunction' });

const date = (seconds) => new Date(seconds * 1000);
const clock = (seconds) => timeFormat.format(date(seconds));
const count = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
const gigabytes = (bytes, unit) => (bytes / unit).toFixed(bytes / unit < 100 ? 1 : 0);

function serverNow() {
  return state.data
    ? state.data.now + Math.max(0, (Date.now() - state.receivedAt) / 1000)
    : Date.now() / 1000;
}

function ago(seconds) {
  const age = Math.max(0, serverNow() - seconds);
  if (age < 60) return 'less than a minute ago';
  if (age < 3600) return `${count(Math.floor(age / 60), 'minute')} ago`;
  if (age < 86400) return `${count(Math.floor(age / 3600), 'hour')} ago`;
  return `${count(Math.floor(age / 86400), 'day')} ago`;
}

function duration(seconds) {
  const total = Math.max(0, Math.round(seconds));
  if (total < 60) return `${total} s`;
  if (total < 3600) return `${Math.floor(total / 60)} min ${total % 60} s`;
  return `${Math.floor(total / 3600)} h ${Math.floor((total % 3600) / 60)} min`;
}

function dayName(seconds) {
  const today = date(serverNow());
  const yesterday = new Date(today);
  yesterday.setDate(today.getDate() - 1);
  const day = date(seconds).toDateString();
  if (day === today.toDateString()) return 'Today';
  if (day === yesterday.toDateString()) return 'Yesterday';
  return dayFormat.format(date(seconds));
}

function moment(seconds) {
  const sameDay = date(seconds).toDateString() === date(serverNow()).toDateString();
  return sameDay ? clock(seconds) : `${shortDayFormat.format(date(seconds))}, ${clock(seconds)}`;
}

function timeNode(seconds, text) {
  const node = el('time', '', text);
  node.dateTime = date(seconds).toISOString();
  node.title = fullFormat.format(date(seconds));
  return node;
}

function commitNode(sha, key) {
  if (typeof sha !== 'string' || !/^[0-9a-f]{7,40}$/.test(sha)) return null;
  const link = el('a', 'commit', sha.slice(0, 12));
  link.href = COMMIT_URL + sha;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  link.setAttribute('aria-label', `${sha.slice(0, 12)}, open commit on GitHub`);
  link.dataset.key = key;
  return link;
}

const label = (name) => SERVICES[name]?.[0] ?? 'Unknown service';

// Status

// What the readings are worth right now. Anything but "ok" makes them last known.
function trust() {
  if (!state.data) return state.error ? 'unreachable' : 'loading';
  if (state.error) return 'disconnected';
  const { check, checked_at: checkedAt } = state.data;
  if (check !== 'ok') {
    return ['stale', 'failed', 'paused', 'maintenance'].includes(check) ? check : 'unknown';
  }
  if (!isNumber(checkedAt)) return 'unknown';
  return serverNow() - checkedAt > STALE_SECONDS ? 'stale' : 'ok';
}

function serviceList() {
  const found = new Map((state.data?.services ?? []).map((service) => [service.name, service]));
  return Object.keys(SERVICES).map(
    (name) =>
      found.get(name) ?? { name, healthy: null, attempts: null, last_attempt: null, outcome: null },
  );
}

const UNTRUSTED = {
  loading: ['unknown', 'tone-quiet', 'Reading the latest check', ''],
  unreachable: ['unknown', 'tone-warn', 'The dashboard could not load', 'No readings have arrived yet.'],
  disconnected: ['unknown', 'tone-warn', 'The dashboard could not refresh', 'Everything below is last known.'],
  stale: ['clock', 'tone-warn', 'The last health check is out of date', 'Service states below are last known.'],
  failed: ['alert', 'tone-error', 'The latest health check failed', 'Service states below are last known.'],
  paused: ['pause', 'tone-warn', 'Automatic checks are paused', 'Service states below are last known.'],
  maintenance: ['pause', 'tone-warn', 'Maintenance is under way', 'Service states below are last known.'],
  unknown: ['unknown', 'tone-warn', 'Current health is unknown', 'There is no usable health check to report.'],
};

function verdict(level, services) {
  const down = services.filter((service) => service.healthy === false);
  const missing = services.filter((service) => service.healthy === null);
  const names = (list) => listFormat.format(list.map((service) => label(service.name)));

  if (level !== 'ok') {
    const [glyph, tone, title, detail] = UNTRUSTED[level];
    const lines = [state.error, detail];
    if (down.length) lines.push(`${names(down)} ${down.length === 1 ? 'was' : 'were'} not healthy when last seen.`);
    return { glyph, tone, title, detail: lines.filter(Boolean).join(' ') };
  }

  const lines = [];
  const requested = down.filter((service) => service.outcome === 'requested');
  const failed = down.filter((service) => service.outcome === 'failed');
  if (requested.length) lines.push(`Repair requested for ${names(requested)}. Recovery is not confirmed.`);
  if (failed.length) lines.push(`The last repair of ${names(failed)} failed.`);
  if (down.length && missing.length) lines.push(`${names(missing)} ${missing.length === 1 ? 'has' : 'have'} no reading.`);
  if (state.data.deploy?.ok === false) lines.push('The latest deployment did not succeed.');
  const detail = lines.join(' ');

  if (down.length) {
    const title = down.length > 2
      ? `${down.length} services need attention`
      : `${names(down)} ${down.length === 1 ? 'needs' : 'need'} attention`;
    return { glyph: 'alert', tone: 'tone-error', title, detail };
  }
  if (missing.length) {
    const title = missing.length > 2
      ? `${missing.length} services have no reading`
      : `${names(missing)} ${missing.length === 1 ? 'has' : 'have'} no reading`;
    return { glyph: 'unknown', tone: 'tone-warn', title, detail };
  }
  return { glyph: 'ok', tone: 'tone-ok', title: 'All services are up', detail };
}

function renderVerdict(level, services) {
  const { glyph, tone, title, detail } = verdict(level, services);
  setIcon($('verdict-icon'), glyph, tone);
  setText($('verdict'), title);
  setText($('verdict-detail'), detail);
  document.title = level === 'loading' ? 'NOUS Mac mini' : `${title} · NOUS Mac mini`;

  const parts = [];
  if (state.data) {
    const checkedAt = state.data.checked_at;
    parts.push(
      isNumber(checkedAt)
        ? `Last check ${ago(checkedAt)} at ${moment(checkedAt)}.`
        : 'No completed check is recorded.',
    );
  }
  if (state.error) parts.push('Trying again every 30 seconds.');
  setText($('verdict-age'), parts.join(' '));
}

// Services

function serviceStatus(service, level) {
  if (service.healthy === null) return ['unknown', 'tone-quiet', level === 'loading' ? 'Waiting' : 'No reading'];
  const good = service.name === 'celery-beat' ? 'running' : 'healthy';
  const word = service.healthy ? good : `not ${good}`;
  if (level !== 'ok') return ['clock', service.healthy ? 'tone-quiet' : 'tone-warn', `Last seen ${word}`];
  return service.healthy
    ? ['ok', 'tone-ok', word[0].toUpperCase() + word.slice(1)]
    : ['alert', 'tone-error', word[0].toUpperCase() + word.slice(1)];
}

const OUTCOMES = {
  requested: 'Requested, recovery not confirmed',
  failed: 'The repair request failed',
  confirmed: 'Confirmed healthy afterwards',
  unknown: 'Result not in the retained log',
};

function serviceSummary(service) {
  if (service.healthy === false && service.outcome === 'requested') return 'Repair requested, not confirmed';
  if (service.healthy === false && service.outcome === 'failed') return 'Last repair failed';
  return SERVICES[service.name][1];
}

function serviceExplanation(service, level) {
  if (service.healthy === null) return 'No health reading is available for this service.';
  if (level !== 'ok') return 'This is the last recorded state. The service may have changed since.';
  if (service.name === 'celery-beat') {
    return service.healthy
      ? 'The container is running. This service has no health probe, so running is all that is known.'
      : 'The container was not running at the last check.';
  }
  return service.healthy
    ? 'Docker reported this service running, with no failing health probe.'
    : 'The container was missing, stopped, starting or unhealthy at the last check.';
}

function evidence(service, level) {
  const list = el('dl');
  const add = (term, value) => list.append(el('dt', '', term), el('dd', '', value));
  const checkedAt = state.data?.checked_at;
  add('Last check', isNumber(checkedAt) ? timeNode(checkedAt, moment(checkedAt)) : 'Not recorded');
  add('Repair attempts', isNumber(service.attempts) ? `${service.attempts} recorded` : 'Not recorded');
  if (isNumber(service.last_attempt)) {
    add('Last attempt', timeNode(service.last_attempt, `${moment(service.last_attempt)}, ${ago(service.last_attempt)}`));
    add('Outcome', OUTCOMES[service.outcome] ?? 'Not recorded');
  }
  const latest = (state.data?.events ?? []).find((event) => event.service === service.name);
  if (latest) add('Latest log entry', `${describe(latest).text}, ${moment(latest.at)}`);
  return [el('p', '', serviceExplanation(service, level)), list];
}

function createRow(name) {
  const row = {
    icon: icon('unknown'),
    sub: el('span', 'service-sub'),
    status: el('span', 'service-status'),
    evidence: el('div', 'evidence'),
  };
  row.summary = el(
    'summary',
    '',
    row.icon,
    el('span', '', el('span', 'service-name', label(name)), row.sub),
    row.status,
    icon('chevron', 'chevron'),
  );
  row.node = el('details', 'service', row.summary, row.evidence);
  return row;
}

function renderServices(level, services) {
  const container = $('services');
  for (const service of services) {
    if (!rows.has(service.name)) rows.set(service.name, createRow(service.name));
    const row = rows.get(service.name);
    const [glyph, tone, text] = serviceStatus(service, level);
    setIcon(row.icon, glyph, tone);
    setText(row.sub, serviceSummary(service));
    setText(row.status, text);
    row.status.className = `service-status ${tone}`;
    const next = evidence(service, level);
    rebuild(row.evidence, next.map((node) => node.textContent), () => next);
  }

  // Problems first, then missing readings. Moving a node drops focus, so restore it.
  const rank = (service) => (service.healthy === false ? 0 : service.healthy === null ? 1 : 2);
  const order = [...services].sort((a, b) => rank(a) - rank(b)).map((service) => rows.get(service.name).node);
  if (order.some((node, index) => container.children[index] !== node)) {
    const focused = container.contains(document.activeElement) ? document.activeElement : null;
    container.replaceChildren(...order);
    focused?.focus({ preventScroll: true });
  }
  setText($('services-note'), level === 'ok' || level === 'loading' ? '' : 'Last known states');
}

// Activity

const ROLLBACKS = {
  restored: 'The previous release was restored',
  health_only: 'Rollback is healthy, but its commit is unknown',
  failed: 'The automatic rollback also failed',
};

function describe(event) {
  const name = label(event.service);
  const good = { glyph: 'ok', tone: 'tone-ok' };
  const bad = { glyph: 'alert', tone: 'tone-error' };
  const time = isNumber(event.duration) ? `Took ${duration(event.duration)}` : '';

  switch (event.kind) {
    case 'deploy': {
      const ok = event.result === 'success';
      return {
        ...(ok ? good : bad),
        text: ok ? 'Deployment succeeded' : 'Deployment failed',
        detail: [ROLLBACKS[event.rollback], time].filter(Boolean).join('. '),
      };
    }
    case 'rollback': {
      const ok = event.result === 'success';
      return { ...(ok ? good : bad), text: ok ? 'Manual rollback succeeded' : 'Manual rollback failed', detail: time };
    }
    case 'restart':
    case 'recreate': {
      const verb = event.kind === 'restart' ? 'restart' : 'recreation';
      if (event.result === 'failed') return { ...bad, text: `${name} ${verb} failed`, detail: '' };
      const confirmed = isNumber(event.confirmed_at);
      return {
        glyph: confirmed ? 'ok' : 'pending',
        tone: confirmed ? 'tone-quiet' : 'tone-warn',
        text: `${name} ${verb} requested`,
        detail: confirmed
          ? `Confirmed healthy at ${moment(event.confirmed_at)}`
          : 'No recovery confirmed in the log',
      };
    }
    case 'recovered':
      return { ...good, text: `${name} confirmed healthy`, detail: '' };
    case 'check':
      return event.result === 'resumed'
        ? { ...good, text: 'Health checks resumed', detail: '' }
        : { ...bad, text: 'Health check could not finish', detail: '' };
    default:
      return { glyph: 'unknown', tone: 'tone-quiet', text: 'Unrecognised log entry', detail: '' };
  }
}

function eventNode(event) {
  const { glyph, tone, text, detail } = describe(event);
  const commit = commitNode(event.sha, `${event.kind}-${event.at}-${event.sha}`);
  const body = el('div', '', el('p', '', text));
  if (commit || detail) {
    body.append(el('p', 'event-detail', commit, commit && detail ? '. ' : null, detail || null));
  }
  return el('li', 'event', icon(glyph, tone), body, timeNode(event.at, clock(event.at)));
}

function renderEvents(level) {
  const known = (state.data?.events ?? []).filter((event) => isNumber(event.at));
  const matching = known.filter(FILTERS[state.filter]);
  const shown = state.showAll ? matching : matching.slice(0, EVENTS_SHOWN);
  const available = state.data?.history_available === true;

  let notice = '';
  if (level === 'unreachable') notice = 'Activity has not loaded.';
  else if (state.data && !available) notice = 'The activity log could not be read. Recent events may be missing.';
  else if (state.data && !matching.length) notice = EMPTY[state.filter];
  setText($('activity-notice'), notice);
  $('activity-notice').hidden = !notice;

  setText(
    $('activity-count'),
    !matching.length
      ? ''
      : shown.length < matching.length
        ? `Latest ${shown.length} of ${matching.length}`
        : count(matching.length, 'entry', 'entries'),
  );

  rebuild($('events'), [shown, state.data ? dayName(serverNow()) + date(serverNow()).toDateString() : ''], () => {
    const groups = [];
    let current = null;
    for (const event of shown) {
      const day = dayName(event.at);
      if (current?.day !== day) {
        current = { day, list: el('ol') };
        groups.push(el('h3', 'day', day), current.list);
      }
      current.list.append(eventNode(event));
    }
    return groups;
  });

  const timed = matching.filter((event) => event.kind === 'deploy' && isNumber(event.duration)).slice(0, 6);
  const chart = $('durations');
  chart.hidden = timed.length < 2;
  rebuild(chart, timed, () => {
    if (chart.hidden) return [];
    const max = Math.max(1, ...timed.map((event) => event.duration));
    const list = el('ol');
    for (const event of timed) {
      const bar = el('meter');
      bar.max = max;
      bar.value = event.duration;
      bar.setAttribute('aria-hidden', 'true');
      list.append(el('li', '', commitNode(event.sha, 'duration-' + event.at), bar, duration(event.duration)));
    }
    return [el('h3', '', 'Deployment times'), list];
  });
  const more = $('more');
  more.hidden = matching.length <= EVENTS_SHOWN;
  more.setAttribute('aria-expanded', String(state.showAll));
  setText(more, state.showAll ? 'Show fewer' : `Show all ${matching.length}`);
}

// Facts

// Each fact is [term, value, note, tone, meter]. A value may be a node.
function renderFacts(id, facts) {
  const signature = facts.map(([term, value, ...rest]) => [term, value?.textContent ?? value, value?.href, ...rest]);
  rebuild($(id), signature, () =>
    facts.flatMap(([term, value, note, tone, reading]) => {
      const detail = el('dd', '', value);
      if (isNumber(reading)) {
        const meter = el('meter');
        meter.max = 100;
        meter.value = reading;
        meter.setAttribute('aria-label', `${term} in use`);
        detail.append(meter);
      }
      if (note) detail.append(el('span', `fact-note ${tone ?? ''}`.trim(), note));
      return [el('dt', '', term), detail];
    }),
  );
}

function when(term, seconds, missing = 'None recorded') {
  return isNumber(seconds) ? [term, timeNode(seconds, moment(seconds)), ago(seconds)] : [term, missing];
}

function renderRelease({ sha, deploy }) {
  const facts = [['Current commit', commitNode(sha, 'release') ?? 'Not recorded']];
  const attempt = when('Last deployment', deploy?.last_at);
  if (deploy?.ok === false) attempt.splice(2, 2, `Failed ${attempt[2] ?? ''}`.trim(), 'tone-error');
  else if (deploy?.ok === true && attempt[2]) attempt[2] = `Succeeded ${attempt[2]}`;
  facts.push(attempt);
  facts.push(['Duration', isNumber(deploy?.duration) ? duration(deploy.duration) : 'Not recorded']);
  facts.push([
    'Recorded attempts',
    isNumber(deploy?.success) && isNumber(deploy?.failure)
      ? `${deploy.success} succeeded, ${deploy.failure} failed`
      : 'Not recorded',
  ]);
  renderFacts('release', facts);
}

function renderBackup({ backup }) {
  const local = when('Latest full', backup?.local);
  if (isNumber(backup?.local) && serverNow() - backup.local > BACKUP_OVERDUE_SECONDS) {
    local.splice(2, 2, `Overdue, ${ago(backup.local)}`, 'tone-warn');
  }
  const facts = [local, when('Latest off-site', backup?.offsite)];
  if (isNumber(backup?.incomplete)) {
    const incomplete = when('Latest incomplete', backup.incomplete);
    if (backup.incomplete > (backup.local ?? 0)) incomplete.splice(2, 2, 'Newer than the last full backup', 'tone-warn');
    facts.push(incomplete);
  }
  const restore = when('Restore check', backup?.restore_at);
  if (backup?.restore_ok === true) restore.splice(2, 2, `Passed ${restore[2] ?? ''}`.trim());
  else if (backup?.restore_ok === false) restore.splice(2, 2, `Failed ${restore[2] ?? ''}`.trim(), 'tone-error');
  else if (restore[2]) restore[2] = `Result unknown, ${restore[2]}`;
  facts.push(restore);
  renderFacts('backup', facts);
}

function usage(term, used, total, unit) {
  if (!isNumber(used) || !isNumber(total) || total <= 0) return [term, 'No reading'];
  const percent = (used / total) * 100;
  return [term, `${gigabytes(used, unit)} of ${gigabytes(total, unit)} GB`, `${Math.round(percent)}% used`, '', percent];
}

function renderHost({ host, now }) {
  const cpu = isNumber(host?.cpu)
    ? ['Processor', `${Math.round(host.cpu)}%`, '', '', host.cpu]
    : ['Processor', 'No reading'];
  const disk = usage('Disk', host?.disk_used, host?.disk_total, 1e9);
  if (isNumber(disk[4])) {
    const free = host.disk_total - host.disk_used;
    disk[2] = `${gigabytes(free, 1e9)} GB free`;
    if (free < DEPLOY_MIN_FREE_BYTES) {
      disk[2] += ', low for a deployment';
      disk[3] = 'tone-warn';
    }
  }
  renderFacts('host', [
    cpu,
    usage('Memory', host?.memory_used, host?.memory_total, 1024 ** 3),
    disk,
    ['Page data from', timeNode(now, moment(now))],
  ]);
}

function render() {
  const level = trust();
  const services = serviceList();
  renderVerdict(level, services);
  renderServices(level, services);
  renderEvents(level);
  if (state.data) {
    renderRelease(state.data);
    renderBackup(state.data);
    renderHost(state.data);
  } else {
    const text = level === 'loading' ? 'Waiting' : 'No reading';
    for (const id of ['release', 'backup', 'host']) renderFacts(id, [['Status', text]]);
  }
}

// Refresh

let inFlight = null;
let timer = 0;

async function load() {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), TIMEOUT_MS);
  try {
    const response = await fetch('/api/status', {
      cache: 'no-store',
      headers: { Accept: 'application/json' },
      signal: controller.signal,
    });
    if (!response.ok) throw new Error(`The server answered with status ${response.status}.`);
    const data = await response.json().catch((error) => {
      if (controller.signal.aborted) throw error;
      throw new Error('The server sent a reply this page cannot read.');
    });
    if (!isNumber(data?.now) || !Array.isArray(data.services) || !Array.isArray(data.events)) {
      throw new Error('The server sent a reply this page cannot read.');
    }
    state.data = data;
    state.receivedAt = Date.now();
    state.error = null;
  } catch (error) {
    if (controller.signal.aborted) state.error = 'The server took too long to answer.';
    else state.error = error instanceof TypeError ? 'The server did not respond.' : error.message;
  } finally {
    clearTimeout(timeout);
  }
}

function refresh() {
  if (inFlight) return inFlight;
  clearTimeout(timer);
  inFlight = load().then(() => {
    inFlight = null;
    render();
    if (!document.hidden) timer = setTimeout(refresh, REFRESH_MS);
  });
  return inFlight;
}

async function manualRefresh() {
  const button = $('refresh');
  if (button.getAttribute('aria-disabled') === 'true') return;
  // aria-disabled, unlike disabled, leaves keyboard focus on the button.
  button.setAttribute('aria-disabled', 'true');
  setText($('refresh-label'), 'Refreshing');
  setText($('announcer'), '');
  await refresh();
  button.removeAttribute('aria-disabled');
  setText($('refresh-label'), 'Refresh');
  setText($('announcer'), state.error ? 'Refresh failed' : 'Readings refreshed');
}

$('refresh').addEventListener('click', manualRefresh);

$('filters').addEventListener('change', (event) => {
  state.filter = event.target.value;
  state.showAll = false;
  renderEvents(trust());
});

$('more').addEventListener('click', () => {
  state.showAll = !state.showAll;
  renderEvents(trust());
});

document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    clearTimeout(timer);
    return;
  }
  render(); // age the readings before the new ones arrive
  refresh();
});

// Browsers may restore a chosen radio on reload.
state.filter = document.querySelector('#filters input:checked')?.value ?? 'all';
setText($('timezone'), `Times are in ${Intl.DateTimeFormat().resolvedOptions().timeZone}.`);
render();
refresh();
setInterval(() => {
  if (!document.hidden) render();
}, TICK_MS);
