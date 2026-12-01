"""Claude Code CLI provider — subscription-based, no API key.

Invokes the locally installed, locally authenticated `claude` executable in
noninteractive print mode. The official CLI manages its own authentication;
this module never reads, copies, or transmits Claude credentials.

Security properties enforced here:

- Prompt content travels over **stdin only** — never argv (invisible to
  process listings). The JSON Schema (no article content) may be passed via
  the supported ``--json-schema`` flag.
- Every invocation runs from an **empty isolated workspace** under
  ``data/temp/claude-runtime/workspaces/<uuid>/`` — outside the source tree,
  containing no repository files, .git, .env, CLAUDE.md, profiles, or logs.
  The workspace is deleted in a ``finally`` block; orphans are swept on init.
- Tools are disabled (``--tools ""``) and sessions are not persisted
  (``--no-session-persistence``) when the installed CLI supports it; if the
  CLI cannot run as a pure text-in/text-out process the call fails with
  CLAUDE_CAPABILITY_UNSUPPORTED rather than granting broader access.
- The child environment strips ``ANTHROPIC_API_KEY``/``OPENAI_API_KEY`` so the
  CLI can never silently bill a metered API key.
- ``--bare`` is deliberately NOT used: the installed CLI documents that bare
  mode never reads OAuth/keychain auth, which would break subscription usage.
- stdout/stderr are captured with hard size bounds and persisted only as
  redacted, truncated summaries.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import time
import uuid
from pathlib import Path

from app.config import PROJECT_ROOT, Settings
from app.llm.base import LLMProvider, TokenUsage
from app.llm.claude_capabilities import ClaudeCLICapabilities, detect_capabilities
from app.llm.claude_errors import ClaudeCLIError, ClaudeErrorCategory, classify_failure

logger = logging.getLogger(__name__)

MAX_OUTPUT_BYTES = 10_000_000
STDERR_TAIL_CHARS = 2_000
ORPHAN_MAX_AGE_HOURS = 24.0
KILL_GRACE_SECONDS = 5.0

_ENV_KEYS_STRIPPED = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")

DEFAULT_MODEL_LABEL = "claude-code-default"


def runtime_workspace_root(settings: Settings | None = None) -> Path:
    """Isolated per-invocation workspace area: <temp dir>/claude-runtime/workspaces.

    Always inside the git-ignored, agent-read-denied temp area and never a
    repository source directory.
    """
    if settings is None:
        from app.config import get_settings

        settings = get_settings()
    base = settings.resolve(settings.temp_dir)
    if not base.is_absolute():  # pragma: no cover - resolve() guarantees absolute
        base = PROJECT_ROOT / base
    return base / "claude-runtime" / "workspaces"


def sweep_orphaned_workspaces(
    settings: Settings | None = None, max_age_hours: float = ORPHAN_MAX_AGE_HOURS
) -> int:
    """Delete workspace directories left behind by interrupted runs."""
    root = runtime_workspace_root(settings)
    if not root.exists():
        return 0
    cutoff = time.time() - max_age_hours * 3600
    removed = 0
    for entry in root.iterdir():
        try:
            if entry.is_dir() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
        except OSError:  # pragma: no cover - transient FS races
            continue
    if removed:
        logger.info("swept %d orphaned claude runtime workspaces", removed)
    return removed


def _child_environment() -> dict[str, str]:
    """Inherit the environment (the CLI needs its own auth context) minus any
    metered API keys, so subscription auth is the only possible path."""
    env = dict(os.environ)
    for key in _ENV_KEYS_STRIPPED:
        env.pop(key, None)
    return env


class ClaudeCLIProvider(LLMProvider):
    name = "claude_cli"
    supports_batching = True

    def __init__(self, settings: Settings) -> None:
        super().__init__(
            max_concurrency=max(1, settings.claude_max_concurrent_processes),
            # The base wait_for is a backstop; the subprocess enforces its own
            # timeout with terminate/kill escalation and cleanup first.
            timeout_seconds=settings.claude_timeout_seconds + 60.0,
        )
        self.settings = settings
        self.model = settings.claude_model or DEFAULT_MODEL_LABEL
        self.subprocess_timeout = settings.claude_timeout_seconds
        # Subscription usage: cost reported as $0, never a fabricated charge.
        self.tracker.billing_type = "subscription_cli"
        # Per-task model routing (CLI aliases such as "sonnet"/"opus").
        self._task_models: dict[str, str] = {
            "listing_selection": settings.claude_selection_model,
            "article_summary": settings.claude_article_summary_model,
            "cluster_synthesis": settings.claude_cluster_synthesis_model,
            "brief_composition": settings.claude_brief_composition_model,
            "editorial_review": settings.claude_editorial_review_model,
            "editorial_correction": settings.claude_editorial_review_model,
        }
        self._capabilities: ClaudeCLICapabilities | None = None
        sweep_orphaned_workspaces(settings)

    def model_for(self, task: str) -> str:
        """Resolve the model for a task: explicit per-task setting, else the
        global CLAUDE_MODEL, else Claude Code's own default."""
        configured = self._task_models.get(task, "").strip()
        return configured or self.model

    async def capabilities(self) -> ClaudeCLICapabilities:
        if self._capabilities is None:
            self._capabilities = await detect_capabilities(self.settings.claude_binary)
        return self._capabilities

    @staticmethod
    def _argv_safe(caps: ClaudeCLICapabilities) -> bool:
        """Whether complex string arguments survive argv transport.

        npm installs Claude Code as a ``.cmd``/``.bat``/``.ps1`` shim on
        Windows; cmd.exe re-parses the command line, mangling arguments that
        contain quotes or newlines (JSON schemas, multi-line system prompts).
        For shim transports every complex string goes via stdin instead, and
        argv carries only simple single-token flags.
        """
        return not caps.binary_path.lower().endswith((".cmd", ".bat", ".ps1"))

    # Comprehensive deny list, comma-joined without spaces (survives cmd.exe).
    DISALLOWED_TOOLS = (
        "Task,Bash,BashOutput,KillShell,Glob,Grep,Read,Edit,Write,NotebookEdit,"
        "WebFetch,WebSearch,TodoWrite,SlashCommand,Skill,EnterPlanMode,ExitPlanMode"
    )

    def build_args(
        self,
        caps: ClaudeCLICapabilities,
        system: str,
        schema_json: str | None,
        model: str | None = None,
    ) -> list[str]:
        """Build the argv list. NEVER contains prompt/article content, and on
        shim transports (.cmd) never contains any complex string at all."""
        if not caps.usable:
            raise ClaudeCLIError(
                ClaudeErrorCategory.CLAUDE_CAPABILITY_UNSUPPORTED,
                f"installed Claude CLI ({caps.version or 'unknown'}) lacks required "
                "noninteractive JSON support (--print/--output-format); upgrade Claude Code",
            )
        argv_safe = self._argv_safe(caps)
        args: list[str] = [caps.binary_path, "--print", "--output-format", "json"]
        if caps.supports_no_session_persistence and self.settings.claude_no_session_persistence:
            args.append("--no-session-persistence")
        if caps.supports_disallowed_tools:
            args += ["--disallowedTools", self.DISALLOWED_TOOLS]
        elif caps.supports_tools_flag and argv_safe:
            args += ["--tools", ""]
        else:
            # Without tool restriction the CLI could act as an agent with
            # file/shell access. Refuse rather than run over-privileged.
            raise ClaudeCLIError(
                ClaudeErrorCategory.CLAUDE_CAPABILITY_UNSUPPORTED,
                "installed Claude CLI cannot disable tools; refusing to run "
                "runtime summarization with agent capabilities — upgrade Claude Code",
            )
        if caps.supports_setting_sources:
            args += ["--setting-sources", "user"]
        if caps.supports_disable_slash_commands:
            args.append("--disable-slash-commands")
        if argv_safe and caps.supports_system_prompt:
            args += ["--system-prompt", system]
        selected_model = model or self.settings.claude_model
        if (
            selected_model
            and selected_model != DEFAULT_MODEL_LABEL
            and caps.supports_model_selection
        ):
            args += ["--model", selected_model]
        if argv_safe and schema_json and caps.supports_json_schema:
            args += ["--json-schema", schema_json]
        return args

    def _make_workspace(self) -> Path:
        try:
            workspace = runtime_workspace_root(self.settings) / uuid.uuid4().hex
            workspace.mkdir(parents=True, exist_ok=False)
            return workspace
        except OSError as exc:
            raise ClaudeCLIError(
                ClaudeErrorCategory.CLAUDE_TEMP_STORAGE_FAILED,
                f"could not create runtime workspace: {type(exc).__name__}",
            ) from exc

    async def _complete_text(
        self,
        system: str,
        prompt: str,
        max_tokens: int,
        schema_json: str | None = None,
        model: str | None = None,
    ) -> tuple[str, TokenUsage]:
        caps = await self.capabilities()
        # System instructions travel with the prompt over stdin unless the
        # transport can safely carry them in argv (never through a .cmd shim).
        system_in_argv = self._argv_safe(caps) and caps.supports_system_prompt
        stdin_payload = prompt if system_in_argv else f"{system}\n\n---\n\n{prompt}"
        args = self.build_args(caps, system, schema_json, model)
        workspace = self._make_workspace()
        process: asyncio.subprocess.Process | None = None
        timed_out = False
        try:
            try:
                process = await asyncio.create_subprocess_exec(
                    *args,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=str(workspace),
                    env=_child_environment(),
                )
            except FileNotFoundError as exc:
                raise classify_failure(exit_code=None, executable_missing=True) from exc

            started = time.monotonic()
            try:
                stdout_b, stderr_b = await asyncio.wait_for(
                    process.communicate(stdin_payload.encode("utf-8")),
                    timeout=self.subprocess_timeout,
                )
            except TimeoutError:
                timed_out = True
                await self._terminate(process)
                raise classify_failure(exit_code=None, timed_out=True) from None
            except asyncio.CancelledError:
                await self._terminate(process)
                raise classify_failure(exit_code=None, cancelled=True) from None
            duration = time.monotonic() - started

            stdout = stdout_b[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace")
            stderr_tail = stderr_b[-8_000:].decode("utf-8", errors="replace")[-STDERR_TAIL_CHARS:]

            if process.returncode != 0:
                raise classify_failure(
                    exit_code=process.returncode,
                    stderr_tail=stderr_tail,
                    stdout_head=stdout[:2_000],
                )

            text, usage = self._parse_envelope(stdout)
            logger.info(
                "claude cli invocation ok: %.1fs, in=%d out=%d tokens",
                duration,
                usage.input_tokens,
                usage.output_tokens,
                extra={"stage": "llm", "duration_ms": int(duration * 1000)},
            )
            return text, usage
        finally:
            if process is not None and process.returncode is None and not timed_out:
                await self._terminate(process)
            await self._cleanup_workspace(workspace)

    @staticmethod
    async def _terminate(process: asyncio.subprocess.Process) -> None:
        """Graceful terminate, forced kill after a short grace period.

        On Windows the whole process TREE is killed: the claude executable is
        typically a .cmd shim (cmd.exe → node), and terminating only the
        parent leaves the child alive holding the workspace directory.
        """
        if process.returncode is not None:
            return
        if os.name == "nt":
            with contextlib.suppress(OSError):
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/F",
                    "/T",
                    "/PID",
                    str(process.pid),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await killer.wait()
        with contextlib.suppress(ProcessLookupError, OSError):
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=KILL_GRACE_SECONDS)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError, OSError):
                process.kill()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=KILL_GRACE_SECONDS)

    @staticmethod
    async def _cleanup_workspace(workspace: Path) -> None:
        """Delete the workspace, retrying briefly for transient Windows locks."""
        for delay in (0.0, 0.2, 0.5, 1.5):
            if delay:
                await asyncio.sleep(delay)
            shutil.rmtree(workspace, ignore_errors=True)
            if not workspace.exists():
                return
        logger.warning("could not remove runtime workspace (will be swept later)")

    @staticmethod
    def _parse_envelope(stdout: str) -> tuple[str, TokenUsage]:
        """Parse the --output-format json envelope; extract result text and
        official token counts (never fabricated — 0 when absent)."""
        stripped = stdout.strip()
        if not stripped:
            raise ClaudeCLIError(
                ClaudeErrorCategory.CLAUDE_INVALID_OUTPUT, "claude produced empty output"
            )
        try:
            envelope = json.loads(stripped)
        except json.JSONDecodeError:
            # Older/text-mode output: treat entire stdout as the result text;
            # the base extracts and validates the JSON payload from it.
            return stripped, TokenUsage()
        if isinstance(envelope, dict) and "result" in envelope:
            if envelope.get("is_error") or envelope.get("subtype") not in (None, "success"):
                raise classify_failure(
                    exit_code=0,
                    stdout_head=str(envelope.get("result", ""))[:2_000],
                )
            result = envelope.get("result")
            text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
            usage_raw = envelope.get("usage") or {}
            usage = TokenUsage(
                input_tokens=int(usage_raw.get("input_tokens", 0) or 0),
                output_tokens=int(usage_raw.get("output_tokens", 0) or 0),
            )
            return text, usage
        # A bare JSON object (e.g. schema-enforced direct output).
        return stripped, TokenUsage()
