"""Turn an agent's JSON event output into framed sections a person can follow.

Jobs write one JSON event per line while they work, so a run's log can be shown live:
Claude Code with `--output-format stream-json --verbose`, Codex with `--json`, OpenCode with
`run --format json`. Claude's events get the full view; Codex's and OpenCode's the activity.
Everything here is untrusted: unknown events
are skipped, and page.py cleans every string before it is drawn.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

from .page import Line, Section, kv

MAX_RESULT_LINES = 200
INPUT_KEYS = (
    "command", "file_path", "filePath", "path", "pattern", "url", "query", "skill", "description",
)  # fmt: skip
CLAUDE_EVENTS = {"system", "assistant", "user", "result"}


def _events(text: str) -> list[dict[str, Any]] | None:
    """The JSON events, or None when this is not stream-json output."""
    events: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            if not events:
                return None  # plain text output
            continue  # a line cut off while the run is still writing
        if isinstance(event, dict) and isinstance(event.get("type"), str):
            events.append(event)
        elif not events:
            return None
    return events or None


def is_stream(text: str) -> bool:
    return _events(text) is not None


def _when(event: dict[str, Any]) -> str:
    value = event.get("timestamp")
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            parsed = dt.datetime.fromtimestamp(value / 1000, dt.timezone.utc)  # ms (OpenCode)
        elif isinstance(value, str):
            parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00")[:32])
        else:
            return ""
    except (ValueError, OverflowError, OSError):
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone().strftime("%H:%M:%S ")


def _first_line(value: Any) -> tuple[str, int]:
    """The first non-empty line of a tool result, and how many lines it had."""
    if isinstance(value, list):
        value = "\n".join(str(part.get("text", "")) for part in value if isinstance(part, dict))
    text = value if isinstance(value, str) else ""
    lines = [line for line in text.splitlines() if line.strip()]
    return (lines[0].strip() if lines else ""), len(lines)


def _tool_summary(item: dict[str, Any]) -> str:
    raw = item.get("input")
    args: dict[str, Any] = raw if isinstance(raw, dict) else {}
    for key in INPUT_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().splitlines()[0]
    return ""


def _activity(events: list[dict[str, Any]]) -> list[Line]:
    lines: list[Line] = []
    for event in events:
        kind = event.get("type")
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        when = _when(event)
        for item in content:
            if not isinstance(item, dict):
                continue
            if kind == "assistant" and item.get("type") == "text":
                said = [t for t in str(item.get("text", "")).splitlines() if t.strip()]
                for index, text in enumerate(said):
                    head = (when, "dim") if index == 0 else (" " * len(when), "normal")
                    lines.append(
                        [
                            head,
                            ("Claude  " if index == 0 else "        ", "accent"),
                            (text, "normal"),
                        ]
                    )
            elif kind == "assistant" and item.get("type") == "tool_use":
                name = str(item.get("name", "tool"))
                lines.append(
                    [
                        (when, "dim"),
                        ("▸ ", "key"),
                        (name, "bold"),
                        (f"  {_tool_summary(item)}", "normal"),
                    ]
                )
            elif kind == "user" and item.get("type") == "tool_result":
                first, count = _first_line(item.get("content"))
                error = item.get("is_error") is True
                more = f"  (+{count - 1} lines)" if count > 1 else ""
                pad = " " * len(when)
                lines.append(
                    [
                        (pad, "normal"),
                        ("  ↳ ", "dim"),
                        (first or "(no output)", "error" if error else "dim"),
                        (more, "dim"),
                    ]
                )
    return lines


def _said(when: str, who: str, text: str) -> list[Line]:
    lines: list[Line] = []
    label = f"{who}  "
    for index, part in enumerate(t for t in text.splitlines() if t.strip()):
        head = (when, "dim") if index == 0 else (" " * len(when), "normal")
        lines.append(
            [head, (label if index == 0 else " " * len(label), "accent"), (part, "normal")]
        )
    return lines


def _did(when: str, name: str, what: str) -> Line:
    return [(when, "dim"), ("▸ ", "key"), (name, "bold"), (f"  {what}", "normal")]


def _got(when: str, output: Any, error: bool) -> Line:
    first, count = _first_line(output)
    more = f"  (+{count - 1} lines)" if count > 1 else ""
    style = "error" if error else "dim"
    return [
        (" " * len(when), "normal"),
        ("  ↳ ", "dim"),
        (first or "(no output)", style),
        (more, "dim"),
    ]


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _opencode(event: dict[str, Any], when: str) -> list[Line]:
    part = _dict(event.get("part"))
    if event.get("type") == "error":
        error = _dict(event.get("error"))
        message = _dict(error.get("data")).get("message") or error.get("name") or "error"
        return [[(when, "dim"), ("error  ", "error"), (str(message), "error")]]
    if part.get("type") == "text" and isinstance(part.get("text"), str):
        return _said(when, "OpenCode", part["text"])
    if part.get("type") == "tool":
        state = _dict(part.get("state"))
        lines = [_did(when, str(part.get("tool", "tool")), _tool_summary(state))]
        if state.get("status") in ("completed", "error"):
            output = (
                state.get("output") if state.get("status") == "completed" else state.get("error")
            )
            lines.append(_got(when, output, state.get("status") == "error"))
        return lines
    return []


def _codex(event: dict[str, Any], when: str) -> list[Line]:
    kind = event.get("type")
    item = _dict(event.get("item"))
    if kind in ("error", "turn.failed"):
        message = event.get("message") or _dict(event.get("error")).get("message") or "error"
        return [[(when, "dim"), ("error  ", "error"), (str(message), "error")]]
    if kind != "item.completed":
        return []
    if item.get("type") in ("agent_message", "reasoning") and isinstance(item.get("text"), str):
        return _said(when, "Codex" if item["type"] == "agent_message" else "thinks", item["text"])
    if item.get("type") == "command_execution":
        failed = item.get("exit_code") not in (0, None)
        return [
            _did(when, "shell", str(item.get("command", ""))),
            _got(when, item.get("aggregated_output"), failed),
        ]
    if item.get("type") == "file_change":
        raw = item.get("changes")
        changes: list[Any] = raw if isinstance(raw, list) else []
        paths = ", ".join(str(_dict(c).get("path", "")) for c in changes)
        return [_did(when, "edit", paths)]
    if item.get("type") in ("mcp_tool_call", "web_search"):
        return [_did(when, str(item.get("tool") or item["type"]), str(item.get("query", "")))]
    return []


def _other_activity(events: list[dict[str, Any]]) -> list[Line]:
    lines: list[Line] = []
    for event in events:
        when = _when(event)
        if "part" in event or event.get("sessionID"):
            lines += _opencode(event, when)
        else:
            lines += _codex(event, when)
    return lines


def _summary(result: dict[str, Any]) -> list[Line]:
    ok = result.get("subtype") == "success" and result.get("is_error") is not True
    lines = [
        kv(
            "Result",
            "finished" if ok else str(result.get("subtype", "error")),
            "ok" if ok else "error",
        )
    ]
    turns = result.get("num_turns")
    if isinstance(turns, int):
        lines.append(kv("Turns", str(turns)))
    ms = result.get("duration_ms")
    if isinstance(ms, (int, float)):
        seconds = int(ms // 1000)
        lines.append(
            kv("Took", f"{seconds // 60}m {seconds % 60}s" if seconds >= 60 else f"{seconds}s")
        )
    cost = result.get("total_cost_usd")
    if isinstance(cost, (int, float)):
        lines.append(
            kv(
                "Cost",
                f"${cost:.2f}",
                "normal",
                ("  (API price; on a plan it counts toward your limits)", "dim"),
            )
        )
    denials = result.get("permission_denials")
    if isinstance(denials, list) and denials:
        lines.append(kv("Denied", f"{len(denials)} permission request(s)", "warn"))
        for denial in denials[:20]:
            if isinstance(denial, dict):
                name = str(denial.get("tool_name", "?"))
                lines.append(
                    kv("", f"{name}  {_tool_summary({'input': denial.get('tool_input')})}", "warn")
                )
    return lines


def transcript(text: str, live: bool) -> list[Section] | None:
    """Sections for a stream-json log, or None when the log is plain text."""
    events = _events(text)
    if events is None:
        return None
    if not any(e.get("type") in CLAUDE_EVENTS for e in events):
        finished = any(e.get("type") in ("turn.completed", "turn.failed") for e in events)
        title = "Activity · live" if live and not finished else "Activity"
        activity = _other_activity(events) or [[("Starting…", "dim")]]
        return [Section(title, activity, on=live and not finished)]
    result = next((e for e in reversed(events) if e.get("type") == "result"), None)
    sections: list[Section] = []
    if result is not None:
        sections.append(Section("Summary", _summary(result)))
    activity = _activity(events) or [[("Starting…", "dim")]]
    title = "Activity · live" if live and result is None else "Activity"
    sections.append(Section(title, activity, on=live and result is None))
    if result is not None and isinstance(result.get("result"), str) and result["result"].strip():
        answer = result["result"].splitlines()[:MAX_RESULT_LINES]
        sections.append(Section("Final answer", [[(line, "normal")] for line in answer]))
    return sections
