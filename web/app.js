// Dimon Brief reader front end. Session state lives in an httpOnly cookie;
// this script only ever sees 401s, never tokens.

const $ = (id) => document.getElementById(id);

const loginView = $('login-view');
const readerView = $('reader-view');
const logoutBtn = $('logout-btn');

function show(view) {
  loginView.classList.toggle('hidden', view !== 'login');
  readerView.classList.toggle('hidden', view !== 'reader');
  logoutBtn.classList.toggle('hidden', view !== 'reader');
}

function prettyDate(iso) {
  const [y, m, d] = iso.split('-').map(Number);
  return new Date(y, m - 1, d).toLocaleDateString('en-US', {
    weekday: 'long', year: 'numeric', month: 'long', day: 'numeric',
  });
}

$('today-date').textContent = new Date().toLocaleDateString('en-US', {
  weekday: 'long', year: 'numeric', month: 'long', day: 'numeric',
});

// ---------- Reader ----------

function resizeFrame() {
  const frame = $('brief-frame');
  try {
    const doc = frame.contentDocument;
    if (doc && doc.body) frame.style.height = `${doc.documentElement.scrollHeight + 40}px`;
  } catch {
    frame.style.height = '80vh';
  }
}

async function loadBrief(date) {
  const status = $('reader-status');
  status.textContent = 'Loading edition…';
  const response = await fetch(`/api/brief?date=${encodeURIComponent(date)}`);
  if (!response.ok) {
    status.textContent = response.status === 404
      ? 'No edition has been published yet.'
      : 'Could not load this edition.';
    return;
  }
  const shownDate = response.headers.get('X-Brief-Date') || date;
  $('brief-date').textContent = prettyDate(shownDate);
  const frame = $('brief-frame');
  frame.onload = resizeFrame;
  frame.srcdoc = await response.text();
  status.textContent = '';
}

async function enterReader() {
  const response = await fetch('/api/briefs');
  if (response.status === 401) {
    show('login');
    return;
  }
  show('reader');
  const { dates = [] } = await response.json().catch(() => ({}));
  const select = $('archive-select');
  select.innerHTML = '';
  for (const date of dates) {
    const option = document.createElement('option');
    option.value = date;
    option.textContent = prettyDate(date);
    select.appendChild(option);
  }
  if (dates.length) {
    await loadBrief(dates[0]);
  } else {
    $('reader-status').textContent = 'No edition has been published yet.';
  }
}

$('archive-select').addEventListener('change', (event) => loadBrief(event.target.value));
window.addEventListener('resize', resizeFrame);

// ---------- Login ----------

$('login-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const errorLine = $('login-error');
  const submit = $('login-submit');
  errorLine.textContent = '';
  submit.disabled = true;
  try {
    const response = await fetch('/api/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password: $('password').value }),
    });
    if (response.ok) {
      $('password').value = '';
      await enterReader();
      return;
    }
    const data = await response.json().catch(() => ({}));
    if (response.status === 429) {
      const minutes = Math.max(1, Math.ceil((data.retryAfterSec || 60) / 60));
      errorLine.textContent = `Too many attempts. Try again in about ${minutes} minute(s).`;
    } else {
      errorLine.textContent = 'Incorrect password.';
    }
  } catch {
    errorLine.textContent = 'Connection problem — try again.';
  } finally {
    submit.disabled = false;
  }
});

// ---------- Subscribe ----------

$('subscribe-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const status = $('subscribe-status');
  status.textContent = 'Signing you up…';
  try {
    const response = await fetch('/api/subscribe', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email: $('subscribe-email').value }),
    });
    const data = await response.json().catch(() => ({}));
    if (response.ok) {
      status.textContent = 'You are on the list — the next edition will arrive by email.';
      $('subscribe-email').value = '';
    } else {
      status.textContent = data.error || 'Could not sign you up.';
    }
  } catch {
    status.textContent = 'Connection problem — try again.';
  }
});

// ---------- Logout ----------

logoutBtn.addEventListener('click', async () => {
  await fetch('/api/logout', { method: 'POST' });
  window.location.reload();
});

enterReader();
