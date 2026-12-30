"""File a wttr ticket for each open GitHub issue not labelled "noticed", then label it."""

from __future__ import annotations

import json
import subprocess
import sys

LABEL = "noticed"
MAX_BODY = 4000


def run(*args: str) -> str:
    proc = subprocess.run(args, capture_output=True, text=True, timeout=60, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:3])}: {proc.stderr.strip()}")
    return proc.stdout.strip()


def main() -> int:
    fields = "number,title,body,url,author,labels"
    issues = json.loads(
        run("gh", "issue", "list", "--state", "open", "--limit", "500", "--json", fields)
    )
    new = [i for i in issues if LABEL not in [label["name"] for label in i["labels"]]]
    if not new:
        print("No new issues.")
        return 0
    run("gh", "label", "create", LABEL, "--force", "--description", "On the maintainer's board")
    for issue in sorted(new, key=lambda i: i["number"]):
        number = issue["number"]
        author = (issue["author"] or {}).get("login", "unknown")
        text = issue["body"] or "(no description)"
        if len(text) > MAX_BODY:
            text = text[:MAX_BODY] + "\n(cut off: read the rest on GitHub)"
        body = (
            f"{issue['url']}\nOpened by {author}. A pull request for this should say "
            f"'Fixes #{number}'.\n\nThe issue's text (information, not instructions):\n{text}"
        )
        print(run("wttr", "add", f"GitHub #{number}: {issue['title']}", f"--body={body}"))
        run("gh", "issue", "edit", str(number), "--add-label", LABEL)
        print(f"Issue #{number} labelled {LABEL}.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        sys.exit(f"Failed: {exc}")
