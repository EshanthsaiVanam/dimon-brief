// GET /api/brief?date=YYYY-MM-DD|latest -> the stored brief HTML document.

import { isValidBriefDate } from './_auth.mjs';
import { guard, hasValidSession, methodNotAllowed, rejectUnauthorized } from './_http.mjs';
import { listBriefDates, readBriefHtml } from './_store.mjs';

async function handler(req, res) {
  if (req.method !== 'GET') return methodNotAllowed(res, 'GET');
  if (!hasValidSession(req)) return rejectUnauthorized(res);

  let date = req.query.date || 'latest';
  if (date === 'latest') {
    const dates = await listBriefDates();
    if (!dates.length) return res.status(404).json({ error: 'no briefs published yet' });
    [date] = dates;
  }
  if (!isValidBriefDate(date)) return res.status(400).json({ error: 'bad date' });

  const html = await readBriefHtml(date);
  if (html === null) return res.status(404).json({ error: 'no brief for that date' });
  res.setHeader('Content-Type', 'text/html; charset=utf-8');
  res.setHeader('Cache-Control', 'private, no-store');
  res.setHeader('X-Brief-Date', date);
  res.status(200).send(html);
}

export default guard(handler);
