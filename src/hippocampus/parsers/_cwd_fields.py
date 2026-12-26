"""Every working directory a session file records, for the exclusion check (#316).

Evidence is taken by POSITION in a record, never by looking inside text:

- a record's own working-directory field: Claude Code `cwd` on every entry;
  Codex `payload.cwd` (session_meta, turn_context, exec_command_begin); a
  top-level `cwd`-like field in a Kimi or Grok record;
- the ARGUMENTS of a tool call, i.e. the directory a tool was asked to work
  in: Claude Code `message.content[].input` of a `tool_use` block; Codex
  `payload.arguments` of a `function_call` (the format's JSON-in-a-string)
  and `payload.action` of a `local_shell_call`; Kimi `event` of type
  `tool.call`; any `tool_calls[]` entry (`args`, `arguments`, `input`,
  `function.arguments`: Antigravity, OpenAI-style messages).

Message text, reasoning, tool results and outputs, diffs and file contents
are content, not a record of where the session worked: they are never parsed
and never make a session undetermined, whatever they contain.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from ..excluded_paths import UNREAD_ARGS, UNREAD_DEPTH, UNREAD_LINE

# Compared case-insensitively.
CWD_KEYS = ("cwd", "workdir", "work_dir", "working_directory")
_ARGUMENT_FIELDS = ("args", "arguments", "input")
_UNICODE_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})")
_CONTROL = str.maketrans("", "", "".join(chr(c) for c in range(0x20)) + "\x7f")


def collect_cwds(path: Path, *, extra_keys: tuple[str, ...] = ()) -> list:
    """Distinct working directories of a JSONL session file, in file order.

    `extra_keys` are further argument names that carry a path (Antigravity).
    Every line is decoded as JSON and read by position: no decision about a
    line that parses is made on its raw bytes (a key may be written with an
    escape). The ingest parses these files in full anyway; this is one more
    JSON pass over the file. Nothing is recovered from broken text; instead
    the list carries a marker that classify_cwds() reads as "may be
    incomplete" (undetermined unless a readable value excludes the session).
    Whether broken text names a key is asked after undoing \\uXXXX escapes:
    - UNREAD_LINE: a whole line that names a key and is not JSON (corrupt, or
      the last line of a session still being written);
    - UNREAD_ARGS: tool-call arguments the format encodes as a JSON string
      that name a key and do not parse;
    - UNREAD_DEPTH: a line or arguments nested too deeply to decode.
    A broken line that names no key is ignored. An unreadable file yields [],
    which the caller reads as "cannot be placed".
    """
    field_keys = set(CWD_KEYS)
    argument_keys = field_keys | {key.lower() for key in extra_keys}
    found: list = []

    def names_a_key(broken: str) -> bool:
        low = _UNICODE_ESCAPE.sub(lambda m: chr(int(m[1], 16)), broken).lower()
        return any(key in low for key in argument_keys)

    def add(value) -> None:
        if isinstance(value, str):
            value = value.strip().strip('"').translate(_CONTROL).strip()
        if value and value not in found:
            found.append(value)

    def fields(record: dict) -> None:
        """The record's own cwd field. Its other values are not looked into."""
        for key, value in record.items():
            if isinstance(key, str) and key.lower() in field_keys and isinstance(value, str):
                add(value)

    def structure(node) -> None:
        """Decoded arguments: keys at any depth. Strings in them are values, never parsed."""
        if isinstance(node, dict):
            for key, value in node.items():
                if isinstance(key, str) and key.lower() in argument_keys and isinstance(value, str):
                    add(value)
                else:
                    structure(value)
        elif isinstance(node, list):
            for value in node:
                structure(value)

    def arguments(value) -> None:
        """Tool-call arguments: a structure, or the format's JSON-in-a-string."""
        if not isinstance(value, str):
            return structure(value)
        if value.lstrip()[:1] not in ("{", "["):
            return None  # free-form arguments (a patch, a command line): text
        try:
            structure(json.loads(value))
        except RecursionError:
            add(UNREAD_DEPTH)
        except ValueError:
            if names_a_key(value):
                add(UNREAD_ARGS)

    def tool_call(call) -> None:
        if isinstance(call, dict):
            for name in _ARGUMENT_FIELDS:
                arguments(call.get(name))
            function = call.get("function")
            if isinstance(function, dict):
                arguments(function.get("arguments"))

    def tool_calls(calls) -> None:
        for call in calls if isinstance(calls, list) else ():
            tool_call(call)

    def record(entry) -> None:
        if not isinstance(entry, dict):
            return
        fields(entry)
        tool_calls(entry.get("tool_calls"))                      # Antigravity, Grok
        payload = entry.get("payload")                           # Codex rollout
        if isinstance(payload, dict):
            fields(payload)
            if payload.get("type") == "function_call":
                arguments(payload.get("arguments"))
            elif payload.get("type") == "local_shell_call":
                arguments(payload.get("action"))
        message = entry.get("message")                           # Claude Code, Kimi
        if isinstance(message, dict):
            tool_calls(message.get("tool_calls"))
            content = message.get("content")
            for block in content if isinstance(content, list) else ():
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    arguments(block.get("input"))
        event = entry.get("event")                               # Kimi wire
        if isinstance(event, dict) and event.get("type") == "tool.call":
            tool_call(event)

    try:
        with open(path, "rb") as stream:
            for raw in stream:
                text = raw.replace(b"\x00", b"").decode("utf-8", errors="replace")
                try:
                    record(json.loads(text))
                except RecursionError:
                    add(UNREAD_DEPTH)
                except ValueError:
                    if names_a_key(text):
                        add(UNREAD_LINE)
    except OSError:
        return []
    return found
