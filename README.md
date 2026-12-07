# Review Queue

A paper icon in the Omarchy bar for the stuff your AI agents make.

Agents push finished things to it: pictures, videos, PDFs, web pages, Claude artifacts.
A red dot shows when something is unread.
Click the icon and one window opens: the list on the left, the thing itself on the right.

It only holds things to look at.
Markdown, text, logs and diffs are refused, so the queue never turns into a pile of reports.
No model runs anywhere in it. Looking costs zero tokens.

## What it shows

- Images (PNG, JPG, WebP, SVG, GIF, AVIF), at their real size, never blown up
- Videos (MP4, M4V, MOV, MKV, WebM), in a native player that stops when you move on
- PDFs, in WebKit's PDF viewer
- `.html` files and web URLs, in a real browser engine inside the window
- Claude artifacts, from a local copy (claude.ai will not load in WebKitGTK)

It keeps the newest 25. Older ones move to the archive.

## Needs

- Omarchy 4.5 or newer
- `python-gobject`, `gtk4`, `webkitgtk-6.0`, `gst-plugins-good` (for video)
- `uv`, to install the `rq` command

```sh
sudo pacman -S --needed python-gobject gtk4 webkitgtk-6.0 gst-plugins-good uv
```

## Install

```sh
omarchy plugin add https://github.com/Phoenix-Rysing/review-queue --enable
uv tool install ~/.config/omarchy/plugins/io.github.phoenix-rysing.review-queue
```

The first line puts the icon in your bar.
The second puts `rq` in `~/.local/bin`, which is where the icon looks for it.

Want the window floating and centered? Add this to `~/.config/hypr/hyprland.lua`:

```lua
o.window({ class = "^review-queue$" }, { float = true, center = true, size = { "90%", "90%" } })
```

## Use

```sh
rq push picture.png --outcome --note "new logo, round 2"
rq push site/index.html --title "Landing page"
rq push http://localhost:3000/ --title "Site preview" --thumbnail phone.png
rq list
rq open
rq archive picture.png
```

- Pictures and videos need `--outcome`. It says this is a real result, not a test render.
- A URL has to answer HTTP 200 before it goes in.
- Files from outside your home folder get copied into the queue, so they survive temp cleanup. A page brings its local images, CSS and scripts with it.
- Key files, `.env` files and anything under `.ssh` or `.gnupg` are never copied.
- `rq push` on an archived item brings it back.

In the window:

- `Up` / `Down` (or `j` / `k`): move through the list
- `Enter`: open it in its normal app
- `Delete`: archive it (the file stays where it is)
- `a`: show the archive
- `F5`: reload the list
- `Ctrl +` / `Ctrl -` / `Ctrl 0`: zoom
- On a video: `Space` plays and pauses, `Left` / `Right` seek, `Up` / `Down` change volume
- `q` or `Esc`: close

Pages keep their cookies, so you sign in to a site once inside the window and it stays signed in.

## Optional extras

**Drop folder.** Anything finished you drop in `~/Review Queue Inbox` gets queued in place.
Run the intake from a systemd user path unit:

```ini
# ~/.config/systemd/user/review-queue-intake.path
[Path]
PathChanged=%h/Review Queue Inbox
[Install]
WantedBy=default.target

# ~/.config/systemd/user/review-queue-intake.service
[Service]
Type=oneshot
ExecStartPre=/usr/bin/sleep 4
ExecStart=%h/.local/share/uv/tools/review-queue/bin/python -m review_queue.intake
```

Then `systemctl --user enable --now review-queue-intake.path`.

**Claude Code artifacts.** Queue every artifact a session publishes, titled from the page.
Add a PostToolUse hook to `~/.claude/settings.json`:

```json
{
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "Artifact",
        "hooks": [{ "type": "command", "command": "~/.local/share/uv/tools/review-queue/bin/python -m review_queue.artifact_hook" }]
      }
    ]
  }
}
```

The hook never blocks or fails the tool call.

**Second machine.** If another computer mounts this one's home folder, set `REVIEW_QUEUE_REMOTE` there to this machine's SSH name.
That computer then sends every queue change here over SSH, so the queue file only ever has one writer.
Local previews (`localhost` URLs) get tunneled over when you open them.

## Settings

All optional, all environment variables.

| Variable | What it does | Default |
| --- | --- | --- |
| `REVIEW_QUEUE_INBOX` | Drop folder for the intake | `~/Review Queue Inbox` |
| `REVIEW_QUEUE_READ_PATHS` | Extra folders pages may read (colon separated) | none |
| `REVIEW_QUEUE_REMOTE` | SSH host that owns the queue | none |
| `REVIEW_QUEUE_REMOTE_PYTHON` | Python with `review_queue` on that host | same path as here |
| `XDG_STATE_HOME` | Where the queue lives | `~/.local/state` |

## Update

```sh
omarchy plugin update io.github.phoenix-rysing.review-queue
uv tool install --reinstall ~/.config/omarchy/plugins/io.github.phoenix-rysing.review-queue
```

## Remove

```sh
omarchy plugin remove io.github.phoenix-rysing.review-queue
uv tool uninstall review-queue
rm -rf ~/.local/state/review-queue ~/.local/share/review-queue ~/.cache/review-queue
```

The last line deletes the queue, the archive and the saved sign-ins. Skip it to keep them.

## Tests

```sh
uv sync && uv run pytest -q
```

## License

MIT. See `LICENSE`.
