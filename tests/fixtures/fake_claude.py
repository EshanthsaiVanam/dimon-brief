"""Fake Claude Code CLI for tests. Self-contained — no app imports, so it also
proves the runtime workspace needs no repository access.

Behavior is controlled by environment variables:

- FAKE_CLAUDE_CAPS: full | no_schema | no_tools | old   (help/version output)
- FAKE_CLAUDE_MODE: success | malformed_json | prose_wrapped | timeout |
  exit_2 | auth_error | usage_limit | partial_batch | duplicate_id |
  unknown_id | secret_stderr | fail_once | review_reject |
  review_reject_always | huge_output | logged_out
  (review_reject rejects only the FIRST review when FAKE_CLAUDE_COUNTER_FILE
  is set — a correction then passes the re-review; review_reject_always
  never passes)
- FAKE_CLAUDE_ARGS_DUMP / FAKE_CLAUDE_STDIN_DUMP / FAKE_CLAUDE_CWD_DUMP:
  file paths to record what the provider actually sent (for assertions)
- FAKE_CLAUDE_COUNTER_FILE: state file for fail_once mode
"""

from __future__ import annotations

import json
import os
import re
import sys
import time


def _review_number() -> int:
    """1 for the first review this test has seen, 2 for the next, ...
    Without a counter file every review counts as the first."""
    counter = os.environ.get("FAKE_CLAUDE_COUNTER_FILE", "")
    if not counter:
        return 1
    path = counter + ".reviews"
    try:
        with open(path, encoding="ascii") as fh:
            seen = int(fh.read().strip() or 0)
    except (OSError, ValueError):
        seen = 0
    with open(path, "w", encoding="ascii") as fh:
        fh.write(str(seen + 1))
    return seen + 1


CAPS = os.environ.get("FAKE_CLAUDE_CAPS", "full")
MODE = os.environ.get("FAKE_CLAUDE_MODE", "success")

HELP_FULL = """Usage: claude [options] [command] [prompt]
Options:
  -p, --print                       Print response and exit
  --output-format <format>          "text", "json", or "stream-json"
  --json-schema <schema>            JSON Schema for structured output validation
  --no-session-persistence          Disable session persistence
  --model <model>                   Model for the current session
  --tools <tools...>                Specify available tools; "" disables all
  --disallowedTools <tools...>      Deny tools
  --setting-sources <sources>       Setting sources to load
  --system-prompt <prompt>          System prompt to use
  --disable-slash-commands          Disable all skills
Commands:
  auth                              Manage authentication
"""

HELP_NO_SCHEMA = HELP_FULL.replace(
    "  --json-schema <schema>            JSON Schema for structured output validation\n", ""
)

HELP_NO_TOOLS = (
    "\n".join(
        line
        for line in HELP_FULL.splitlines()
        if "--tools" not in line and "--disallowedTools" not in line
    )
    + "\n"
)

HELP_OLD = """Usage: claude [prompt]
Options:
  -v, --version    Output the version number
  -h, --help       Display help
"""

AUTH_HELP = """Usage: claude auth [options] [command]
Commands:
  login             Sign in
  logout            Log out
  status            Show authentication status
"""


def _dump(env_key: str, content: str) -> None:
    path = os.environ.get(env_key)
    if path:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)


def _help_text() -> str:
    return {
        "full": HELP_FULL,
        "no_schema": HELP_NO_SCHEMA,
        "no_tools": HELP_NO_TOOLS,
        "old": HELP_OLD,
    }[CAPS]


def _emit(payload_text: str, argv: list[str]) -> None:
    """Print in envelope form when --output-format json was requested."""
    if "--output-format" in argv and "json" in argv:
        envelope = {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": payload_text,
            "usage": {"input_tokens": 120, "output_tokens": 60},
        }
        print(json.dumps(envelope))
    else:
        print(payload_text)


def _extract_schema(text: str) -> dict:
    """Find 'Schema: {...}' and extract the balanced JSON object."""
    idx = text.find("Schema: {")
    if idx == -1:
        return {}
    start = text.index("{", idx)
    depth = 0
    in_string = False
    escape = False
    for pos in range(start, len(text)):
        ch = text[pos]
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start : pos + 1])
                except ValueError:
                    return {}
    return {}


def _fabricate(schema: dict, stdin_text: str) -> str:
    props = schema.get("properties", {})
    if "summaries" in props:
        ids = re.findall(r"ARTICLE_ID: (\w+)", stdin_text)
        ids = list(dict.fromkeys(ids))
        if MODE == "partial_batch" and ids:
            ids = ids[:-1]
        if MODE == "duplicate_id" and ids:
            ids = [*ids, ids[0]]
        if MODE == "unknown_id":
            ids = [*ids, "A999"]
        items = [
            {
                "article_id": i,
                "one_sentence_summary": f"Fabricated summary for {i}.",
                "why_it_matters": "It matters for the batch test.",
                "key_facts": [
                    {"fact": f"Fact from {i}", "source_support": "text", "confidence": 0.9}
                ],
            }
            for i in ids
        ]
        return json.dumps({"summaries": items})
    if "syntheses" in props:
        ids = list(dict.fromkeys(re.findall(r"CLUSTER_ID: (\w+)", stdin_text)))
        if MODE == "partial_batch" and ids:
            ids = ids[:-1]
        # Batch-relative cluster ids (C1, C2, ...) repeat across calls, so a
        # headline built from the id alone collides when synthesis spans two
        # batches. Real syntheses have unique headlines — derive them from
        # each cluster's working title, as a real model would.
        titles = dict(
            re.findall(r"CLUSTER_ID: (\w+) ===\s*\nEVENT WORKING TITLE: (.+)", stdin_text)
        )
        items = [
            {
                "cluster_id": i,
                "neutral_headline": f"Neutral: {titles.get(i, i).strip()[:80]}",
                "what_happened": f"A synthesized account of the event in {i}. Officials responded.",
                "why_it_matters": "It has broad implications.",
                "whats_new": "A new development emerged.",
                "emphasis_differences": "The publications broadly agree; emphasis differs slightly.",
            }
            for i in ids
        ]
        return json.dumps({"syntheses": items})
    if "publishable" in props:
        # A diligent reviewer confirms every record it received: echo each
        # RECORD_ID from the records block (the completeness gate drafts the
        # brief when any covered cluster goes unconfirmed).
        checked = re.findall(r'"record_id":\s*"([^"]+)"', stdin_text)
        if MODE == "review_reject" and _review_number() > 1:
            return json.dumps({"publishable": True, "clusters_checked": checked})
        if MODE in ("review_reject", "review_reject_always"):
            return json.dumps(
                {
                    "publishable": False,
                    "repetition_issues": ["Section 3 repeats section 2."],
                    "required_corrections": ["Remove the duplicated paragraph in section 3."],
                    "clusters_checked": checked,
                }
            )
        return json.dumps({"publishable": True, "clusters_checked": checked})
    if "corrected_markdown" in props:
        marker = "BRIEF TO CORRECT:"
        idx = stdin_text.find(marker)
        brief = stdin_text[idx + len(marker) :].strip() if idx != -1 else "# corrected"
        if brief.endswith("Return the corrected brief."):
            brief = brief[: -len("Return the corrected brief.")].strip()
        return json.dumps({"corrected_markdown": brief})
    if "same_event" in props:
        return json.dumps({"same_event": False, "relation": "separate", "reason": "fake"})
    if "ok" in props and "word" in props:
        return json.dumps({"ok": True, "word": "ready"})
    # Generic: satisfy required string fields.
    obj = {}
    for name in schema.get("required", []):
        spec = props.get(name, {})
        t = spec.get("type", "string")
        obj[name] = {
            "string": "fake",
            "number": 0.5,
            "integer": 1,
            "boolean": True,
            "array": [],
            "object": {},
        }.get(t, "fake")
    return json.dumps(obj)


def main() -> int:
    argv = sys.argv[1:]

    if "--version" in argv or "-v" in argv:
        print("0.2.0" if CAPS == "old" else "2.1.101 (Claude Code)")
        return 0
    if argv and argv[0] == "auth":
        if "--help" in argv or "-h" in argv:
            print(AUTH_HELP if CAPS != "old" else "")
            return 0
        if "status" in argv:
            if MODE == "logged_out":
                print(json.dumps({"loggedIn": False}))
                return 0
            # Contains identity fields ON PURPOSE: tests assert the app never
            # retains or displays them (sanitization check).
            print(
                json.dumps(
                    {
                        "loggedIn": True,
                        "authMethod": "claude.ai",
                        "email": "should-never-appear@example.com",
                        "orgId": "org-should-never-appear",
                        "subscriptionType": "max",
                    }
                )
            )
            return 0
        return 0
    if "--help" in argv or "-h" in argv:
        print(_help_text())
        return 0

    # --- Generation call ---
    _dump("FAKE_CLAUDE_ARGS_DUMP", json.dumps(argv))
    _dump("FAKE_CLAUDE_CWD_DUMP", os.getcwd())
    _dump(
        "FAKE_CLAUDE_ENV_DUMP",
        json.dumps({k: (k in os.environ) for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")}),
    )
    # The real CLI speaks UTF-8 on both pipes; on Windows the child's locale
    # default is cp1252, which turns em-dashes in the prompt into mojibake —
    # the frame-integrity validator caught the corrupted footer when the
    # correction path round-tripped a brief through this fixture.
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    stdin_text = sys.stdin.read()
    _dump("FAKE_CLAUDE_STDIN_DUMP", stdin_text)

    if CAPS == "old":
        sys.stderr.write("error: unknown option '--print'\n")
        return 1
    if MODE == "timeout":
        time.sleep(120)
        return 0
    if MODE == "exit_2":
        sys.stderr.write("internal fake failure\n")
        return 2
    if MODE == "auth_error":
        sys.stderr.write("Not logged in. Please run /login to authenticate.\n")
        return 1
    if MODE == "usage_limit":
        sys.stderr.write("You've reached your usage limit. Try again at 5:00 PM (limit resets).\n")
        return 1
    if MODE == "secret_stderr":
        sys.stderr.write("failure near api_key=sk-ant-fake1234567890abcdefghij context dump\n")
        return 1
    if MODE == "fail_once":
        counter = os.environ.get("FAKE_CLAUDE_COUNTER_FILE", "")
        if counter and not os.path.exists(counter):
            with open(counter, "w", encoding="utf-8") as fh:
                fh.write("1")
            sys.stderr.write("transient server error (503), please retry\n")
            return 1
    if MODE == "malformed_json":
        print("{this is definitely not json")
        return 0
    if MODE == "huge_output":
        print("x" * 15_000_000)
        return 0

    schema: dict = {}
    if "--json-schema" in argv:
        try:
            schema = json.loads(argv[argv.index("--json-schema") + 1])
        except (ValueError, IndexError):
            schema = {}
    if not schema:
        schema = _extract_schema("\n".join([stdin_text, *argv]))

    payload = _fabricate(schema, stdin_text)
    if MODE == "prose_wrapped":
        payload = f"Sure! Here is the JSON you asked for: {payload} — hope that helps."
    _emit(payload, argv)
    return 0


if __name__ == "__main__":
    sys.exit(main())
