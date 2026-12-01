// Vercel Blob storage wrapper. Blobs are written with random URL suffixes
// (capability URLs) and are only ever read back through the session- or
// token-checked API functions — blob URLs are never sent to the browser.
//
// IMPORTANT matching rule: put(..., {addRandomSuffix: true}) inserts the
// suffix BEFORE the file extension ("briefs/2026-07-29-abc.html"), so every
// list() lookup must use the extension-FREE prefix. blobPrefix() below is
// the single place that rule lives; never pass a path with its extension
// straight to list().

import { put, list, del } from '@vercel/blob';
import { FAILURE_RETENTION_MS } from './_auth.mjs';

const JSON_OPTS = {
  access: 'public',
  addRandomSuffix: true,
  contentType: 'application/json',
  cacheControlMaxAge: 0,
};

/** Extension-free prefix that actually matches random-suffixed blob names. */
export function blobPrefix(path) {
  return String(path).replace(/\.[a-z0-9]+$/i, '');
}

async function findBlob(path) {
  const { blobs } = await list({ prefix: blobPrefix(path) });
  if (!blobs.length) return null;
  // Newest first: overwrites create a new blob before old ones are deleted.
  blobs.sort((a, b) => new Date(b.uploadedAt) - new Date(a.uploadedAt));
  return blobs[0];
}

async function deleteOthers(path, keepUrl) {
  const { blobs } = await list({ prefix: blobPrefix(path) });
  const stale = blobs.filter((b) => b.url !== keepUrl).map((b) => b.url);
  if (stale.length) await del(stale);
}

export async function readJson(path, fallback) {
  const blob = await findBlob(path);
  if (!blob) return fallback;
  const response = await fetch(blob.url, { cache: 'no-store' });
  if (!response.ok) return fallback;
  return response.json();
}

export async function writeJson(path, data) {
  const { url } = await put(path, JSON.stringify(data), JSON_OPTS);
  await deleteOthers(path, url);
}

export async function writeBriefHtml(date, html) {
  const path = `briefs/${date}.html`;
  const { url } = await put(path, html, {
    access: 'public',
    addRandomSuffix: true,
    contentType: 'text/html; charset=utf-8',
    cacheControlMaxAge: 0,
  });
  await deleteOthers(path, url);
}

export async function readBriefHtml(date) {
  const blob = await findBlob(`briefs/${date}.html`);
  if (!blob) return null;
  const response = await fetch(blob.url, { cache: 'no-store' });
  if (!response.ok) return null;
  return response.text();
}

export async function listBriefDates() {
  const { blobs } = await list({ prefix: 'briefs/' });
  const dates = new Set();
  for (const blob of blobs) {
    const match = blob.pathname.match(/^briefs\/(\d{4}-\d{2}-\d{2})/);
    if (match) dates.add(match[1]);
  }
  return [...dates].sort().reverse();
}

// ---------------------------------------------------------------------------
// Append-only login-failure log. Each failed attempt writes its OWN blob, so
// concurrent failures can never overwrite each other's counters (there is no
// read-modify-write anywhere). Reads assemble the sliding window; records
// older than every window are pruned opportunistically.

const FAILS_PREFIX = 'state/fails/';
const FAIL_RECORD = /^state\/fails\/([0-9a-f]{24})-(\d{10,16})/;

export async function recordFailedAttempt(ipHash, nowMs) {
  await put(`${FAILS_PREFIX}${ipHash}-${nowMs}.txt`, '1', {
    access: 'public',
    addRandomSuffix: true,
    contentType: 'text/plain',
    cacheControlMaxAge: 0,
  });
}

export async function listFailedAttempts(nowMs) {
  const { blobs } = await list({ prefix: FAILS_PREFIX });
  const attempts = [];
  const stale = [];
  for (const blob of blobs) {
    const match = blob.pathname.match(FAIL_RECORD);
    const ts = match ? Number(match[2]) : 0;
    if (!match || nowMs - ts > FAILURE_RETENTION_MS) {
      stale.push(blob.url);
    } else {
      attempts.push({ ip: match[1], ts });
    }
  }
  if (stale.length) {
    try {
      await del(stale);
    } catch {
      // Pruning is best-effort; stale records only cost storage, not safety.
    }
  }
  return attempts;
}

export async function clearFailedAttempts(ipHash) {
  const { blobs } = await list({ prefix: `${FAILS_PREFIX}${ipHash}-` });
  if (blobs.length) await del(blobs.map((b) => b.url));
}
