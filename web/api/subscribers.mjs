// GET /api/subscribers  (Bearer UPLOAD_TOKEN) -> {emails: [...]}
// DELETE /api/subscribers {email}  (Bearer UPLOAD_TOKEN) -> remove one.
// Machine-only: the local pipeline pulls the list right before sending the
// morning email. The browser never sees other readers' addresses.

import { isValidEmail } from './_auth.mjs';
import { guard, hasUploadToken, methodNotAllowed } from './_http.mjs';
import { readJson, writeJson } from './_store.mjs';

const SUBSCRIBERS_PATH = 'state/subscribers.json';

async function handler(req, res) {
  if (!hasUploadToken(req)) return res.status(401).json({ error: 'bad token' });

  const data = await readJson(SUBSCRIBERS_PATH, { emails: [] });
  const emails = Array.isArray(data.emails) ? data.emails : [];

  if (req.method === 'GET') {
    return res.status(200).json({ emails });
  }
  if (req.method === 'DELETE') {
    const email = String(req.body?.email || '').trim().toLowerCase();
    if (!isValidEmail(email)) return res.status(400).json({ error: 'invalid email' });
    await writeJson(SUBSCRIBERS_PATH, { emails: emails.filter((e) => e !== email) });
    return res.status(200).json({ ok: true });
  }
  return methodNotAllowed(res, 'GET, DELETE');
}

export default guard(handler);
