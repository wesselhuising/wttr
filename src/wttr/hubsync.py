"""Your machine's side of the hub: wttr serve pushes its board out to a hub.

Only outgoing connections: the machine calls the hub, the hub never calls the machine.
What goes up: tickets with comments and sightings (open ones, and the latest done ones),
schedules and the runs going on now. Never run logs, prompts, job files or permissions.

`wttr hub connect <url> <token>` saves the hub in hub.json in the config folder (mode 600);
`wttr hub disconnect` removes it. While it exists, wttr serve syncs every EVERY seconds.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, TextIO

from . import __version__
from .agentcron import Client
from .board import is_hidden
from .paths import config_dir
from .storage import Store

EVERY = 15  # seconds between syncs
FULL_EVERY = 300  # push the whole board at least this often, even unchanged
DONE_KEPT = 100  # done tickets sent, newest first
TIMEOUT = 20
HUB_LIMIT = 8 * 1024 * 1024  # the hub turns away bigger bodies (hub.MAX_SYNC)


def config_path(env: Mapping[str, str] | None = None) -> Path:
    return config_dir(env) / "hub.json"


def connect(url: str, token: str, env: Mapping[str, str] | None = None) -> Path:
    if not url.startswith(("https://", "http://127.0.0.1", "http://localhost")):
        raise ValueError("use https:// (plain http only to this machine, for testing)")
    if not token.startswith("wttr_m_"):
        raise ValueError("that is not a machine token: make one with wttr hub machine add")
    path = config_path(env)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps({"url": url.rstrip("/"), "token": token}) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(data)
    os.chmod(path, 0o600)
    return path


def connected(env: Mapping[str, str] | None = None) -> dict[str, str] | None:
    try:
        data = json.loads(config_path(env).read_text())
        return {"url": str(data["url"]), "token": str(data["token"])}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def board(store: Store, client: Client) -> dict[str, Any]:
    """The snapshot a hub gets."""
    kept = store.open_and_recent_done(DONE_KEPT)
    ids = [t.id for t in kept]
    comments, sightings = store.comments_of(ids), store.sightings_of(ids)
    jobs = client.list_jobs()
    return {
        "tickets": [
            {
                **asdict(t),
                "comments": [asdict(c) for c in comments.get(t.id, [])],
                "sightings": [asdict(s) for s in sightings.get(t.id, [])],
            }
            for t in kept
        ],
        "schedules": [
            {**asdict(j), "project": j.project, "short": j.short}
            for j in jobs.jobs
            if not is_hidden(j.name)
        ],
        "running": [asdict(r) for r in jobs.running],
        "agentcron_error": jobs.error,
    }


def post(url: str, token: str, body: Mapping[str, Any]) -> Any:
    req = urllib.request.Request(  # noqa: S310 - https, or http to this machine (connect checks)
        url + "/sync", data=json.dumps(body).encode(), method="POST"
    )
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:  # noqa: S310
        return json.loads(resp.read() or b"null")


@dataclass
class Sync:
    db: Path
    client: Client
    out: TextIO
    clock: Callable[[], float] = time.monotonic
    send: Callable[[str, str, Mapping[str, Any]], Any] = post
    env: Mapping[str, str] | None = None
    _sent: str = ""
    _sent_at: float = -1e9
    _failing: bool = False
    _too_big: bool = False  # said once until the board fits again

    def once(self) -> str:
        """One sync: 'full', 'unchanged', 'off' (no hub) or 'failed'."""
        hub = connected(self.env)
        if hub is None:
            return "off"
        with Store(self.db) as store:
            snapshot = board(store, self.client)
        encoded = json.dumps(snapshot, sort_keys=True).encode()
        digest = hashlib.sha256(encoded).hexdigest()
        now = self.clock()
        full = digest != self._sent or now - self._sent_at >= FULL_EVERY
        if full and len(encoded) + 1024 > HUB_LIMIT:  # the hub would cut the push off
            if not self._too_big:
                mib = len(encoded) / 1024 / 1024
                limit = HUB_LIMIT // 1024 // 1024
                print(
                    f"hub {hub['url']}: board is {mib:.1f} MiB, over the hub's {limit} MiB"
                    " limit; not sent (fewer open tickets or comments make it fit)",
                    file=self.out,
                    flush=True,
                )
            self._too_big = self._failing = True
            return "failed"
        self._too_big = False
        body: dict[str, Any] = {"version": __version__}
        if full:
            body["board"] = snapshot
        else:
            body["unchanged"] = True
        try:
            self.send(hub["url"], hub["token"], body)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            if not self._failing:
                print(f"hub {hub['url']}: {getattr(exc, 'reason', exc)}", file=self.out, flush=True)
            self._failing = True
            return "failed"
        if self._failing:
            print(f"hub {hub['url']}: syncing again", file=self.out, flush=True)
        self._failing = False
        if full:
            self._sent, self._sent_at = digest, now
        return "full" if full else "unchanged"

    def run(self, sleep: Callable[[float], None] = time.sleep) -> None:
        while True:
            try:
                self.once()
            except Exception as exc:
                print(f"hub sync failed: {exc}", file=self.out, flush=True)
            sleep(EVERY)
