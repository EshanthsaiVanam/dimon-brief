// Shared request helpers for the API functions: env access, client IP,
// session-cookie checks, and the machine-to-machine upload token check.

import { timingSafeEqual, createHash } from 'node:crypto';
import { SESSION_COOKIE, verifySession } from './_auth.mjs';

const ENV_MIN_LENGTH = {
  SESSION_SECRET: 32,
  UPLOAD_TOKEN: 32,
  SITE_PASSWORD_HASH: 64,
};

export function requireEnv(name) {
  const value = process.env[name];
  if (!value) throw new Error(`missing required env var: ${name}`);
  const minLength = ENV_MIN_LENGTH[name] || 0;
  if (value.length < minLength) {
    throw new Error(`env var ${name} is too short (needs >= ${minLength} chars)`);
  }
  return value;
}

/** Fail-secure wrapper: config/storage errors become a generic JSON 500. */
export function guard(handler) {
  return async (req, res) => {
    try {
      await handler(req, res);
    } catch (error) {
      console.error('handler error:', error?.message || error);
      if (!res.headersSent) res.status(500).json({ error: 'server error' });
    }
  };
}

export function clientIp(req) {
  // Prefer the header Vercel itself sets for the connecting client. The
  // left-most x-forwarded-for entry can be client-supplied — never trust it.
  const real = req.headers['x-real-ip'];
  if (typeof real === 'string' && real.length) return real.trim();
  const forwarded = req.headers['x-forwarded-for'];
  if (typeof forwarded === 'string' && forwarded.length) {
    const parts = forwarded.split(',');
    return parts[parts.length - 1].trim();
  }
  return req.socket?.remoteAddress || 'unknown';
}

function parseCookies(req) {
  const header = req.headers.cookie || '';
  const out = {};
  for (const part of header.split(';')) {
    const eq = part.indexOf('=');
    if (eq > 0) out[part.slice(0, eq).trim()] = part.slice(eq + 1).trim();
  }
  return out;
}

/** True when the request carries a valid signed session cookie. */
export function hasValidSession(req) {
  const token = parseCookies(req)[SESSION_COOKIE];
  return Boolean(token) && verifySession(token, requireEnv('SESSION_SECRET'));
}

export function rejectUnauthorized(res) {
  res.status(401).json({ error: 'authentication required' });
}

/** Constant-time check of the machine upload token (PC -> site). */
export function hasUploadToken(req) {
  const header = req.headers.authorization || '';
  if (!header.startsWith('Bearer ')) return false;
  const presented = createHash('sha256').update(header.slice(7), 'utf8').digest();
  const expected = createHash('sha256')
    .update(requireEnv('UPLOAD_TOKEN'), 'utf8')
    .digest();
  return timingSafeEqual(presented, expected);
}

export function methodNotAllowed(res, allow) {
  res.setHeader('Allow', allow);
  res.status(405).json({ error: 'method not allowed' });
}
