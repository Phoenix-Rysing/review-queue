from review_queue import cli
from review_queue import queue as q
from review_queue.cli import is_image_file


def test_image_suffixes_route_to_native_viewer():
    assert is_image_file("camera-frame.JPG")
    assert is_image_file("annotation.png")
    assert is_image_file("diagram.svg")
    assert not is_image_file("notes.md")
    assert not is_image_file("gcode.3mf")


def test_open_launches_one_viewer_for_every_entry_type(monkeypatch, tmp_path):
    """`rq open` must NOT branch on the newest entry's type.

    It used to: an image launched imv (picture only, no titles or notes) and
    anything else launched a Textual TUI in foot (text only, and queued images
    came out as binary garbage). Which one you got depended on what landed last,
    which is what made it feel unreliable. One window now shows the whole queue.
    """
    for name, payload in (("camera.png", b"\x89PNG not decoded here"),
                          ("page.html", b"<h1>page</h1>")):
        target = tmp_path / name
        target.write_bytes(payload)
        entry = q.Entry(path=str(target), title=name, pushed_at="", read=False, note="")
        launched = []
        monkeypatch.setattr(cli.q, "load", lambda e=entry: [e])
        monkeypatch.setattr(cli.q, "newest_unread_index", lambda entries: 0)
        monkeypatch.setattr(cli.subprocess, "Popen",
                            lambda command, **kwargs: launched.append((command, kwargs)))

        assert cli.cmd_open(None) == 0
        assert launched, f"{name}: nothing launched"
        cmd, kwargs = launched[0]
        assert cmd[-2:] == ["-m", "review_queue.gviewer"], f"{name}: launched {cmd}"
        assert "imv" not in cmd and "foot" not in cmd, f"{name}: fell back to the old split viewers"
        # the viewer runs on the system python, so the package needs to be importable
        assert str(cli._repo_root()) in kwargs["env"]["PYTHONPATH"]
