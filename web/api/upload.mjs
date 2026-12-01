// POST /api/upload  (Bearer UPLOAD_TOKEN)  {date, html}
// The only write path for briefs: the local pipeline pushes the finished,
// gate-approved HTML here. The site itself generates nothing.

import { isValidBriefDate } from './_auth.mjs';
import { guard, hasUploadToken, methodNotAllowed } from './_http.mjs';
import { writeBriefHtml } from './_store.mjs';

const MAX_HTML_BYTES = 2 * 1024 * 1024; // a rendered brief is ~40 KB

async function handler(req, res) {
  if (req.method !== 'POST') return methodNotAllowed(res, 'POST');
  if (!hasUploadToken(req)) return res.status(401).json({ error: 'bad token' });

  const { date, html } = req.body || {};
  if (!isValidBriefDate(date)) return res.status(400).json({ error: 'bad date' });
  if (typeof html !== 'string' || !html.trim()) {
    return res.status(400).json({ error: 'missing html' });
  }
  if (Buffer.byteLength(html, 'utf8') > MAX_HTML_BYTES) {
    return res.status(413).json({ error: 'html too large' });
  }

  await writeBriefHtml(date, html);
  res.status(200).json({ ok: true, date });
}

export default guard(handler);
