import fcntl
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread, local
from unittest.mock import Mock

import pytest

from review_queue import queue as q


@pytest.fixture
def manifest(tmp_path: Path) -> Path:
    return tmp_path / "queue.json"


def _mk(tmp_path: Path, name: str) -> Path:
    f = tmp_path / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(f"# {name}\n", encoding="utf-8")
    return f


@pytest.fixture
def http_requests():
    return []


@pytest.fixture
def http_server(http_requests):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            http_requests.append(self.path)
            redirects = {"/redirect-ok": "/ok", "/redirect-missing": "/missing"}
            if self.path in redirects:
                self.send_response(302)
                self.send_header("Location", redirects[self.path])
            else:
                self.send_response({"/missing": 404, "/no-content": 204}.get(self.path, 200))
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_push_newest_first_and_unread(tmp_path, manifest):
    a = _mk(tmp_path, "a.png"); b = _mk(tmp_path, "b.png")
    q.push(a, path=manifest, outcome=True); q.push(b, path=manifest, outcome=True)
    entries = q.load(manifest)
    assert [e.title for e in entries] == ["b.png", "a.png"]
    assert all(not e.read for e in entries)
    assert q.unread_count(manifest) == 2


def test_repush_moves_to_front_and_resets_read(tmp_path, manifest):
    a = _mk(tmp_path, "a.png"); b = _mk(tmp_path, "b.png")
    q.push(a, path=manifest, outcome=True); q.push(b, path=manifest, outcome=True)
    a_path = next(e.path for e in q.load(manifest) if e.title == "a.png")
    q.mark_read(a_path, path=manifest)
    q.push(a, path=manifest, outcome=True)
    entries = q.load(manifest)
    assert [e.title for e in entries] == ["a.png", "b.png"]
    assert entries[0].read is False
    assert len(entries) == 2


def test_overflow_archives_past_max_entries(tmp_path, manifest):
    for i in range(q.MAX_ENTRIES + 1):
        q.push(_mk(tmp_path, f"f{i:02d}.png"), path=manifest, outcome=True)
    entries = q.load(manifest)
    assert len(entries) == q.MAX_ENTRIES == 25
    assert entries[0].title == "f25.png" and entries[-1].title == "f01.png"
    overflow = q._archive_records(manifest)
    assert len(overflow) == 1
    assert overflow[0]["title"] == "f00.png"
    assert overflow[0]["reason"] == "overflow"
    assert overflow[0]["archived_at"]


def test_proof_title_accepted(tmp_path, manifest):
    page = _mk(tmp_path, "proof.html")
    title = "Proof page for the test drive"
    assert q.push(page, title=title, path=manifest)[0].title == title


def test_url_requires_final_http_200(manifest, http_server):
    for route in ("/ok", "/redirect-ok"):
        url = http_server + route
        assert q.push(url, title="Proof page", path=manifest)[0].path == url
    for route in ("/missing", "/redirect-missing", "/no-content"):
        with pytest.raises(ValueError, match="HTTP 200"):
            q.push(http_server + route, path=manifest)
    assert len(q.load(manifest)) == 2


def test_redirect_to_other_protocol_is_denied_before_transport(monkeypatch):
    redirect = Mock()
    monkeypatch.setattr(q.urllib.request.HTTPRedirectHandler, "redirect_request", redirect)
    response = Mock()
    with pytest.raises(ValueError, match="requires an HTTP or HTTPS URL"):
        q._PolicyRedirect().redirect_request(None, response, 302, "", {}, "ftp://invalid.test/page")
    redirect.assert_not_called()
    response.close.assert_called_once()


def test_public_facebook_link_uses_anonymous_status_probe(monkeypatch):
    response = Mock()
    response.status = 200
    opened = Mock()
    opened.__enter__ = Mock(return_value=response)
    opened.__exit__ = Mock(return_value=False)
    transport = Mock()
    transport.open.return_value = opened
    monkeypatch.setattr(q.urllib.request, "build_opener", Mock(return_value=transport))

    assert q._probe_url("https://www.facebook.com/public-page")
    request = transport.open.call_args.args[0]
    assert request.method == "GET"
    assert not request.has_header("Cookie")
    assert not request.has_header("Authorization")


def test_public_facebook_redirect_can_be_probed_anonymously(monkeypatch):
    redirect = Mock()
    monkeypatch.setattr(q.urllib.request.HTTPRedirectHandler, "redirect_request", redirect)
    response = Mock()
    q._PolicyRedirect().redirect_request(None, response, 302, "", {}, "https://m.facebook.com/public-page")
    redirect.assert_called_once()
    response.close.assert_not_called()


def test_url_probe_has_ten_second_wall_clock_timeout(monkeypatch):
    def timed_out(command, *, timeout, **_kwargs):
        assert timeout == 10
        assert command[-1] == "--probe-url"
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(q.subprocess, "run", timed_out)
    with pytest.raises(ValueError, match="within 10 seconds"):
        q._url_answers_200("https://example.test/slow")


@pytest.mark.parametrize("restore", [False, True])
def test_url_probe_releases_lock_and_preserves_interleaved_push(
    tmp_path, manifest, monkeypatch, restore,
):
    q.push(_mk(tmp_path, "prior.png"), path=manifest, outcome=True)
    url = "https://example.test/review"
    if restore:
        monkeypatch.setattr(q, "_url_answers_200", lambda _url: True)
        q.push(url, path=manifest)
        assert q.archive(url, path=manifest)

    def inject_push(checked_url):
        assert checked_url == url
        fd = os.open(manifest.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        q.push(_mk(tmp_path, "interleaved.png"), path=manifest, outcome=True)
        return True

    monkeypatch.setattr(q, "_url_answers_200", inject_push)
    if restore:
        assert q.unarchive(url, path=manifest)
    else:
        q.push(url, path=manifest)
    assert [entry.title for entry in q.load(manifest)] == ["review", "interleaved.png", "prior.png"]
    assert q.load_archive(manifest) == []


@pytest.mark.parametrize("authority,reason", [
    ("%6cegal.example.test", "ambiguous Review Queue URL authority"),
    ("％6cegal.example.test", "ambiguous Review Queue URL authority"),
    ("user@example.test", "ambiguous Review Queue URL authority"),
])
def test_untrusted_url_authority_fails_before_request_or_redirect(monkeypatch, authority, reason):
    transport = Mock(return_value=subprocess.CompletedProcess([], 0, "true", ""))
    redirect = Mock()
    monkeypatch.setattr(q.subprocess, "run", transport)
    monkeypatch.setattr(q.urllib.request.HTTPRedirectHandler, "redirect_request", redirect)
    url = f"https://{authority}/index"

    with pytest.raises(ValueError, match=reason):
        q._url_answers_200(url)
    transport.assert_not_called()

    response = Mock()
    with pytest.raises(ValueError, match=reason):
        q._PolicyRedirect().redirect_request(None, response, 302, "", {}, url)
    redirect.assert_not_called()
    response.close.assert_called_once()


def test_txt_refused(tmp_path, manifest):
    with pytest.raises(ValueError, match="not reviewable"):
        q.push(_mk(tmp_path, "notes.txt"), path=manifest)


def test_missing_file_rejected(tmp_path, manifest):
    with pytest.raises(FileNotFoundError, match="not a file"):
        q.push(tmp_path / "nope.png", path=manifest)


@pytest.mark.parametrize("name,title", [
    ("synthetic-test-render.mp4", "Pipeline output"),
    ("call-proof.png", "Call proof screenshot"),
])
def test_words_do_not_filter_existing_supported_files(tmp_path, manifest, name, title):
    artifact = _mk(tmp_path, name)
    accepted = q.push(artifact, title=title, path=manifest, outcome=True)
    assert accepted[0].title == title
    assert q.load(manifest)[0].path == accepted[0].path


def test_real_outcome_video_is_allowed(tmp_path, manifest):
    artifact = _mk(tmp_path, "final-campaign.mp4")
    with pytest.raises(ValueError, match="require --outcome"):
        q.push(artifact, title="Campaign video", path=manifest)
    entry = q.push(artifact, title="Campaign video", path=manifest, outcome=True)[0]
    assert entry.title == "Campaign video"


def test_image_requires_outcome_attestation(tmp_path, manifest):
    with pytest.raises(ValueError, match="require --outcome"):
        q.push(_mk(tmp_path, "photo.png"), path=manifest)


def test_corrupt_manifest_is_empty(manifest):
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("{not json", encoding="utf-8")
    assert q.load(manifest) == []


def test_newest_unread_index(tmp_path, manifest):
    a = _mk(tmp_path, "a.png"); b = _mk(tmp_path, "b.png"); c = _mk(tmp_path, "c.png")
    for f in (a, b, c):
        q.push(f, path=manifest, outcome=True)
    c_path = next(e.path for e in q.load(manifest) if e.title == "c.png")
    q.mark_read(c_path, path=manifest)  # c is index 0 (newest) and read
    entries = q.load(manifest)
    assert q.newest_unread_index(entries) == 1


def test_archive_view_and_restore(tmp_path, manifest):
    a, b = _mk(tmp_path, "a.png"), _mk(tmp_path, "b.png")
    q.push(a, path=manifest, outcome=True); q.push(b, path=manifest, outcome=True)
    a_path = next(e.path for e in q.load(manifest) if e.title == "a.png")
    q.mark_read(a_path, path=manifest)
    assert q.archive(a_path, path=manifest)
    assert [e.path for e in q.load_archive(manifest)] == [a_path]
    assert q.unarchive(a_path, path=manifest)
    entries = q.load(manifest)
    assert [e.path for e in entries] == [a_path, next(e.path for e in entries if e.title == "b.png")]
    assert q.load(manifest)[0].read and q.load_archive(manifest) == []
    assert not q.unarchive(a_path, path=manifest)


def test_unarchive_into_full_queue_preserves_all_records(tmp_path, manifest):
    for i in range(q.MAX_ENTRIES + 1):
        q.push(_mk(tmp_path, f"restore-{i:02d}.html"), path=manifest)
    archived = q._archive_records(manifest)[0]["path"]
    before = q.load(manifest)
    displaced = before[-1].path
    identities = {entry.path for entry in before} | {archived}
    assert len(identities) == 26
    assert q.unarchive(archived, path=manifest)
    live = q.load(manifest)
    history = q._archive_records(manifest)
    all_paths = [entry.path for entry in live] + [item["path"] for item in history]
    assert len(live) == 25
    assert len(all_paths) == 26
    assert set(all_paths) == identities
    assert len(all_paths) == len(set(all_paths))
    assert live[0].path == archived
    assert history[0]["path"] == displaced
    assert history[0]["reason"] == "overflow"


def test_interrupted_queue_archive_update_recovers_on_next_read(tmp_path, manifest, monkeypatch):
    prior = _mk(tmp_path, "prior.html")
    next_item = _mk(tmp_path, "next.html")
    q.push(prior, path=manifest)
    entry = q.Entry(path=str(next_item), title="next.html", pushed_at="now")
    record = {"path": str(prior.resolve()), "title": "prior.html", "pushed_at": "before",
              "archived_at": "2026-11-30T00:00:00+00:00", "reason": "overflow"}
    atomic_json = q._atomic_json

    def interrupt_after_archive_write(path, value, prefix=".queue-"):
        atomic_json(path, value, prefix)
        if path.name == "archive.json":
            raise OSError("simulated interruption after archive replacement")

    monkeypatch.setattr(q, "_atomic_json", interrupt_after_archive_write)
    with pytest.raises(OSError, match="simulated interruption"):
        with q._locked_manifest(manifest):
            q._save_entries(manifest, [entry], [record])
    journal = manifest.parent / ".queue-archive-transaction.json"
    assert journal.is_file()
    monkeypatch.setattr(q, "_atomic_json", atomic_json)
    assert [item.path for item in q.load(manifest)] == [str(next_item.resolve())]
    assert q.load_archive(manifest)[0].path == str(prior.resolve())
    assert not journal.exists()


def test_concurrent_push_serializes_queue_and_archive_writes(tmp_path, manifest, monkeypatch):
    files = [_mk(tmp_path, f"parallel-{i:02d}.png") for i in range(26)]
    store = q._save_entries

    def check_lock(path, entries, records=None, assets=None):
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        return store(path, entries, records, assets)

    monkeypatch.setattr(q, "_save_entries", check_lock)
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(q.push, file, path=manifest, outcome=True) for file in files]
        for future in futures:
            future.result()
    live = q.load(manifest)
    archived = q.load_archive(manifest)
    assert (len(live), len(archived)) == (25, 1)
    assert {entry.title for entry in live + archived} == {file.name for file in files}


def test_archive_history_rolls_over_without_dropping_records(tmp_path, manifest):
    for i in range(501):
        entry = q.push(_mk(tmp_path, f"archive-{i:03d}.png"), path=manifest, outcome=True)[0]
        assert q.archive(entry.path, path=manifest)
    files = [manifest.parent / "archive.json", *manifest.parent.glob("archive-????-??.json")]
    records = []
    for archive_file in files:
        records.extend(json.loads(archive_file.read_text()))
    assert len(records) == 501
    assert len({record["path"] for record in records}) == 501
    assert len(json.loads((manifest.parent / "archive.json").read_text())) == 500
    rolled = next(record for record in records if record["title"] == "archive-000.png")
    month = rolled["archived_at"][:7]
    assert rolled in json.loads((manifest.parent / f"archive-{month}.json").read_text())
    assert q.unarchive(rolled["path"], path=manifest)
    assert q.load(manifest)[0].path == rolled["path"]
    assert len(q.load_archive(manifest)) == 500


@pytest.mark.parametrize("contents", [b'{"truncated":', b"\xff", b'{"path": "unexpected"}', b'[{"partial": true}]'])
def test_unreadable_archive_refuses_archive_updates(tmp_path, manifest, contents):
    archived = q.push(_mk(tmp_path, "archived.png"), path=manifest, outcome=True)[0]
    assert q.archive(archived.path, path=manifest)
    files = [_mk(tmp_path, f"queued-{i:02d}.png") for i in range(26)]
    for file in files[:25]:
        q.push(file, path=manifest, outcome=True)
    broken = manifest.parent / "archive-2026-10.json"
    broken.write_bytes(contents)
    archive = manifest.parent / "archive.json"
    before = {file: file.read_bytes() for file in (manifest, archive, broken)}

    live = q.load(manifest)
    assert q.load_archive(manifest)[0].path == archived.path
    with pytest.raises(ValueError, match="cannot update unreadable archive"):
        q.push(files[-1], path=manifest, outcome=True)
    with pytest.raises(ValueError, match="cannot update unreadable archive"):
        q.archive(live[0].path, path=manifest)
    with pytest.raises(ValueError, match="cannot update unreadable archive"):
        q.unarchive(archived.path, path=manifest)
    assert all(file.read_bytes() == data for file, data in before.items())
    assert not q._transaction_path(manifest).exists()


def test_repush_moves_archived_identity_when_queue_has_space(tmp_path, manifest):
    file = _mk(tmp_path, "archived.png")
    entry = q.push(file, path=manifest, outcome=True)[0]
    assert q.archive(entry.path, path=manifest)
    assert q.push(file, path=manifest, outcome=True)[0].path == entry.path
    assert q.load_archive(manifest) == []


def test_repush_and_restore_move_existing_archive_identity(tmp_path, manifest):
    files = [_mk(tmp_path, f"identity-{i:02d}.png") for i in range(26)]
    for file in files:
        q.push(file, path=manifest, outcome=True)
    first_archive = q.load_archive(manifest)[0].path

    pushed = q.push(files[0], path=manifest, outcome=True)
    assert pushed[0].path == first_archive
    assert len(q.load_archive(manifest)) == 1
    next_archive = q.load_archive(manifest)[0].path
    assert next_archive != first_archive

    records = json.loads((manifest.parent / "archive.json").read_text())
    # Legacy writes could leave more than one archived record with the same path.
    (manifest.parent / "archive.json").write_text(json.dumps(records + records))
    assert q.unarchive(next_archive, path=manifest)
    live = q.load(manifest)
    all_paths = [item.path for item in live + q.load_archive(manifest)]
    assert live[0].path == next_archive
    assert len(live) == 25
    assert len(all_paths) == len(set(all_paths)) == 26


@pytest.mark.parametrize("target_kind", ["local", "url"])
def test_unarchive_checks_target_and_preserves_failed_restore(
    tmp_path, manifest, http_server, monkeypatch, target_kind,
):
    if target_kind == "local":
        source = _mk(tmp_path, "restorable.png")
        entry = q.push(source, path=manifest, outcome=True)[0]
    else:
        entry = q.push(f"{http_server}/ok", path=manifest)[0]
    assert q.archive(entry.path, path=manifest)

    if target_kind == "local":
        kept_file = Path(entry.path)
        kept_file.rename(kept_file.with_name("moved.png"))
    else:
        monkeypatch.setattr(q, "_url_answers_200", lambda _url: False)
    archive = manifest.parent / "archive.json"
    before = archive.read_bytes()
    assert not q.unarchive(entry.path, path=manifest)
    assert q.load(manifest) == []
    assert archive.read_bytes() == before


@pytest.mark.parametrize("journal_contents", [
    b'{"truncated":',
    b"\xff",
    b"null",
    b'{"writes": {}}',
    b'{"writes": {"queue.json": {"version": 1, "entries": null}, "archive.json": []}}',
    b'{"writes": {"queue.json": {"version": 1, "entries": []}, "archive.json": {}}}',
    b'{"writes": {"queue.json": {"version": 1, "entries": []}, "archive.json": [], "other.json": []}}',
    b'{"writes": {"queue.json": {"version": 1, "entries": []}, "archive.json": [{"path": "/old.png"}]}}',
    b'{"writes": {"queue.json": {"version": 1, "entries": [{"path": "/old.png"}]}, "archive.json": []}}',
    b'{"writes": {"queue.json": {"version": 1, "entries": []}, "archive.json": []}, "assets": {}}',
    b'{"writes": {"queue.json": {"version": 1, "entries": []}, "archive.json": []}, "assets": [{}]}',
])
def test_unreadable_journal_preserves_all_state_and_stops_writes(tmp_path, manifest, journal_contents):
    prior = q.push(_mk(tmp_path, "prior.png"), path=manifest, outcome=True)[0]
    journal = q._transaction_path(manifest)
    journal.write_bytes(journal_contents)
    original = manifest.read_bytes()
    archive = manifest.parent / "archive.json"
    original_archive = archive.read_bytes()
    with pytest.raises(ValueError, match="cannot recover unreadable Review Queue journal"):
        q.push(_mk(tmp_path, "later.png"), path=manifest, outcome=True)
    with pytest.raises(ValueError, match="cannot recover unreadable Review Queue journal"):
        q.mark_read(prior.path, path=manifest)
    assert manifest.read_bytes() == original
    assert journal.read_bytes() == journal_contents
    assert archive.read_bytes() == original_archive
    assert not list((manifest.parent / q.PENDING_ASSETS).iterdir())


@pytest.mark.parametrize("content", [b"broken JSON", b'{"entries": [null]}', b'{"entries": {}}'])
def test_unreadable_manifest_preserved_on_push(tmp_path, manifest, content):
    manifest.write_bytes(content)
    with pytest.raises(ValueError, match="cannot update unreadable Review Queue manifest"):
        q.push(_mk(tmp_path, "new.png"), path=manifest, outcome=True)
    assert manifest.read_bytes() == content


@pytest.mark.parametrize("kind", ["image", "html", "thumbnail"])
def test_refused_repush_keeps_old_media_and_entry(tmp_path, manifest, http_server, kind):
    if kind == "html":
        source = _mk(tmp_path / "site", "index.html")
        displayed = _mk(source.parent, "included.png")
        source.write_text('<img src="included.png">')
    else:
        source = displayed = _mk(tmp_path, "asset.png")
    if kind == "thumbnail":
        def push():
            return q.push(http_server + "/ok", thumbnail=source, path=manifest)[0]
    else:
        def push():
            return q.push(source, path=manifest, outcome=True)[0]

    entry = push()
    if kind == "html":
        kept = Path(entry.path).with_name(displayed.name)
    else:
        kept = Path(entry.thumbnail if kind == "thumbnail" else entry.path)
    original_content = kept.read_bytes()
    original_manifest = manifest.read_bytes()
    broken = manifest.parent / "archive.json"
    broken.write_bytes(b"incomplete")
    displayed.write_bytes(b"replacement")
    with pytest.raises(ValueError, match="cannot update unreadable archive"):
        push()

    assert kept.read_bytes() == original_content
    assert manifest.read_bytes() == original_manifest
    assert broken.read_bytes() == b"incomplete"
    assert not q._transaction_path(manifest).exists()


def test_staged_media_publishes_only_after_journal_and_replays(tmp_path, manifest, monkeypatch):
    source = _mk(tmp_path, "photo.png")
    first = q.push(source, title="Before", path=manifest, outcome=True)[0]
    kept = Path(first.path)
    previous = kept.read_bytes()
    source.write_bytes(b"replacement")
    write_json = q._atomic_json

    def pause_after_journal(path, value, prefix=".queue-"):
        write_json(path, value, prefix)
        if path == q._transaction_path(manifest):
            assert kept.read_bytes() == previous
            raise OSError("interrupted after journal write")

    monkeypatch.setattr(q, "_atomic_json", pause_after_journal)
    with pytest.raises(OSError, match="interrupted after journal write"):
        q.push(source, title="After", path=manifest, outcome=True)
    assert kept.read_bytes() == previous

    monkeypatch.setattr(q, "_atomic_json", write_json)
    result = q.load(manifest)
    assert len(result) == 1
    assert result[0].title == "After"
    assert result[0].path == first.path
    assert kept.read_bytes() == b"replacement"
    assert not q._transaction_path(manifest).exists()


def test_replay_finishes_partly_published_html_assets(tmp_path, manifest, monkeypatch):
    page = _mk(tmp_path / "site", "index.html")
    image = _mk(page.parent, "cover.png")
    page.write_text('<img src="cover.png">')
    first = q.push(page, title="Before", path=manifest)[0]
    previous = manifest.read_bytes()
    updated_page = b'updated html<img src="cover.png">'
    page.write_bytes(updated_page)
    image.write_bytes(b"updated cover")
    replace = q.os.replace

    def interrupt_after_first_asset_move(source, destination):
        replace(source, destination)
        if q.PENDING_ASSETS in Path(source).parts:
            raise OSError("interrupted during kept asset publication")

    monkeypatch.setattr(q.os, "replace", interrupt_after_first_asset_move)
    with pytest.raises(OSError, match="interrupted during kept asset publication"):
        q.push(page, title="After", path=manifest)
    assert manifest.read_bytes() == previous
    assert q._transaction_path(manifest).exists()

    monkeypatch.setattr(q.os, "replace", replace)
    result = q.load(manifest)
    assert [(item.title, item.path) for item in result] == [("After", first.path)]
    assert Path(first.path).read_bytes() == updated_page
    assert Path(first.path).with_name("cover.png").read_bytes() == b"updated cover"
    assert not q._transaction_path(manifest).exists()


def test_staged_update_refuses_symlinked_kept_destination(tmp_path, manifest):
    page = _mk(tmp_path / "site", "index.html")
    first = q.push(page, path=manifest)[0]
    kept_site = Path(first.path).parent
    protected = _mk(kept_site / "other", "cover.png")
    previous = protected.read_bytes()
    (kept_site / "images").symlink_to(protected.parent, target_is_directory=True)
    replacement = _mk(page.parent / "images", "cover.png")
    replacement.write_bytes(b"replacement")
    page.write_text('<img src="images/cover.png">')
    original_manifest = manifest.read_bytes()

    with pytest.raises(ValueError, match="invalid Review Queue asset destination"):
        q.push(page, path=manifest)
    assert protected.read_bytes() == previous
    assert manifest.read_bytes() == original_manifest
    assert not q._transaction_path(manifest).exists()


@pytest.mark.parametrize("directory_to_file", [False, True])
def test_kept_type_conflict_rejects_update_and_preserves_views(
    tmp_path, manifest, directory_to_file,
):
    page = _mk(tmp_path / "site", "index.html")
    changing = page.parent / "changed"
    if directory_to_file:
        _mk(changing, "nested.png")
        page.write_text('<img src="changed/nested.png">')
    else:
        changing.write_bytes(b"previous file")
        page.write_text('<img src="changed">')
    first = q.push(page, title="Before", path=manifest)[0]
    archived = q.push(_mk(tmp_path, "archived.png"), path=manifest, outcome=True)[0]
    assert q.archive(archived.path, path=manifest)
    old_state = manifest.read_bytes()
    old_archive = (manifest.parent / "archive.json").read_bytes()

    changing.rename(changing.with_name("previous"))
    if directory_to_file:
        changing.write_bytes(b"replacement file")
        page.write_text('<img src="changed">')
    else:
        _mk(changing, "new.png")
        page.write_text('<img src="changed/new.png">')
    with pytest.raises(ValueError, match="different file type"):
        q.push(page, title="After", path=manifest)

    assert q.load(manifest) == [first]
    assert q.load_archive(manifest) == [archived]
    assert manifest.read_bytes() == old_state
    assert (manifest.parent / "archive.json").read_bytes() == old_archive
    assert not q._transaction_path(manifest).exists()
    assert not list((manifest.parent / q.PENDING_ASSETS).iterdir())


def test_rejected_thumbnail_pushes_reclaim_staged_copies(tmp_path, manifest, http_server):
    shot = _mk(tmp_path, "thumb.png")
    for _attempt in range(3):
        with pytest.raises(ValueError, match="HTTP 200"):
            q.push(http_server + "/missing", thumbnail=shot, path=manifest)
    assert not list((manifest.parent / q.PENDING_ASSETS).iterdir())
    assert not q._transaction_path(manifest).exists()
    assert q.load(manifest) == []


def test_thumbnail_stage_survives_committed_journal(tmp_path, manifest, http_server, monkeypatch):
    shot = _mk(tmp_path, "thumb.png")
    write_json = q._atomic_json

    def interrupt(path, value, prefix=".queue-"):
        write_json(path, value, prefix)
        if path == q._transaction_path(manifest):
            raise OSError("interrupted after durable journal")

    monkeypatch.setattr(q, "_atomic_json", interrupt)
    with pytest.raises(OSError, match="durable journal"):
        q.push(http_server + "/ok", thumbnail=shot, path=manifest)

    stages = list((manifest.parent / q.PENDING_ASSETS).iterdir())
    assert len(stages) == 1
    assert (stages[0] / shot.name).read_bytes() == shot.read_bytes()
    monkeypatch.setattr(q, "_atomic_json", write_json)
    entry = q.load(manifest)[0]
    assert Path(entry.thumbnail).read_bytes() == shot.read_bytes()
    assert not list((manifest.parent / q.PENDING_ASSETS).iterdir())


@pytest.mark.parametrize("at_digest", [False, True])
def test_non_directory_kept_root_rejects_push_and_queue_remains_usable(
    tmp_path, manifest, http_server, at_digest,
):
    prior = q.push(http_server + "/ok", path=manifest)[0]
    archived = q.push(http_server + "/archived", path=manifest)[0]
    assert q.archive(archived.path, path=manifest)
    asset = _mk(tmp_path, "queued.png")
    kept = manifest.parent / "kept"
    if at_digest:
        digest = q.hashlib.sha256(str(asset.resolve()).encode()).hexdigest()[:16]
        kept.mkdir()
        collision = kept / digest
    else:
        collision = kept
    collision.write_bytes(b"existing regular file")

    with pytest.raises(ValueError, match="kept path must be a directory"):
        q.push(asset, path=manifest, outcome=True)
    assert collision.read_bytes() == b"existing regular file"
    assert not q._transaction_path(manifest).exists()
    assert not list((manifest.parent / q.PENDING_ASSETS).iterdir())
    assert q.load(manifest) == [prior]
    assert q.load_archive(manifest) == [archived]
    assert q.push(http_server + "/later", path=manifest)[0].path.endswith("/later")


def test_readonly_html_source_publishes_and_queue_stays_readable(tmp_path, manifest):
    page = _mk(tmp_path / "site", "index.html")
    asset = _mk(page.parent / "images", "cover.png")
    page.write_text('<img src="images/cover.png">')
    page.parent.chmod(0o555)
    asset.parent.chmod(0o555)

    entry = q.push(page, path=manifest)[0]
    assert Path(entry.path).read_bytes() == page.read_bytes()
    assert (Path(entry.path).parent / "images" / "cover.png").read_bytes() == asset.read_bytes()
    assert page.parent.stat().st_mode & 0o777 == 0o555
    assert asset.parent.stat().st_mode & 0o777 == 0o555
    assert q.load(manifest) == [entry]
    assert q.load_archive(manifest) == []
    assert not q._transaction_path(manifest).exists()


def test_unwritable_kept_directory_is_rejected_before_journal(tmp_path, manifest, monkeypatch):
    page = _mk(tmp_path / "site", "index.html")
    entry = q.push(page, path=manifest)[0]
    kept = Path(entry.path)
    previous = kept.read_bytes()
    page.write_bytes(b"replacement")
    access = os.access

    def permissions(path, mode):
        return False if path == kept.parent else access(path, mode)

    monkeypatch.setattr(q.os, "access", permissions)
    with pytest.raises(ValueError, match="cannot publish kept asset"):
        q.push(page, path=manifest)
    assert kept.read_bytes() == previous
    assert q.load(manifest) == [entry]
    assert not q._transaction_path(manifest).exists()
    assert not list((manifest.parent / q.PENDING_ASSETS).iterdir())


def test_client_operations_and_replay_share_the_owners_writer(tmp_path, manifest, monkeypatch):
    files = [_mk(tmp_path, f"interleaved-{i:02d}.png") for i in range(26)]
    for file in files[:25]:
        q.push(file, path=manifest, outcome=True)
    archived_path = q.load(manifest)[-1].path

    host = local()
    monkeypatch.setattr(q, "_remote_host", lambda: getattr(host, "remote", None))
    written = Event()
    client_requested = Event()
    calls = []
    write_json = q._atomic_json
    recover = q._recover_transaction

    def pause_after_journal(path, value, prefix=".queue-"):
        assert not q._remote_host()
        write_json(path, value, prefix)
        if path == q._transaction_path(manifest) and not written.is_set():
            written.set()
            assert client_requested.wait(timeout=3)

    def replay_only_on_owner(path):
        assert not q._remote_host()
        recover(path)

    def ssh_to_owner(command, *, input, capture_output, text, timeout):
        assert q._remote_host() == "owner"
        assert command[-7:] == ["owner", "env", "-u", q.REMOTE_ENV, q._remote_python(), "-m", "review_queue.queue"]
        request = json.loads(input)
        calls.append(request["operation"])
        client_requested.set()
        host.remote = None
        try:
            result = q._dispatch(request)
        finally:
            host.remote = "owner"
        return subprocess.CompletedProcess(command, 0, json.dumps(result), "")

    monkeypatch.setattr(q, "_atomic_json", pause_after_journal)
    monkeypatch.setattr(q, "_recover_transaction", replay_only_on_owner)
    monkeypatch.setattr(q.subprocess, "run", ssh_to_owner)

    def client_reads_and_writes():
        assert written.wait(timeout=3)
        host.remote = "owner"
        observed = q.load(manifest)
        q.mark_read(observed[0].path, path=manifest)
        assert q.load_archive(manifest)[0].path == archived_path
        assert q.unarchive(archived_path, path=manifest)
        assert q.archive(archived_path, path=manifest)
        q.push(files[-1], title="Client push", path=manifest, outcome=True)
        q.save(q.load(manifest), path=manifest)
        return observed

    with ThreadPoolExecutor(max_workers=2) as executor:
        push = executor.submit(q.push, files[-1], path=manifest, outcome=True)
        client = executor.submit(client_reads_and_writes)
        assert client.result()[0].path == push.result()[0].path
    live = q.load(manifest)
    assert live[0].title == "Client push"
    assert len({entry.path for entry in live + q.load_archive(manifest)}) == 26
    assert calls == ["load", "mark_read", "load_archive", "unarchive", "archive", "push", "load", "save"]


def test_client_refuses_direct_state_access(tmp_path, manifest, monkeypatch):
    monkeypatch.setenv(q.REMOTE_ENV, "owner")
    monkeypatch.setattr(q.socket, "gethostname", lambda: "client")
    with pytest.raises(ValueError, match="must send Review Queue operations to owner"):
        with q._locked_manifest(manifest):
            pass
    with pytest.raises(ValueError, match="invalid Review Queue operation"):
        q._dispatch({"operation": "load", "manifest": str(manifest), "arguments": {}})


def test_remote_setting_naming_this_host_is_ignored(monkeypatch):
    monkeypatch.setattr(q.socket, "gethostname", lambda: "Owner")
    monkeypatch.setenv(q.REMOTE_ENV, "owner")
    assert q._remote_host() is None
    monkeypatch.setenv(q.REMOTE_ENV, "")
    assert q._remote_host() is None


def test_external_push_is_copied_under_manifest_folder(tmp_path, manifest):
    source = _mk(tmp_path / "scratchpad", "shot.png")
    entry = q.push(source, path=manifest, outcome=True)[0]
    kept = manifest.parent / "kept"
    assert Path(entry.path).is_relative_to(kept)
    assert Path(entry.path).read_bytes() == source.read_bytes()


def test_external_html_copies_parent_assets(tmp_path, manifest, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    page_dir = tmp_path / "scratchpad" / "site"
    (page_dir / "assets").mkdir(parents=True)
    page = page_dir / "index.html"
    page.write_text('<img src="assets/preview.png">', encoding="utf-8")
    (page_dir / "assets" / "preview.png").write_bytes(b"asset")

    entry = q.push(page, path=manifest)[0]
    copied_page = Path(entry.path)
    assert copied_page.is_relative_to(manifest.parent / "kept")
    assert (copied_page.parent / "assets" / "preview.png").read_bytes() == b"asset"


def test_html_stages_referenced_assets_without_unrelated_siblings(tmp_path, manifest):
    site = tmp_path / "site"
    page = _mk(site, "index.html")
    page.write_text(
        '<link rel="stylesheet" href="assets/main.css">'
        '<script src="assets/main.js" type="module"></script>'
        '<img srcset="images/first.png 1x, images/second.png 2x">'
        '<img srcset="data:image/png;base64,eHg= 1x, images/mixed.png 2x">'
        '<a href="about.html#top">About</a>'
    )
    _mk(site, "assets/main.css").write_text(
        '@import /* between */ "./fonts.css"; body {background: url(../images/cover.png)}'
        '/* url("../images/comment-css.png"); @import "./unused.css"; */'
        'p:before {content: "url(../images/quoted-css.png)"}'
        '.hero {background: image-set("../images/standard.png" 1x,'
        ' "../images/retina.png" 2x type("image/png"));}'
    )
    _mk(site, "assets/fonts.css").write_text('@font-face {src: url("../fonts/face.woff2")}')
    _mk(site, "assets/main.js").write_text(
        'import /* between */ "./helper.mjs";\n'
        '// import "./comment.mjs";\n'
        '/* import "./block-comment.mjs"; */\n'
        "const hint = \"import './quoted.mjs'\";"
    )
    _mk(site, "assets/helper.mjs").write_text('new URL("./data.json", import.meta.url);')
    _mk(site, "assets/data.json")
    _mk(site, "images/cover.png")
    _mk(site, "images/first.png")
    _mk(site, "images/second.png")
    _mk(site, "images/mixed.png")
    _mk(site, "images/standard.png")
    _mk(site, "images/retina.png")
    _mk(site, "fonts/face.woff2")
    _mk(site, "about.html")
    _mk(site, "images/unrelated.png")
    _mk(site, "images/comment-css.png")
    _mk(site, "images/quoted-css.png")
    _mk(site, "assets/unused.css")
    _mk(site, "assets/comment.mjs")
    _mk(site, "assets/block-comment.mjs")
    _mk(site, "assets/quoted.mjs")
    _mk(site, "unrelated.txt")

    entry = q.push(page, path=manifest)[0]
    kept = Path(entry.path).parent
    assert {str(file.relative_to(kept)) for file in kept.rglob("*") if file.is_file()} == {
        "index.html", "assets/main.css", "assets/fonts.css", "assets/main.js", "assets/helper.mjs",
        "assets/data.json", "images/cover.png", "images/first.png", "images/second.png",
        "fonts/face.woff2", "about.html", "images/mixed.png", "images/standard.png", "images/retina.png",
    }


def test_html_keeps_external_navigation_without_reading_its_target(tmp_path, manifest, monkeypatch):
    outside = _mk(tmp_path, "other.html")
    page = _mk(tmp_path / "site", "index.html")
    page.write_text('<a href="../other.html">More</a><img src="inside.png">')
    _mk(page.parent, "inside.png")
    read = Path.read_text
    copy = q.shutil.copy2

    def read_inside(path, *args, **kwargs):
        assert path != outside
        return read(path, *args, **kwargs)

    def copy_inside(path, *args, **kwargs):
        assert path != outside
        return copy(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_inside)
    monkeypatch.setattr(q.shutil, "copy2", copy_inside)
    entry = q.push(page, path=manifest)[0]
    kept = Path(entry.path)
    assert '../other.html' in kept.read_text()
    assert not kept.with_name("other.html").exists()
    assert not kept.parent.parent.joinpath("other.html").exists()
    assert kept.with_name("inside.png").is_file()


def test_html_rejects_a_referenced_protected_path_before_copy(tmp_path, manifest):
    page = _mk(tmp_path / "site", "index.html")
    page.write_text('<link href=".env">')
    with pytest.raises(ValueError, match="protected local asset"):
        q.push(page, path=manifest)
    assert q.load(manifest) == []
    assert not (manifest.parent / "kept").exists()
    assert not list((manifest.parent / q.PENDING_ASSETS).iterdir())


def test_html_rejects_a_reference_that_leaves_its_directory(tmp_path, manifest):
    source = _mk(tmp_path, "other.png")
    page = _mk(tmp_path / "site", "index.html")
    (page.parent / "indirect.png").symlink_to(source)
    page.write_text('<img src="indirect.png">')
    with pytest.raises(ValueError, match="escapes its artifact directory"):
        q.push(page, path=manifest)
    assert q.load(manifest) == []
    assert not (manifest.parent / "kept").exists()
    assert not list((manifest.parent / q.PENDING_ASSETS).iterdir())


def test_shared_inbox_push_is_not_copied(tmp_path, manifest, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    inbox = home / "Review Queue Inbox"
    inbox.mkdir(parents=True)
    source = _mk(inbox, "inbox.png")

    entry = q.push(source, path=manifest, outcome=True)[0]
    assert entry.path == str(source.resolve())
    assert not (manifest.parent / "kept").exists()


def test_claude_artifacts_detected():
    assert q.is_claude_artifact("https://claude.ai/artifact/Demo0Artifact0Id1234")
    assert q.is_claude_artifact("https://claude.ai/code/artifact/abc")
    assert not q.is_claude_artifact("https://claude.ai/chat/abc")


def test_artifact_hook_keeps_a_local_copy(tmp_path, monkeypatch):
    from review_queue import artifact_hook
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    page = tmp_path / "page.html"; page.write_text("<title>T</title>hi")
    url = "https://claude.ai/artifact/AbC123"
    artifact_hook.snapshot(url, {"file_path": str(page)})
    assert q.artifact_snapshot(url).read_text() == "<title>T</title>hi"
    artifact_hook.snapshot("https://claude.ai/artifact/none", {"file_path": str(tmp_path / "x.md")})
    assert not q.artifact_snapshot("https://claude.ai/artifact/none").exists()


def test_site_item_opens_url_and_keeps_screenshot_as_thumbnail(tmp_path, manifest, monkeypatch, http_server):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    shot = _mk(tmp_path, "shots/phone.png")
    q.push(f"{http_server}/", title="Site preview", thumbnail=shot, path=manifest)
    e = q.load(manifest)[0]
    assert e.path == f"{http_server}/"          # the item itself is the live site
    assert e.thumbnail.endswith("/kept/" + __import__("hashlib").sha256(str(shot.resolve()).encode()).hexdigest()[:16] + "/phone.png")
    assert Path(e.thumbnail).is_file()
    # round-trips through the manifest and survives entries written before the field existed
    manifest.write_text(manifest.read_text().replace('"thumbnail"', '"old_key"'), encoding="utf-8")
    assert q.load(manifest)[0].thumbnail == ""


def test_thumbnail_must_be_an_image(tmp_path, manifest):
    with pytest.raises(ValueError):
        q.push("https://example.com/", thumbnail=_mk(tmp_path, "notes.txt"), path=manifest)
    with pytest.raises(FileNotFoundError):
        q.push("https://example.com/", thumbnail=tmp_path / "missing.png", path=manifest)
