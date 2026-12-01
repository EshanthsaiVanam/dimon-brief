# ADR 0004 — Claude Code CLI as the default (subscription) LLM provider

**Status:** accepted (2026-07-27)

## Context

The user has a Claude Max subscription and a locally authenticated Claude Code
CLI (verified: 2.1.101). Metered API billing should not be required for daily
operation, and Claude credentials must never be handled by this application.

## Decisions

1. **Subprocess of the official CLI, nothing else.** `claude -p
   --output-format json` under the user's existing login. No claude.ai
   automation, no credential reading, no token export. Auth status only via
   the official `claude auth status`, sanitized to logged_in + plan.
2. **Capability detection over assumed flags.** `--version`/`--help` parsed at
   runtime; missing print/JSON/tool-restriction support fails with
   `CLAUDE_CAPABILITY_UNSUPPORTED` instead of guessing or degrading safety.
3. **Stdin prompt transport; shim-aware argv.** npm installs `claude` as a
   `.cmd` shim on Windows; cmd.exe re-parses argv and mangles quotes/newlines
   (observed breaking `--system-prompt`/`--json-schema`). Complex strings
   therefore travel via stdin on shim transports; native binaries may use
   `--json-schema`. Prompts are never in argv on any platform.
4. **`--bare` is forbidden** — the CLI documents that bare mode never reads
   OAuth/keychain auth, which would silently break subscription usage.
5. **Runtime isolation without OS sandboxing.** Empty per-invocation workspace
   under `data/temp/claude-runtime/workspaces/` + `--disallowedTools` (full
   agent tool list) + `--setting-sources user` + `--no-session-persistence`
   + child env stripped of API keys. Documented as defense-in-depth.
6. **Process-tree termination on Windows** (`taskkill /T`) because killing
   only the shim leaves the node child holding the workspace directory.
7. **Batching with item-level caching.** Whole-subprocess calls make
   per-article requests wasteful; batches of ≤10 articles / ≤6 clusters keyed
   per item so batch-boundary changes never invalidate caches and reruns are
   free.
8. **No paid fallback.** API providers exist behind `ENABLE_API_PROVIDERS`
   (default false); nothing automatic ever switches to them.
9. **Degraded brief over silent failure.** Usage-limit/auth interruptions
   publish a disclosed deterministic digest from validated cached summaries
   (or fail when content is insufficient), and `run-daily --resume` completes
   the day after the limit resets.
