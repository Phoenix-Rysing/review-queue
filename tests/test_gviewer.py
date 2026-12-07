import os
import subprocess
import textwrap


def test_client_tunnels_owner_loopback_previews():
    """Runs on the system python; the project venv intentionally lacks gi and WebKit."""
    code = textwrap.dedent("""
        from unittest.mock import patch
        from review_queue import gviewer
        with patch.object(gviewer.q, "_remote_host", return_value="owner"), \\
             patch.object(gviewer.socket, "create_connection", side_effect=ConnectionRefusedError), \\
             patch.object(gviewer.subprocess, "run") as ssh:
            forwarded = gviewer._tunnel_preview_url("http://localhost:3056/demo?q=1#top")
            assert forwarded.startswith("http://127.0.0.1:") and forwarded.endswith("/demo?q=1#top")
            assert ssh.call_args.args[0][-1] == "owner"
            assert gviewer._tunnel_preview_url("https://claude.ai/artifact/x") is None
        with patch.object(gviewer.q, "_remote_host", return_value=None):
            assert gviewer._tunnel_preview_url("http://localhost:3056/") is None
        assert gviewer._entry_uri("/tmp/a b.html") == "file:///tmp/a%20b.html"
        assert [gviewer._kind_icon(t) for t in ("/a/s.PNG", "/a/v.mp4", "/a/d.pdf", "/a/p.html",
                                                "https://x.test/v.mp4")] == ["🖼 ", "🎬 ", "📄 ", "🌐 ", "🌐 "]
    """)
    env = dict(os.environ, PYTHONPATH=os.path.dirname(os.path.dirname(__file__)))
    subprocess.run(["/usr/bin/python3", "-c", code], check=True, env=env)
