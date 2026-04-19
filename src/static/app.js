// Polls /api/status every second, posts crawl-control actions, and runs
// search queries. No build step, no framework.

async function api(path, opts) {
  const res = await fetch(path, opts || {});
  if (!res.ok) throw new Error('HTTP ' + res.status);
  return res.json();
}

function setText(id, v) {
  const el = document.getElementById(id);
  if (el) el.textContent = v;
}

async function refresh() {
  try {
    const s = await api('/api/status');
    setText('pages', s.pages_crawled);
    setText('queue', `${s.queue_depth}/${s.queue_capacity}`);
    setText('inflight', s.inflight);
    setText('ratewait', `${s.rate_limit_last_wait_s} s`);
    setText('pending', (s.frontier && s.frontier.pending) || 0);
    setText('errors', s.fetch_errors);
    setText('last-url', s.last_url || '—');

    let badge = 'idle';
    if (s.running) badge = s.paused ? 'paused' : 'running';
    else if (s.overall_status === 'done') badge = 'done';
    const b = document.getElementById('status-badge');
    b.textContent = badge;
    b.className = 'badge ' + badge;

    const bp = document.getElementById('back-pressure');
    if (s.queue_full) {
      bp.textContent = 'Back-pressure: queue is FULL — fetchers are blocking the loader';
      bp.className = 'bp full';
    } else if (s.rate_limit_last_wait_s > 0.1) {
      bp.textContent = `Back-pressure: rate-limited (last wait ${s.rate_limit_last_wait_s} s)`;
      bp.className = 'bp warn';
    } else {
      bp.textContent = 'Back-pressure: ok';
      bp.className = 'bp ok';
    }
  } catch (e) {
    // ignore transient errors during shutdown
  }
}

document.getElementById('crawl-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const origin = document.getElementById('origin').value.trim();
  const k = parseInt(document.getElementById('depth').value, 10) || 0;
  if (!origin) return;
  await api('/api/start', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ origin, k }),
  });
  refresh();
});

document.getElementById('pause-btn').onclick = async () => {
  await api('/api/pause', { method: 'POST' });
  refresh();
};
document.getElementById('resume-btn').onclick = async () => {
  await api('/api/resume', { method: 'POST' });
  refresh();
};
document.getElementById('stop-btn').onclick = async () => {
  await api('/api/stop', { method: 'POST' });
  refresh();
};

document.getElementById('search-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const q = document.getElementById('q').value.trim();
  const ol = document.getElementById('results');
  ol.innerHTML = '';
  if (!q) return;
  let data;
  try {
    data = await api('/api/search?q=' + encodeURIComponent(q));
  } catch (err) {
    const li = document.createElement('li');
    li.textContent = 'Search error: ' + err.message;
    ol.appendChild(li);
    return;
  }
  if (!data.results.length) {
    const li = document.createElement('li');
    li.textContent = 'No matches.';
    ol.appendChild(li);
    return;
  }
  for (const r of data.results) {
    const li = document.createElement('li');
    const a = document.createElement('a');
    a.href = r.url;
    a.textContent = r.url;
    a.target = '_blank';
    a.rel = 'noopener';
    const meta = document.createElement('div');
    meta.className = 'meta';
    meta.textContent = `origin=${r.origin}  depth=${r.depth}`;
    li.appendChild(a);
    li.appendChild(meta);
    ol.appendChild(li);
  }
});

setInterval(refresh, 1000);
refresh();
