// POST /api/logout -> clears the session cookie.

import { SESSION_COOKIE } from './_auth.mjs';
import { guard, methodNotAllowed } from './_http.mjs';

async function handler(req, res) {
  if (req.method !== 'POST') return methodNotAllowed(res, 'POST');
  res.setHeader(
    'Set-Cookie',
    `${SESSION_COOKIE}=; HttpOnly; Secure; SameSite=Lax; Path=/; Max-Age=0`
  );
  res.status(200).json({ ok: true });
}

export default guard(handler);
