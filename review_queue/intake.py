"""Register finished files dropped into the Review Queue inbox (REVIEW_QUEUE_INBOX)."""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

from . import queue

def scan(inbox: Path | None = None, state: Path | None = None, settle_seconds: int = 3) -> int:
    inbox = inbox or queue.inbox_dir()
    state = state or queue.state_dir() / "intake.json"
    inbox.mkdir(parents=True, exist_ok=True)
    try:
        seen = json.loads(state.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        seen = {}

    candidates = []
    for path in inbox.iterdir():
        if path.name.startswith(".") or not path.is_file() or not queue.reviewable(path):
            continue
        stat = path.stat()
        if time.time() - stat.st_mtime < settle_seconds:
            continue
        signature = [stat.st_mtime_ns, stat.st_size]
        if seen.get(path.name) != signature:
            candidates.append((stat.st_mtime_ns, path, signature))

    for _, path, signature in sorted(candidates):
        # A deliberate drop into the finished-artifact inbox is the user's outcome attestation.
        queue.push(path, inbox=inbox, outcome=True)
        seen[path.name] = signature

    if candidates:
        state.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=state.parent, prefix=".intake-", suffix=".json")
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(seen, handle)
            os.replace(temporary, state)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    return len(candidates)


if __name__ == "__main__":
    count = scan()
    if count:
        print(f"queued {count} file(s)")
