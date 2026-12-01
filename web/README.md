# Dimon Brief — reader website

Password-protected mirror of the daily brief, deployed on Vercel. The site is
**passive**: the local pipeline pushes finished, gate-approved HTML to
`/api/upload`; the site stores only those HTML files and the reader email
sign-up list (Vercel Blob). Collection, credentials, LLM work, and all other
data stay on the local PC.

## Endpoints

| Route | Auth | Purpose |
|---|---|---|
| `POST /api/login` | password (rate-limited) | sets signed httpOnly session cookie |
| `POST /api/logout` | — | clears the cookie |
| `GET /api/briefs` | session | list of edition dates (also the session probe) |
| `GET /api/brief?date=` | session | one edition's HTML (`latest` supported) |
| `POST /api/subscribe` | session | add an email to the delivery list |
| `POST /api/upload` | Bearer `UPLOAD_TOKEN` | PC pushes a brief (machine only) |
| `GET/DELETE /api/subscribers` | Bearer `UPLOAD_TOKEN` | PC pulls/prunes the list |

Brute-force protection: sliding windows over an **append-only failure log**
(one blob per failed attempt — concurrent bursts cannot reset each other's
counts, reviewed for the classic read-modify-write race): 5 wrong passwords
per IP per 30 min locks that IP; 100 site-wide per hour locks everyone;
300 ms fixed delay per attempt; constant-time comparisons everywhere; IPs
stored only as HMAC hashes; separate derived HMAC keys per purpose.

Accepted trade-offs (personal-site threat model, documented on review):
- The global lockout is also a griefing vector — someone who knows the URL
  can lock logins for an hour by burning 100 attempts. The owner's machine
  endpoints (`UPLOAD_TOKEN`) are never affected, and daily email delivery
  continues regardless.
- Sessions are stateless HMAC tokens: logout clears the cookie but cannot
  revoke a stolen token before its 30-day expiry. Rotate `SESSION_SECRET`
  to invalidate every session at once.
- Subscribe has no confirm-by-email step; anyone with the site password can
  enroll an address. The PC prunes with `DELETE /api/subscribers`.

## One-time deployment

From `web/` in a terminal:

```powershell
cd web
vercel login                 # authenticate the CLI (browser opens)
vercel                       # create the project (accept defaults, root = web/)
```

In the Vercel dashboard for the new project:

1. **Storage → Create Database → Blob** and connect it to the project
   (this provides `BLOB_READ_WRITE_TOKEN` automatically).
2. **Settings → Environment Variables** — add three variables (Production):
   - `SITE_PASSWORD_HASH` — sha256 hex of the site password. Generate:
     `node -e "console.log(require('crypto').createHash('sha256').update('YOUR-PASSWORD','utf8').digest('hex'))"`
   - `SESSION_SECRET` — long random string:
     `node -e "console.log(require('crypto').randomBytes(32).toString('hex'))"`
   - `UPLOAD_TOKEN` — long random string (same command). This is the shared
     secret the PC uses; it goes into the project `.env` as
     `WEB_UPLOAD_TOKEN` too.
3. Redeploy so the env vars take effect: `vercel --prod`

Pick a strong password (a 4+ word passphrase) — everyone on the email list
shares it.

## Local `.env` (PC side)

```
ENABLE_WEB_PUBLISH=true
WEB_PUBLISH_URL=https://<project>.vercel.app
WEB_UPLOAD_TOKEN=<the UPLOAD_TOKEN value>
```

Then:

```powershell
uv run python -m app.cli publish-web --date 2026-07-29 --allow-draft  # first test
uv run python -m app.cli publish-web                                  # today's, published only
```

The daily pipeline publishes automatically after a PUBLISHED run and merges
the site's subscriber list into the morning email.

## Tests

```powershell
cd web
node --test
```
