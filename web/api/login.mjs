// POST /api/login  {password} -> sets a signed httpOnly session cookie.
// Rate-limited per IP and globally over an append-only failure log (one
// blob per failure — concurrent attempts cannot reset each other's counts).
// Policy lives in _auth.mjs LIMITS.

import {
  SESSION_COOKIE,
  SESSION_TTL_MS,
  evaluateAttempts,
  hashIp,
  signSession,
  verifyPassword,
} from './_auth.mjs';
import { clientIp, guard, methodNotAllowed, requireEnv } from './_http.mjs';
import { clearFailedAttempts, listFailedAttempts, recordFailedAttempt } from './_store.mjs';

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function handler(req, res) {
  if (req.method !== 'POST') return methodNotAllowed(res, 'POST');

  const secret = requireEnv('SESSION_SECRET');
  const passwordHash = requireEnv('SITE_PASSWORD_HASH');
  const ipHash = hashIp(clientIp(req), secret);
  const now = Date.now();

  const attempts = await listFailedAttempts(now);
  const gate = evaluateAttempts(attempts, ipHash, now);
  if (!gate.allowed) {
    res.setHeader('Retry-After', String(gate.retryAfterSec));
    return res.status(429).json({
      error: 'too many attempts — try again later',
      retryAfterSec: gate.retryAfterSec,
    });
  }

  // Fixed delay on every attempt: keeps guessing slow inside the allowed
  // window and masks timing differences.
  await sleep(300);

  const password = typeof req.body?.password === 'string' ? req.body.password : ''; // pragma: allowlist secret
  if (!verifyPassword(password, passwordHash)) {
    await recordFailedAttempt(ipHash, Date.now());
    return res.status(401).json({ error: 'incorrect password' });
  }

  await clearFailedAttempts(ipHash);
  const expiresAt = Date.now() + SESSION_TTL_MS;
  const token = signSession(expiresAt, secret);
  res.setHeader(
    'Set-Cookie',
    `${SESSION_COOKIE}=${token}; HttpOnly; Secure; SameSite=Lax; Path=/; ` +
      `Max-Age=${Math.floor(SESSION_TTL_MS / 1000)}`
  );
  return res.status(200).json({ ok: true });
}

export default guard(handler);
