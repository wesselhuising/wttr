"""The owner approving a wttr.json import from the board: a reply or y, never a command.

A runner that merged a change to wttr.json which widens what a job may do (new rules, a
new job) cannot import it: agentcron refuses job writes inside a run, and wttr serve holds
such changes for the owner. The ticket then waits for the owner. An approving reply on
that ticket ("yes", "go ahead", "merge it and proceed") or y in the board imports exactly
what is on main, outside any run, and closes the ticket.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

HELD_TITLE = "wttr.json on main has changes that need you"

# What a ticket waiting for an import approval says (the runner's hand-back, or wttr
# serve's own held-change ticket).
ASKS = re.compile(
    r"wttr import|import (it|them|this|the (new )?(rules|jobs?|change|schedule))|approve the "
    r"(new )?(rules|import)|needs? (your )?approval|does not run yet|held for you",
    re.IGNORECASE,
)
YES = re.compile(
    r"^\s*(y|yes|yep|ja|ok|okay|sure|fine|approved?|go|lgtm|do it|import( it)?)\b|"
    r"\b(approve[ds]?|go ahead|proceed|import it|merge it|ship it|do it|fine by me|"
    r"looks good|akkoord|prima|doorgaan)\b",
    re.IGNORECASE,
)
NO = re.compile(
    r"\b(no|nope|nee|not|don'?t|do not|niet|wait|stop|hold|cancel|later|instead|why|"
    r"what|how)\b|\?",
    re.IGNORECASE,
)


def approves(text: str) -> bool:
    """A reply that says yes to the import, and not no, a question or a change of plan."""
    return bool(YES.search(text)) and not NO.search(text)


def asks_import(title: str, body: str, others: Iterable[str]) -> bool:
    """Whether the ticket waits for the owner to approve an import: wttr serve's held-change
    ticket, or a ticket whose latest message not from the owner asks for the import."""
    if title == HELD_TITLE:
        return True
    last = list(others)[-1:] or [body]
    return bool(ASKS.search(last[0]))
