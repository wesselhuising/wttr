"""Runs that failed because the agent CLI could not reach its API: try again, with backoff.

A network blip (a dropped connection, a captive portal, a proxy's certificate), an
overloaded API or a rate limit fails a run that would work a minute later. wttr serve
reads the end of a failed run's log; when it says so, it queues the run's tickets again
and starts the job again after 1, 2, 4, ... minutes (at most an hour apart), up to
MAX_TRIES times. Anything else is a real failure: the run's tickets go back to the owner.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path

from .sanitize import clean_line

BASE = 60.0  # seconds before the first retry
CAP = 3600.0  # never more than an hour apart
MAX_TRIES = 12
TAIL = 8000  # characters of the log's end that are read

TRANSIENT = re.compile(
    r"API Error|Unable to connect|Connection (error|refused|reset|closed)|ECONNRESET|"
    r"ECONNREFUSED|ETIMEDOUT|ENOTFOUND|EAI_AGAIN|ENETUNREACH|socket hang up|fetch failed|"
    r"certificate verification|UNABLE_TO_GET_ISSUER_CERT|SELF_SIGNED_CERT|overloaded|"
    r"rate.?limit|too many requests|Service Unavailable|Bad Gateway|Gateway Time-?out|"
    r"Internal server error|\b(429|500|502|503|504|529) ",
    re.IGNORECASE,
)


def reason(log: str) -> str:
    """Why the run failed, when it is worth trying again ('' when it is not)."""
    tail = log[-TAIL:]
    found = list(TRANSIENT.finditer(tail))
    if not found:
        return ""
    match = found[-1]  # the last one: what ended the run
    start = max(tail.rfind("\n", 0, match.start()), tail.rfind('"', 0, match.start())) + 1
    text = re.split(r'["\n]', tail[start:], maxsplit=1)[0]
    return clean_line(text).strip()[:120] or match.group(0)


def delay(attempt: int) -> float:
    """Seconds before try number attempt (1, 2, ...): 1, 2, 4, 8 ... minutes, at most CAP."""
    return float(min(CAP, BASE * 2 ** max(0, attempt - 1)))


@dataclass
class Retry:
    run: str  # the failed run this is about
    attempt: int  # how many tries this chain of failures has had
    due: float  # when to start the job again
    why: str = ""
    started: bool = False  # started again for this run
    gave_up: bool = False


def load(path: Path) -> dict[str, Retry]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(k): Retry(**v) for k, v in data.items() if isinstance(v, dict)}
    except (OSError, ValueError, TypeError):
        return {}


def save(path: Path, retries: dict[str, Retry]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({k: asdict(v) for k, v in retries.items()}, indent=1))
    tmp.replace(path)
