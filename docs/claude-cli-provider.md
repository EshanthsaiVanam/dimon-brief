# Claude Code CLI provider (subscription-based, default)

## Why

The production LLM provider runs on your **Claude Max subscription** through
the locally installed, locally authenticated **Claude Code CLI** — no
Anthropic or OpenAI API key, no metered billing. The application invokes the
official `claude` executable as a subprocess in noninteractive print mode;
the CLI manages its own authentication entirely.

## Authentication model

- Sign in once by running `claude` in a terminal and completing the official
  login flow (the installed CLI also supports `claude auth login`). That is
  the only authentication step, and it happens outside this application.
- The app **never** reads, copies, exports, or logs Claude credentials or
  credential storage. The only status source is the officially exposed
  `claude auth status` command, and the retained result is sanitized to
  `logged_in` + `subscription_type` — never your email, org, or tokens.
- No Claude username/password/token/cookie variables exist in `.env`, ever.
- The app never automates claude.ai with a browser and never uses browser
  cookies as Claude authentication.
- When authentication expires, runs fail with `CLAUDE_AUTH_REQUIRED` and the
  dashboard/CLI tell you to run `claude` and sign in again. Reauthentication
  is always manual.

## How an invocation works

1. Capabilities of the installed CLI are detected once per process from
   `claude --version` / `claude --help` (no assumed flags). If the CLI cannot
   run noninteractively with JSON output **and** tools disabled, the call
   fails with `CLAUDE_CAPABILITY_UNSUPPORTED` — it never runs over-privileged.
2. The command is built from detected flags only:
   `--print --output-format json --no-session-persistence
   --disallowedTools <all agent tools> --setting-sources user
   --disable-slash-commands [--model X]`.
   `--bare` is deliberately never used (it disables OAuth/keychain auth and
   would break subscription usage). `--dangerously-skip-permissions` is never
   used.
3. **The prompt travels over stdin — never argv** (invisible to process
   listings). On Windows the npm `claude` is a `.cmd` shim whose argv passes
   through cmd.exe parsing, so complex strings (system prompt, JSON schema)
   are also routed via stdin there; on native-binary installs the schema uses
   the CLI's `--json-schema` flag.
4. The subprocess runs from an **empty, isolated workspace**
   (`data/temp/claude-runtime/workspaces/<uuid>/`) outside the source tree —
   no repository files, `.git`, `.env`, `CLAUDE.md`, browser profiles, logs,
   or databases are reachable from its working directory, and all tools are
   disabled anyway. The workspace is deleted in a `finally` block; orphans
   from crashes are swept on provider startup.
5. The child environment strips `ANTHROPIC_API_KEY`/`OPENAI_API_KEY` so the
   CLI can never silently bill an API key.
6. The JSON result envelope is parsed, the payload validated against the
   task's Pydantic schema, and official token counts recorded. Cost is
   recorded as `$0` with billing type `subscription_cli` — never fabricated.

## Batching

One Claude invocation covers many items (a whole subprocess per call makes
per-article calls wasteful and slow):

- Article summaries: up to `CLAUDE_ARTICLES_PER_BATCH` (10) per call, bounded
  by `CLAUDE_MAX_INPUT_WORDS_PER_BATCH` (30 000) total words.
- Cluster syntheses: up to `CLAUDE_CLUSTERS_PER_BATCH` (6) per call.
- One brief-composition step is deterministic code (no LLM); one optional
  editorial-review call and at most one narrow correction call.

Each item carries a stable internal ID (`A1…`, `C1…`); responses with
missing, duplicate, or unknown IDs are rejected and only that chunk is
retried (once). Oversized articles are deterministically truncated (lead +
conclusion preserved, cut marked so the model can't claim coverage of omitted
sections).

A typical daily run: 15–120 articles → 2–12 summary calls + 1–2 synthesis
calls + 1 review call.

## Caching

The existing `llm_cache` table is reused with **item-level granularity**:
article summaries key on `(content hash, task, model, prompt version)` and
cluster syntheses on the sorted member hashes — batch boundaries never enter
the key, so changing batch sizes invalidates nothing. Cached items are
excluded from batches before any Claude call. **A rerun of unchanged data
makes zero Claude calls.** Each validated chunk is committed to the cache
immediately, so an interrupted run resumes with only the remaining items.

## Usage limits and failure behavior

Failures are classified from exit code + stderr/stdout patterns + timeout
state (never one fragile string): `CLAUDE_NOT_INSTALLED`,
`CLAUDE_AUTH_REQUIRED`, `CLAUDE_SUBSCRIPTION_UNAVAILABLE`,
`CLAUDE_USAGE_LIMIT_REACHED`, `CLAUDE_CAPABILITY_UNSUPPORTED`,
`CLAUDE_TIMEOUT`, `CLAUDE_PROCESS_FAILED`, `CLAUDE_INVALID_OUTPUT`,
`CLAUDE_OUTPUT_SCHEMA_FAILED`, `CLAUDE_CANCELLED`,
`CLAUDE_TEMP_STORAGE_FAILED`. Non-recoverable categories fail fast (no
retries burning allowance). Stored messages are redacted and truncated; raw
stderr is never persisted.

**Honest limitation: subscription usage limits can interrupt automated
runs.** When Claude becomes unavailable mid-run:

- Completed work is already cached (summaries, syntheses).
- If `ENABLE_DEGRADED_BRIEF=true` and validated summaries exist, a
  **degraded brief** is published (`PUBLISHED_DEGRADED`): deterministic
  digests of the validated summaries, full citations, an explicit disclosure
  banner, no manufactured framing comparison, no pretend editorial review.
- With too little validated content, the run fails rather than publishing
  weak output.
- After the limit resets: `python -m app.cli run-daily --resume` reuses
  today's collected articles and cached results — only the missing LLM work
  runs.

There is **no automatic fallback to a paid API**, ever
(`ALLOW_PAID_API_FALLBACK=false`; the factory refuses API providers unless
`ENABLE_API_PROVIDERS=true` is set explicitly).

## Concurrency and process control

`CLAUDE_MAX_CONCURRENT_PROCESSES=1` by default (an async semaphore): one
Claude subprocess at a time, retries sequential. Raising it is possible but
consumes subscription allowance faster. Timeouts terminate the whole process
tree (Windows shims spawn children), with a forced kill after a grace period;
stdout/stderr capture is size-bounded; no `shell=True` anywhere.

## Scheduled-task requirement (Windows)

Claude authentication belongs to the **Windows user profile that signed in**.
The Task Scheduler job must run as that same user — not a service account —
and should be configured "Run only when user is logged on" unless you have
verified headless keychain access in your setup. See
[scheduling-windows.md](scheduling-windows.md).

## Switching back to a metered API (optional, manual)

In `.env`: `LLM_PROVIDER=anthropic` (or `openai`),
`ENABLE_API_PROVIDERS=true`, plus the corresponding API key. This is a
deliberate, manual opt-in — nothing in the app does it for you.

## Troubleshooting

| Symptom | Action |
|---|---|
| `CLAUDE_NOT_INSTALLED` | `npm install -g @anthropic-ai/claude-code`, then run `claude` |
| `CLAUDE_AUTH_REQUIRED` | Run `claude` in a terminal and sign in |
| `CLAUDE_USAGE_LIMIT_REACHED` | Wait for the limit reset, then `run-daily --resume` |
| `CLAUDE_CAPABILITY_UNSUPPORTED` | `claude update` (CLI too old for safe noninteractive use) |
| `CLAUDE_TIMEOUT` | Raise `CLAUDE_TIMEOUT_SECONDS`; check machine load |
| Diagnosis | `python -m app.cli doctor` (add `--skip-live-claude-test` to save allowance) |

## Security limitations (stated honestly)

- Tool restriction uses the CLI's own `--disallowedTools` mechanism plus an
  empty isolated working directory; it is defense-in-depth, not an OS-level
  sandbox.
- Prompt text (extracted article content you are licensed to read) is
  processed by Anthropic's service under your subscription, exactly as if you
  pasted it into Claude yourself. This is a personal-use tool.
- The runtime prompt exists transiently in the subprocess's memory and stdin
  pipe; it is never written to disk by this app and never logged.
