// Pure auth logic: password verification, signed session cookies, and the
// rate-limit decision function. No storage or network access here so every
// path is unit-testable offline (see test/auth.test.mjs).
//
// Rate-limit design note: failed attempts are stored append-only (one blob
// per failure, written atomically) and evaluated as sliding windows here.
// There is deliberately no read-modify-write counter — Vercel Blob has no
// compare-and-swap, and a counter would be bypassable by concurrent bursts.

import { createHmac, createHash, timingSafeEqual } from 'node:crypto';

export const SESSION_COOKIE = 'dimon_session';
export const SESSION_TTL_MS = 30 * 24 * 60 * 60 * 1000; // 30 days

// Lockout policy (sliding windows over the append-only failure log):
//   per IP:  5 failures in 30 minutes  -> locked until the oldest expires
//   global:  100 failures in 60 minutes -> everyone locked until it drains
// The global window bounds distributed guessing; note it is also a griefing
// vector (documented in web/README.md) — the owner's machine endpoints use
// UPLOAD_TOKEN and are never affected by login lockouts.
export const LIMITS = {
  perIpMaxFails: 5,
  perIpWindowMs: 30 * 60 * 1000,
  globalMaxFails: 100,
  globalWindowMs: 60 * 60 * 1000,
};

// Longest horizon any window needs; older failure records are prunable.
export const FAILURE_RETENTION_MS = Math.max(LIMITS.perIpWindowMs, LIMITS.globalWindowMs);

function safeEqualHex(aHex, bHex) {
  const a = Buffer.from(String(aHex), 'hex');
  const b = Buffer.from(String(bHex), 'hex');
  if (a.length === 0 || a.length !== b.length) return false;
  return timingSafeEqual(a, b);
}

// One secret env var, separate HMAC keys per purpose.
export function deriveKey(secret, purpose) {
  return createHmac('sha256', String(secret)).update(`dimon:${purpose}`).digest();
}

// The site password is never stored: the env var holds sha256(password).
export function verifyPassword(candidate, passwordHashHex) {
  if (typeof candidate !== 'string' || candidate.length === 0) return false;
  if (typeof passwordHashHex !== 'string' || passwordHashHex.length !== 64) return false; // pragma: allowlist secret
  const candidateHash = createHash('sha256').update(candidate, 'utf8').digest('hex');
  return safeEqualHex(candidateHash, passwordHashHex);
}

export function hashIp(ip, secret) {
  // Failure records are keyed by HMAC of the IP so raw addresses are never stored.
  return createHmac('sha256', deriveKey(secret, 'ip-hash'))
    .update(String(ip))
    .digest('hex')
    .slice(0, 24);
}

export function signSession(expiresAtMs, secret) {
  const payload = String(expiresAtMs);
  const sig = createHmac('sha256', deriveKey(secret, 'session')).update(payload).digest('hex');
  return `${payload}.${sig}`;
}

export function verifySession(token, secret, nowMs = Date.now()) {
  if (typeof token !== 'string') return false;
  const dot = token.indexOf('.');
  if (dot <= 0) return false;
  const payload = token.slice(0, dot);
  const sig = token.slice(dot + 1);
  if (!/^\d{1,16}$/.test(payload)) return false;
  const expected = createHmac('sha256', deriveKey(secret, 'session'))
    .update(payload)
    .digest('hex');
  if (!safeEqualHex(sig, expected)) return false;
  return Number(payload) > nowMs;
}

/**
 * Sliding-window verdict over the failure log.
 * attempts: [{ip: <ipHash>, ts: <ms>}] — every recorded failed login.
 * Returns {allowed, retryAfterSec}.
 */
export function evaluateAttempts(attempts, ipHash, nowMs = Date.now()) {
  const all = Array.isArray(attempts) ? attempts : [];

  const globalRecent = all.filter((a) => nowMs - a.ts < LIMITS.globalWindowMs);
  if (globalRecent.length >= LIMITS.globalMaxFails) {
    const oldest = Math.min(...globalRecent.map((a) => a.ts));
    return {
      allowed: false,
      retryAfterSec: Math.max(1, Math.ceil((oldest + LIMITS.globalWindowMs - nowMs) / 1000)),
    };
  }

  const mine = all.filter((a) => a.ip === ipHash && nowMs - a.ts < LIMITS.perIpWindowMs);
  if (mine.length >= LIMITS.perIpMaxFails) {
    const oldest = Math.min(...mine.map((a) => a.ts));
    return {
      allowed: false,
      retryAfterSec: Math.max(1, Math.ceil((oldest + LIMITS.perIpWindowMs - nowMs) / 1000)),
    };
  }
  return { allowed: true, retryAfterSec: 0 };
}

export function isValidEmail(value) {
  if (typeof value !== 'string') return false;
  const email = value.trim().toLowerCase();
  if (email.length < 6 || email.length > 254) return false;
  return /^[a-z0-9][a-z0-9._%+-]*@[a-z0-9.-]+\.[a-z]{2,}$/.test(email);
}

export function isValidBriefDate(value) {
  return typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value);
}
