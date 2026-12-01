// GET /api/briefs -> {dates: ["2026-07-29", ...]} newest first.
// Doubles as the session probe for the front end (401 when logged out).

import { guard, hasValidSession, methodNotAllowed, rejectUnauthorized } from './_http.mjs';
import { listBriefDates } from './_store.mjs';

async function handler(req, res) {
  if (req.method !== 'GET') return methodNotAllowed(res, 'GET');
  if (!hasValidSession(req)) return rejectUnauthorized(res);
  const dates = await listBriefDates();
  res.status(200).json({ dates });
}

export default guard(handler);
