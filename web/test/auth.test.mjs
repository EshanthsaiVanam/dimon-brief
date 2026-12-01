// Offline tests for the pure auth/rate-limit logic: cd web && node --test

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';

import {
  LIMITS,
  deriveKey,
  evaluateAttempts,
  hashIp,
  isValidBriefDate,
  isValidEmail,
  signSession,
  verifyPassword,
  verifySession,
} from '../api/_auth.mjs';

const SECRET = 'test-session-secret'; // pragma: allowlist secret
const hashOf = (pw) => createHash('sha256').update(pw, 'utf8').digest('hex');
const fails = (ipHash, count, ts) => Array.from({ length: count }, () => ({ ip: ipHash, ts }));

test('password verification', () => {
  const hash = hashOf('correct horse battery staple');
  assert.equal(verifyPassword('correct horse battery staple', hash), true);
  assert.equal(verifyPassword('wrong', hash), false);
  assert.equal(verifyPassword('', hash), false);
  assert.equal(verifyPassword('anything', 'not-a-hash'), false);
  assert.equal(verifyPassword(null, hash), false);
});

test('session tokens round-trip and expire', () => {
  const now = 1_000_000;
  const token = signSession(now + 5000, SECRET);
  assert.equal(verifySession(token, SECRET, now), true);
  assert.equal(verifySession(token, SECRET, now + 6000), false, 'expired');
  assert.equal(verifySession(token, 'other-secret', now), false, 'wrong secret');
  assert.equal(verifySession(`${now + 5000}.deadbeef`, SECRET, now), false, 'forged sig');
  assert.equal(verifySession('garbage', SECRET, now), false);
});

test('HMAC keys are separated by purpose', () => {
  assert.notDeepEqual(deriveKey(SECRET, 'session'), deriveKey(SECRET, 'ip-hash'));
});

test('per-IP lockout after max failures in the window', () => {
  const now = 10_000_000;
  const ip = hashIp('203.0.113.9', SECRET);
  const under = fails(ip, LIMITS.perIpMaxFails - 1, now - 1000);
  assert.equal(evaluateAttempts(under, ip, now).allowed, true);

  const at = fails(ip, LIMITS.perIpMaxFails, now - 1000);
  const verdict = evaluateAttempts(at, ip, now);
  assert.equal(verdict.allowed, false);
  assert.ok(verdict.retryAfterSec > 0);
});

test('lock expires as failures age out of the window', () => {
  const now = 10_000_000;
  const ip = hashIp('203.0.113.9', SECRET);
  const old = fails(ip, LIMITS.perIpMaxFails, now - LIMITS.perIpWindowMs - 1000);
  assert.equal(evaluateAttempts(old, ip, now).allowed, true);
});

test('other IPs are unaffected by one IP lockout', () => {
  const now = 10_000_000;
  const bad = hashIp('203.0.113.9', SECRET);
  const good = hashIp('198.51.100.7', SECRET);
  const attempts = fails(bad, LIMITS.perIpMaxFails, now - 1000);
  assert.equal(evaluateAttempts(attempts, bad, now).allowed, false);
  assert.equal(evaluateAttempts(attempts, good, now).allowed, true);
});

test('global lockout after distributed failures', () => {
  const now = 10_000_000;
  const attempts = [];
  for (let i = 0; i < LIMITS.globalMaxFails; i += 1) {
    attempts.push({ ip: hashIp(`10.0.0.${i}`, SECRET), ts: now - 1000 });
  }
  const verdict = evaluateAttempts(attempts, hashIp('anyone', SECRET), now);
  assert.equal(verdict.allowed, false);
  assert.ok(verdict.retryAfterSec > 0);
});

test('append-only model: concurrent failures all count', () => {
  // The property that defeats the read-modify-write race: N parallel
  // failures produce N records, and the evaluator sees every one of them.
  const now = 10_000_000;
  const ip = hashIp('203.0.113.9', SECRET);
  const burst = Array.from({ length: 20 }, (_, i) => ({ ip, ts: now - i }));
  assert.equal(evaluateAttempts(burst, ip, now).allowed, false);
});

test('email and date validation', () => {
  assert.equal(isValidEmail('reader@example.com'), true);
  assert.equal(isValidEmail('Reader+tag@Example.co'), true);
  assert.equal(isValidEmail('not-an-email'), false);
  assert.equal(isValidEmail('a@b'), false);
  assert.equal(isValidEmail(''), false);
  assert.equal(isValidEmail('a@b.com\r\nBcc: x@y.com'), false, 'header injection');
  assert.equal(isValidBriefDate('2026-07-29'), true);
  assert.equal(isValidBriefDate('2026-7-29'), false);
  assert.equal(isValidBriefDate('../../etc'), false);
});
