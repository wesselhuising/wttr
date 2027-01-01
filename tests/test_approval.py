from __future__ import annotations

import pytest

from wttr.approval import HELD_TITLE, approves, asks_import


@pytest.mark.parametrize(
    "text",
    ["yes", "Yes.", "y", "ok", "go ahead", "merge it and proceed", "approved", "ja, doorgaan",
     "looks good, import it", "LGTM"],
)  # fmt: skip
def test_yes(text: str) -> None:
    assert approves(text)


@pytest.mark.parametrize(
    "text",
    ["no", "why does it need rm?", "don't import it", "wait until Monday", "not yet",
     "change the cron to 10:00 instead", "nee"],
)  # fmt: skip
def test_not_yes(text: str) -> None:
    assert not approves(text)


def test_which_tickets_wait_for_an_import() -> None:
    assert asks_import(HELD_TITLE, "", [])
    ask = "Merged, but it does not run yet: run wttr import --main in ~/Documents/shop"
    assert asks_import("Add a schedule", "build it", ["Started working on this.", ask])
    assert not asks_import("Add a schedule", "build it", [ask, "Which time do you want?"])
    assert not asks_import("Fix the login", "users cannot sign in", [])
