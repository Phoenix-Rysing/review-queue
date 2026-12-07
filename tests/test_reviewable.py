import json

import pytest

from review_queue import artifact_hook, queue as q


def test_only_pictures_videos_pdfs_pages_and_urls_are_queued(tmp_path, monkeypatch):
    monkeypatch.setattr(q, "_url_answers_200", lambda _url: True)
    manifest = tmp_path / "queue.json"
    for name in ("shot.png", "plan.html", "demo.MP4", "clip.webm", "doc.pdf"):
        (tmp_path / name).write_text("x")
        q.push(tmp_path / name, path=manifest, outcome=name.endswith((".png", ".MP4", ".webm")))
    q.push("https://claude.ai/code/artifact/abc-123", path=manifest)
    for name in ("report.md", "notes.txt", "fix.diff", "run.log"):
        (tmp_path / name).write_text("x")
        with pytest.raises(ValueError):
            q.push(tmp_path / name, path=manifest)
    assert [e.title for e in q.load(manifest)][1:] == ["doc.pdf", "clip.webm", "demo.MP4", "plan.html", "shot.png"]
    # text entries are dropped on load
    raw = json.loads(manifest.read_text())
    raw["entries"].append({"path": str(tmp_path / "report.md"), "title": "report.md"})
    manifest.write_text(json.dumps(raw))
    assert len(q.load(manifest)) == 6


def test_hook_picks_the_published_artifact_only():
    pub = {"tool_input": {"file_path": "/x/page.html"},
           "tool_response": "Published https://claude.ai/code/artifact/9f1e-aa (private)"}
    assert artifact_hook.artifact_url(pub) == "https://claude.ai/code/artifact/9f1e-aa"
    upd = {"tool_input": {"url": "https://claude.ai/artifact/old1"}, "tool_response": ""}
    assert artifact_hook.artifact_url(upd) == "https://claude.ai/artifact/old1"
    typed = {"tool_input": {"type_url": "https://claude.ai/artifact/type9", "title": "Deck"},
             "tool_response": {"text": "from https://claude.ai/artifact/type9 made https://claude.ai/artifact/new7"}}
    assert artifact_hook.artifact_url(typed) == "https://claude.ai/artifact/new7"
    for action in ("read", "list", "open", "quickstart"):
        assert artifact_hook.artifact_url({"tool_input": {"action": action}, "tool_response": pub["tool_response"]}) is None
    assert artifact_hook.artifact_url({"tool_input": {"asset": True, "url": "https://claude.ai/artifact/a1"}}) is None


def test_archive_hides_entry_keeps_file_and_logs_it(tmp_path, monkeypatch):
    monkeypatch.setattr(q, "_url_answers_200", lambda _url: True)
    manifest = tmp_path / "queue.json"
    shot = tmp_path / "shot.png"; shot.write_text("x")
    q.push(shot, path=manifest, outcome=True)
    q.push("https://claude.ai/artifact/keep1", path=manifest)
    kept_path = q.load(manifest)[1].path
    assert q.archive(kept_path, path=manifest)
    assert [e.path for e in q.load(manifest)] == ["https://claude.ai/artifact/keep1"]
    assert shot.exists()
    assert json.loads((tmp_path / "archive.json").read_text())[0]["path"] == kept_path
    assert not q.archive(kept_path, path=manifest)
