import os
import time

from review_queue import intake, queue


def test_scan_registers_only_finished_new_or_changed_files(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    state = tmp_path / "state" / "review-queue" / "intake.json"
    ready = inbox / "note.png"
    ready.write_text("first")
    old = time.time() - 10
    os.utime(ready, (old, old))
    recent = inbox / "copying.html"
    recent.write_text("in progress")

    assert intake.scan(inbox, state) == 1
    assert queue.load()[0].path == str(ready)
    assert intake.scan(inbox, state) == 0

    ready.write_text("updated")
    os.utime(ready, (old + 1, old + 1))
    assert intake.scan(inbox, state) == 1
    assert len(queue.load()) == 1
    assert all(e.path != str(recent) for e in queue.load())
