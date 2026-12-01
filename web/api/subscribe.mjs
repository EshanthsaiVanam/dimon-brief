// POST /api/subscribe {email} — reader opt-in to email delivery.
// Requires a logged-in session (only people who know the site password can
// join the list). The local pipeline pulls the list via /api/subscribers.

import { isValidEmail } from './_auth.mjs';
import { guard, hasValidSession, methodNotAllowed, rejectUnauthorized } from './_http.mjs';
import { readJson, writeJson } from './_store.mjs';

const SUBSCRIBERS_PATH = 'state/subscribers.json';
const MAX_SUBSCRIBERS = 200;

async function handler(req, res) {
  if (req.method !== 'POST') return methodNotAllowed(res, 'POST');
  if (!hasValidSession(req)) return rejectUnauthorized(res);

  const raw = req.body?.email;
  if (!isValidEmail(raw)) return res.status(400).json({ error: 'invalid email address' });
  const email = raw.trim().toLowerCase();

  const data = await readJson(SUBSCRIBERS_PATH, { emails: [] });
  const emails = Array.isArray(data.emails) ? data.emails : [];
  // Same response whether or not the address was already on the list — a
  // password-holder cannot probe someone else's subscription status.
  if (!emails.includes(email)) {
    if (emails.length >= MAX_SUBSCRIBERS) {
      return res.status(409).json({ error: 'subscriber list is full' });
    }
    await writeJson(SUBSCRIBERS_PATH, { emails: [...emails, email] });
  }
  res.status(200).json({ ok: true });
}

export default guard(handler);
