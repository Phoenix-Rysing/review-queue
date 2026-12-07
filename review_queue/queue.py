"""Manifest of the last N files pushed for review. Stdlib only, atomic writes."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

MAX_ENTRIES = 25
# The widget shows things to look at, never text: Markdown notes, reports, diffs
# and logs are refused at push and dropped on load.
IMAGE_SUFFIXES = {".avif", ".bmp", ".gif", ".jpeg", ".jpg", ".jxl", ".png", ".svg", ".webp"}
VIDEO_SUFFIXES = {".mp4", ".m4v", ".mov", ".mkv", ".webm"}
HTML_SUFFIXES = {".html", ".htm"}
PDF_SUFFIXES = {".pdf"}
MAX_ARCHIVE_ENTRIES = 500
# Optional settings, all read from the environment:
#   REVIEW_QUEUE_INBOX          drop folder for `python -m review_queue.intake` (default ~/Review Queue Inbox)
#   REVIEW_QUEUE_REMOTE         SSH host that owns the queue; set it only on a client that shares that
#                               host's home folder, so the queue file keeps a single writer
#   REVIEW_QUEUE_REMOTE_PYTHON  Python with review_queue installed on that host (default: this one)
REMOTE_ENV = "REVIEW_QUEUE_REMOTE"
# Local files a queued page may never pull in as an asset (keys, credentials, password stores).
SENSITIVE_DIRS = {".ssh", ".gnupg", ".aws", ".kube", ".docker", ".password-store"}
SENSITIVE_NAMES = re.compile(
    r"^(\.env(\..*)?|\.netrc|\.npmrc|\.pypirc|\.git-credentials|id_(rsa|dsa|ecdsa|ed25519)(\.pub)?"
    r"|credentials(\.json)?|secrets?\.(json|ya?ml|toml))$|\.(pem|key|p12|pfx|kdbx)$", re.I)
MONTHLY_ARCHIVE = "archive-[0-9][0-9][0-9][0-9]-[0-9][0-9].json"
PENDING_ASSETS = ".pending-review-assets"
URL_TIMEOUT = 10


def is_url(target: str) -> bool:
    return target.startswith(("https://", "http://"))


def is_claude_artifact(target: str) -> bool:
    """claude.ai refuses WebKitGTK ("This browser isn't supported"), so these show a local snapshot."""
    return target.startswith(("https://claude.ai/artifact/", "https://claude.ai/code/artifact/"))


def artifact_snapshot(url: str) -> Path:
    """Where the artifact hook keeps a copy of the published HTML, so the widget renders it in place."""
    return state_dir() / "artifacts" / f"{url.rstrip('/').rsplit('/', 1)[-1]}.html"


def reviewable(target: str | Path) -> bool:
    target = str(target)
    return is_url(target) or Path(target).suffix.lower() in (
        IMAGE_SUFFIXES | VIDEO_SUFFIXES | HTML_SUFFIXES | PDF_SUFFIXES)


def _check_website_url(url: str) -> None:
    if not is_url(url):
        raise ValueError(f"Review Queue requires an HTTP or HTTPS URL: {url}")
    parts = urlsplit(url)
    if (not parts.hostname or any(character in parts.netloc for character in "%\\@")
            or any(ord(character) < 32 or ord(character) == 127 for character in url)
            or any(character.isspace() for character in parts.netloc)):
        raise ValueError("ambiguous Review Queue URL authority")
    try:
        host = parts.hostname.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise ValueError("invalid Review Queue URL hostname") from exc
    if not re.fullmatch(r"[a-z0-9._:-]+", host):
        raise ValueError("ambiguous Review Queue URL authority")


class _PolicyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        try:
            _check_website_url(newurl)
        except ValueError:
            fp.close()
            raise
        return super().redirect_request(request, fp, code, msg, headers, newurl)


def _url_answers_200(url: str) -> bool:
    _check_website_url(url)
    try:
        result = subprocess.run(
            [sys.executable, "-m", "review_queue.queue", "--probe-url"],
            cwd=Path(__file__).resolve().parent.parent, input=url, text=True,
            capture_output=True, timeout=URL_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"URL did not answer HTTP 200 within {URL_TIMEOUT} seconds: {url}") from exc
    if result.returncode:
        raise ValueError(result.stderr.strip() or f"URL did not answer HTTP 200: {url}")
    return json.loads(result.stdout) is True


def _probe_url(url: str) -> bool:
    _check_website_url(url)
    request = urllib.request.Request(url, method="GET")
    opener = urllib.request.build_opener(_PolicyRedirect())
    try:
        with opener.open(request, timeout=URL_TIMEOUT) as response:
            return response.status == 200
    except urllib.error.HTTPError as exc:
        exc.close()
        return False
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ValueError(f"URL did not answer HTTP 200: {url} ({exc})") from exc


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return Path(base) / "review-queue"


def manifest_path() -> Path:
    return state_dir() / "queue.json"


def inbox_dir() -> Path:
    """The drop folder `python -m review_queue.intake` watches; files there are queued in place."""
    configured = os.environ.get("REVIEW_QUEUE_INBOX", "").strip()
    return Path(configured).expanduser() if configured else Path.home() / "Review Queue Inbox"


@dataclass
class Entry:
    path: str
    title: str
    pushed_at: str
    read: bool = False
    note: str = ""
    # A site or page item opens the real thing; a screenshot is at most a thumbnail.
    thumbnail: str = ""


def _remote_host() -> str | None:
    """The SSH host that owns the queue when this machine is a client of it, else None."""
    host = os.environ.get(REMOTE_ENV, "").strip()
    if not host or host.lower() in {"localhost", socket.gethostname().lower()}:
        return None
    return host


def _remote_python() -> str:
    return os.environ.get("REVIEW_QUEUE_REMOTE_PYTHON", "").strip() or sys.executable


def _remote_call(operation: str, manifest: Path, **arguments):
    """Send the operation over SSH so a shared queue file never gets a second writer."""
    host = _remote_host()
    request = json.dumps({"operation": operation, "manifest": str(manifest), "arguments": arguments})
    try:
        reply = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", host,
             "env", "-u", REMOTE_ENV, _remote_python(), "-m", "review_queue.queue"],
            input=request, capture_output=True, text=True, timeout=90,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"could not reach the Review Queue on {host}: {exc}") from exc
    if reply.returncode:
        raise ValueError(reply.stderr.strip() or f"the Review Queue operation on {host} failed")
    return json.loads(reply.stdout)


def _remote_entries(operation: str, manifest: Path, **arguments) -> list[Entry]:
    return [Entry(**item) for item in _remote_call(operation, manifest, **arguments)]


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _atomic_json(path: Path, value: object, prefix: str = ".queue-") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=prefix, suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(value, fh, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _transaction_path(manifest: Path) -> Path:
    return manifest.parent / ".queue-archive-transaction.json"


def _valid_record(item: object) -> bool:
    return (isinstance(item, dict) and bool(item.get("path"))
            and all(isinstance(item.get(field), str) for field in ("path", "title", "pushed_at"))
            and all(isinstance(item.get(field, ""), str) for field in ("note", "thumbnail"))
            and isinstance(item.get("read", False), bool))


def _valid_records(raw: object) -> bool:
    return isinstance(raw, list) and all(_valid_record(item) for item in raw)


def _asset_paths(manifest: Path, assets: object) -> list[tuple[Path, Path]]:
    if not isinstance(assets, list):
        raise ValueError("invalid Review Queue asset staging list")
    directory = manifest.parent.resolve()
    root = directory / PENDING_ASSETS
    kept = directory / "kept"
    paths = []
    for asset in assets:
        stage = asset.get("stage") if isinstance(asset, dict) else None
        digest = asset.get("digest") if isinstance(asset, dict) else None
        if (not isinstance(stage, str) or not re.fullmatch(r"stage-[a-z0-9_]+", stage)
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{16}", digest)):
            raise ValueError("invalid Review Queue asset staging location")
        source, destination = root / stage, kept / digest
        if (not source.is_dir() or source.is_symlink() or root.is_symlink()
                or destination.is_symlink() or kept.is_symlink()):
            raise ValueError("unavailable Review Queue asset staging location")
        paths.append((source, destination))
    return paths


def _asset_moves(source: Path, destination: Path) -> list[tuple[Path, Path]]:
    for directory in (destination.parent, destination):
        if directory.exists() and not directory.is_dir():
            raise ValueError(f"Review Queue kept path must be a directory: {directory}")
    moves = []
    for file in sorted(source.rglob("*")):
        target = destination / file.relative_to(source)
        if file.is_symlink() or target.resolve() != target:
            raise ValueError("invalid Review Queue asset destination")
        if target.exists() and (file.is_dir() != target.is_dir() or file.is_file() != target.is_file()):
            raise ValueError(f"Review Queue asset destination has a different file type: {target}")
        if file.is_file():
            existing_parent = next(parent for parent in target.parents if parent.exists())
            if not all(os.access(path, os.W_OK | os.X_OK) for path in (file.parent, existing_parent)):
                raise ValueError(f"Review Queue cannot publish kept asset: {target}")
            moves.append((file, target))
    return moves


def _discard_unpublished_assets(manifest: Path, assets: list[tuple[Path, Path]]) -> None:
    """Reclaim this push's temporary copies unless the durable journal owns them."""
    if not assets:
        return
    try:
        transaction = json.loads(_transaction_path(manifest).read_text(encoding="utf-8"))
    except FileNotFoundError:
        transaction = {}
    except (OSError, ValueError):
        return
    pending = transaction.get("assets", []) if isinstance(transaction, dict) else None
    if not isinstance(pending, list) or any(not isinstance(asset, dict) for asset in pending):
        return
    retained = {asset.get("stage") for asset in pending if isinstance(asset.get("stage"), str)}
    for source, _destination in assets:
        if source.name not in retained:
            shutil.rmtree(source, ignore_errors=True)


def _sync_parents(path: Path, root: Path) -> None:
    root = root.resolve()
    for parent in path.parents:
        _sync_directory(parent)
        if parent == root:
            break


def _recover_transaction(manifest: Path) -> None:
    journal = _transaction_path(manifest)
    error = f"cannot recover unreadable Review Queue journal: {journal}"
    try:
        transaction = json.loads(journal.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(error) from exc

    writes = transaction.get("writes") if isinstance(transaction, dict) else None
    if not isinstance(writes, dict) or manifest.name not in writes or "archive.json" not in writes:
        raise ValueError(error)
    queue = writes[manifest.name]
    if (not isinstance(queue, dict) or queue.get("version") != 1
            or not _valid_records(queue.get("entries"))):
        raise ValueError(error)
    for name, payload in writes.items():
        if name == manifest.name:
            continue
        if (name != "archive.json" and not Path(name).match(MONTHLY_ARCHIVE)
                or Path(name).name != name or not _valid_records(payload)):
            raise ValueError(error)

    try:
        assets = _asset_paths(manifest, transaction.get("assets", []))
        moves = [move for source, destination in assets for move in _asset_moves(source, destination)]
    except ValueError as exc:
        raise ValueError(error) from exc
    for source, destination in moves:
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(source, destination)
        _sync_parents(destination, manifest.parent)
        _sync_parents(source, manifest.parent)
    for name, payload in writes.items():
        _atomic_json(manifest.parent / name, payload)
    _sync_directory(manifest.parent)
    journal.unlink()
    _sync_directory(manifest.parent)
    for source, _destination in assets:
        for directory in sorted(source.rglob("*"), reverse=True):
            if directory.is_dir():
                try:
                    directory.rmdir()
                except OSError:
                    pass
        try:
            source.rmdir()
        except OSError:
            pass


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def _locked_manifest(manifest: Path, assets: list[tuple[Path, Path]] | None = None):
    """Serialize queue writes and recovery on the host that stores the files."""
    if _remote_host():
        raise ValueError(f"this machine must send Review Queue operations to {_remote_host()}")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(manifest.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            _recover_transaction(manifest)
            yield
        except (OSError, ValueError):
            _discard_unpublished_assets(manifest, assets or [])
            raise
    finally:
        os.close(fd)


def _commit_queue_archive(
    manifest: Path, entries: dict, records: list[dict], assets: list[dict] | None = None,
) -> None:
    """Apply related queue and archive changes from a replayable write-ahead journal."""
    grouped: dict[str, list[dict]] = {}
    for record in records[MAX_ARCHIVE_ENTRIES:]:
        archived_at = str(record.get("archived_at") or "")
        try:
            month = datetime.fromisoformat(archived_at.replace("Z", "+00:00")).strftime("%Y-%m")
        except ValueError:
            month = _now()[:7]
        grouped.setdefault(month, []).append(record)

    writes: dict[str, object] = {
        manifest.name: entries,
        "archive.json": records[:MAX_ARCHIVE_ENTRIES],
    }
    for existing in manifest.parent.glob(MONTHLY_ARCHIVE):
        writes[existing.name] = []
    for month, month_records in grouped.items():
        writes[f"archive-{month}.json"] = month_records
    for source, destination in _asset_paths(manifest, assets or []):
        for file, _target in _asset_moves(source, destination):
            with file.open("rb") as staged:
                os.fsync(staged.fileno())
            _sync_parents(file, manifest.parent)
    journal = _transaction_path(manifest)
    _atomic_json(journal, {"writes": writes, "assets": assets or []}, prefix=".queue-archive-")
    _sync_directory(manifest.parent)
    _recover_transaction(manifest)


def _archive_records(manifest: Path, *, for_update: bool = False) -> list[dict]:
    files = [manifest.parent / "archive.json", *sorted(manifest.parent.glob(MONTHLY_ARCHIVE))]
    records: list[dict] = []
    for archive_file in files:
        try:
            raw = json.loads(archive_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            if for_update:
                raise ValueError(f"cannot update unreadable archive: {archive_file}") from exc
            continue
        valid = [item for item in raw if _valid_record(item)] if isinstance(raw, list) else []
        if for_update and (not isinstance(raw, list) or len(valid) != len(raw)):
            raise ValueError(f"cannot update unreadable archive: {archive_file}")
        records.extend(valid)
    records.sort(key=lambda item: str(item.get("archived_at") or ""), reverse=True)
    return records


def _is_under(path: Path, directory: Path) -> bool:
    try:
        path.relative_to(directory)
        return True
    except ValueError:
        return False


# Consume comments and strings as complete tokens so inert text cannot name an asset.
_QUOTED = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""
_BLOCK_COMMENT = r"/\*.*?\*/"
_CSS_TOKENS = re.compile(
    rf"""{_BLOCK_COMMENT}|\burl\(\s*(?:"([^"]*)"|'([^']*)'|([^)'"]+))\s*\)"""
    rf"""|@import\s+["']([^"']+)["']|{_QUOTED}""", re.I | re.S,
)
_JS_TOKENS = re.compile(
    rf"""{_BLOCK_COMMENT}|//[^\r\n]*"""
    r"""|(?:\bfrom\s*|\bimport\s*\(?\s*|\bnew\s+URL\s*\(\s*)["'](\.{1,2}/[^"']+)["']"""
    rf"""|{_QUOTED}|`(?:\\.|[^`\\])*`""", re.S,
)


_CSS_COMMENTS = re.compile(rf"""(?P<comment>{_BLOCK_COMMENT})|{_QUOTED}""", re.S)
_JS_COMMENTS = re.compile(
    rf"""(?P<comment>{_BLOCK_COMMENT}|//[^\r\n]*)|{_QUOTED}|`(?:\\.|[^`\\])*`""", re.S,
)


def _without_comments(source: str, pattern: re.Pattern) -> str:
    return pattern.sub(lambda token: " " if token.group("comment") is not None else token[0], source)


_CSS_IMAGE_SET_TOKENS = re.compile(
    rf"""(?P<function>(?:-webkit-)?image-set\s*\()|(?P<quoted>{_QUOTED})|[-\w]+|\S""", re.I | re.S,
)


def _image_set_references(css: str) -> list[str]:
    refs = []
    depth = 0
    image_sets = {}
    for token in _CSS_IMAGE_SET_TOKENS.finditer(css):
        value = token[0]
        if value == ")":
            image_sets.pop(depth, None)
            depth -= 1
        elif value == "," and depth in image_sets:
            image_sets[depth] = True
        else:
            if image_sets.get(depth):
                if token.group("quoted"):
                    refs.append(value[1:-1])
                image_sets[depth] = False
            if value == "(" or token.group("function"):
                depth += 1
                if token.group("function"):
                    image_sets[depth] = True
    return refs


def _css_references(css: str) -> list[str]:
    css = _without_comments(css, _CSS_COMMENTS)
    urls = [next(value for value in token if value).strip()
            for token in _CSS_TOKENS.findall(css) if any(token)]
    return urls + _image_set_references(css)


def _js_references(script: str) -> list[str]:
    return [path for path in _JS_TOKENS.findall(_without_comments(script, _JS_COMMENTS)) if path]


def _srcset_references(srcset: str) -> list[str]:
    refs = []
    index = 0
    while index < len(srcset):
        if srcset[index].isspace() or srcset[index] == ",":
            index += 1
            continue
        start = index
        while index < len(srcset) and not srcset[index].isspace():
            index += 1
        url = srcset[start:index]
        refs.append(url.rstrip(","))
        if url.endswith(","):
            continue
        # Candidate descriptors end at the next comma outside parentheses.
        depth = 0
        while index < len(srcset):
            char = srcset[index]
            index += 1
            if char == "," and depth == 0:
                break
            if char == "(":
                depth += 1
            elif char == ")" and depth:
                depth -= 1
    return refs


class _PageAssets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.references = []
        self.navigation = []
        self.base = None
        self.raw_asset = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "base":
            if self.base is None:
                self.base = attrs.get("href")
            return
        for key in ("src", "href", "poster", "data", "xlink:href"):
            if attrs.get(key):
                links = self.navigation if key == "href" and tag in {"a", "area"} else self.references
                links.append(attrs[key])
        if attrs.get("srcset"):
            self.references.extend(_srcset_references(attrs["srcset"]))
        if attrs.get("style"):
            self.references.extend(_css_references(attrs["style"]))
        if tag in {"style", "script"}:
            self.raw_asset = tag

    def handle_endtag(self, tag):
        if tag == self.raw_asset:
            self.raw_asset = None

    def handle_data(self, data):
        if self.raw_asset == "style":
            self.references.extend(_css_references(data))
        elif self.raw_asset == "script":
            self.references.extend(_js_references(data))


def _is_protected_path(path: Path) -> bool:
    return any(part in SENSITIVE_DIRS for part in path.parts) or bool(SENSITIVE_NAMES.search(path.name))


def _check_asset_path(path: Path) -> None:
    if _is_protected_path(path) or _is_protected_path(path.resolve()):
        raise ValueError("Review Queue cannot stage a protected local asset")


def _local_asset(
    reference: str, directory: Path, root: Path, *, navigation: bool = False,
) -> Path | None:
    try:
        parsed = urlsplit(reference.strip())
    except ValueError:
        if navigation:
            return None
        raise
    if parsed.scheme == "file":
        if navigation:
            return None
        raise ValueError("Review Queue local asset must be relative to its artifact directory")
    if parsed.scheme or parsed.netloc or not parsed.path:
        return None
    relative = Path(unquote(parsed.path))
    logical = Path(os.path.normpath(directory / relative))
    if relative.is_absolute() or not logical.is_relative_to(root) or not logical.resolve().is_relative_to(root):
        if navigation:
            return None
        raise ValueError("Review Queue local asset escapes its artifact directory")
    try:
        _check_asset_path(logical)
    except ValueError:
        if navigation:
            return None
        raise
    return logical


def _copy_page_assets(page: Path, staging: Path) -> None:
    root = page.parent
    pending = [page]
    seen = set()
    while pending:
        source = pending.pop()
        if source in seen:
            continue
        seen.add(source)
        _check_asset_path(source)
        if not source.is_file():
            continue
        destination = staging / source.relative_to(root)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)

        suffix = source.suffix.lower()
        directory = source.parent
        if suffix in HTML_SUFFIXES:
            document = _PageAssets()
            document.feed(source.read_text(encoding="utf-8", errors="replace"))
            if document.base:
                base = _local_asset(document.base, directory, root)
                if base is None:
                    continue
                directory = base if document.base.endswith("/") else base.parent
            references = document.references
            for reference in document.navigation:
                local = _local_asset(reference, directory, root, navigation=True)
                if local is not None:
                    pending.append(local)
        elif suffix == ".css":
            references = _css_references(source.read_text(encoding="utf-8", errors="replace"))
        elif suffix in {".js", ".mjs"}:
            references = _js_references(source.read_text(encoding="utf-8", errors="replace"))
        else:
            continue
        for reference in references:
            local = _local_asset(reference, directory, root)
            if local is not None:
                pending.append(local)


def _stage_asset(source: Path, manifest: Path, inbox: Path | None) -> tuple[str, dict | None]:
    """Copy the complete asset before publishing it at its stable kept path."""
    _check_asset_path(source)
    inbox_root = (inbox or inbox_dir()).resolve()
    kept = manifest.parent / "kept"
    if _is_under(source, inbox_root) or _is_under(source, kept.resolve()):
        return str(source), None

    pending = manifest.parent / PENDING_ASSETS
    if pending.is_symlink():
        raise ValueError("invalid Review Queue asset staging directory")
    pending.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix="stage-", dir=pending))
    home = Path.home().resolve()
    try:
        if source.suffix.lower() in HTML_SUFFIXES and not _is_under(source, home):
            source_dir = source.parent
            digest = hashlib.sha256(str(source_dir).encode()).hexdigest()[:16]
            relative = Path(source_dir.name or "root") / source.name
            _copy_page_assets(source, stage / relative.parent)
        else:
            digest = hashlib.sha256(str(source).encode()).hexdigest()[:16]
            relative = Path(source.name)
            shutil.copy2(source, stage / relative)
    except (OSError, ValueError):
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return str(kept / digest / relative), {"stage": stage.name, "digest": digest}


def _asset_before_publish(target: str, paths: list[tuple[Path, Path]]) -> str:
    candidate = Path(target)
    for source, destination in paths:
        if candidate.is_relative_to(destination):
            staged = source / candidate.relative_to(destination)
            if staged.is_file():
                return str(staged)
    return target


def _load_entries(p: Path, *, for_update: bool = False) -> list[Entry]:
    error = f"cannot update unreadable Review Queue manifest: {p}"
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        if for_update:
            raise ValueError(error) from exc
        return []
    rows = raw.get("entries") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        if for_update:
            raise ValueError(error)
        return []
    out: list[Entry] = []
    for item in rows:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not item["path"]:
            if for_update:
                raise ValueError(error)
            continue
        if not reviewable(item["path"]):
            continue
        out.append(Entry(
            path=str(item["path"]),
            title=str(item.get("title") or Path(item["path"]).name),
            pushed_at=str(item.get("pushed_at") or ""),
            read=bool(item.get("read", False)),
            note=str(item.get("note") or ""),
            thumbnail=str(item.get("thumbnail") or ""),
        ))
    return out


def load(path: Path | None = None) -> list[Entry]:
    p = path or manifest_path()
    if _remote_host():
        return _remote_entries("load", p)
    if not p.parent.is_dir():
        return []
    with _locked_manifest(p):
        return _load_entries(p)[:MAX_ENTRIES]


def _save_entries(
    manifest: Path, entries: list[Entry], records: list[dict] | None = None,
    assets: list[dict] | None = None,
) -> list[Entry]:
    live = entries[:MAX_ENTRIES]
    overflow = entries[MAX_ENTRIES:]
    payload = {"version": 1, "entries": [asdict(entry) for entry in live]}
    if overflow:
        archived_at = _now()
        displaced = [{**asdict(entry), "archived_at": archived_at, "reason": "overflow"}
                     for entry in overflow]
        previous = records if records is not None else _archive_records(manifest, for_update=True)
        overflow_paths = {entry.path for entry in overflow}
        records = displaced + [record for record in previous if record["path"] not in overflow_paths]
    if records is None:
        _atomic_json(manifest, payload)
    else:
        live_paths = {entry.path for entry in live}
        published_archive = [record for record in records if record["path"] not in live_paths]
        _commit_queue_archive(manifest, payload, published_archive, assets)
    return live


def save(entries: list[Entry], path: Path | None = None) -> None:
    p = path or manifest_path()
    if _remote_host():
        _remote_call("save", p, entries=[asdict(entry) for entry in entries])
        return
    with _locked_manifest(p):
        _load_entries(p, for_update=True)
        _save_entries(p, entries)


def _validated_target(file: str | Path, *, outcome: bool) -> str:
    if is_url(str(file)):
        target = str(file)
        if not _url_answers_200(target):
            raise ValueError(f"URL did not answer HTTP 200: {target}")
    else:
        resolved = Path(file).expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"not a file: {resolved}")
        target = str(resolved)
        if Path(target).suffix.lower() in IMAGE_SUFFIXES | VIDEO_SUFFIXES and not outcome:
            raise ValueError("image and video items require --outcome to attest they are real finished outcomes")
    if not reviewable(target):
        raise ValueError(f"not reviewable (images, videos, PDFs, .html, or a URL only): {target}")
    return target


def push(
    file: str | Path,
    title: str | None = None,
    note: str = "",
    path: Path | None = None,
    inbox: Path | None = None,
    thumbnail: str | Path | None = None,
    outcome: bool = False,
) -> list[Entry]:
    """Add a file or web URL to the front (newest first). Re-pushing moves it to the front, unread.

    `thumbnail` is an optional image shown small next to the item; the item itself always opens the
    URL or the page. A site preview URL plus its phone screenshot is the usual pair."""
    p = (path or manifest_path()).resolve()
    target = str(file)
    if not is_url(target):
        target = _validated_target(file, outcome=outcome)
    thumb_path = _validate_thumbnail(thumbnail) if thumbnail else None
    # A damaged existing journal must fail before a retry can create another staged copy.
    if _transaction_path(p).exists():
        load(p)

    assets = []
    thumb = ""
    try:
        if thumb_path is not None:
            thumb, staged = _stage_asset(thumb_path, p, inbox)
            if staged:
                assets.append(staged)
        if not is_url(target):
            target, staged = _stage_asset(Path(target), p, inbox)
            if staged:
                assets.append(staged)
    except (OSError, ValueError):
        # These copies have not been submitted to the owning host and cannot appear in its journal.
        for asset in assets:
            shutil.rmtree(p.parent / PENDING_ASSETS / asset["stage"], ignore_errors=True)
        raise

    arguments = dict(target=target, title=title, note=note, thumbnail=thumb,
                     outcome=outcome, assets=assets)
    if _remote_host():
        return _remote_entries("push", p, **arguments)
    return _push_prepared(path=p, **arguments)


def _validate_thumbnail(thumbnail: str | Path) -> Path:
    resolved = Path(thumbnail).expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"thumbnail is not a file: {resolved}")
    if resolved.suffix.lower() not in IMAGE_SUFFIXES:
        raise ValueError(f"thumbnail must be an image: {resolved}")
    return resolved


def _push_prepared(
    *, path: Path, target: str, title: str | None, note: str, thumbnail: str,
    outcome: bool, assets: list[dict],
) -> list[Entry]:
    asset_paths = _asset_paths(path, assets)
    remote_target = is_url(target)
    if remote_target:
        try:
            _validated_target(target, outcome=outcome)
        except (OSError, ValueError):
            with _locked_manifest(path, asset_paths):
                raise
    with _locked_manifest(path, asset_paths):
        if not remote_target:
            _validated_target(_asset_before_publish(target, asset_paths), outcome=outcome)
        if thumbnail:
            _validate_thumbnail(_asset_before_publish(thumbnail, asset_paths))
        entries = [entry for entry in _load_entries(path, for_update=True) if entry.path != target]
        entries.insert(0, Entry(path=target, title=title or Path(target).name or target,
                                pushed_at=_now(), note=note, thumbnail=thumbnail))
        archived = _archive_records(path, for_update=True)
        archive_changes = len(entries) > MAX_ENTRIES or any(record["path"] == target for record in archived)
        if assets:
            return _save_entries(path, entries, archived, assets)
        return _save_entries(path, entries, archived if archive_changes else None)


def archive(target: str, path: Path | None = None) -> bool:
    """Hide an entry from the widget and record it in the archive. The file stays on disk."""
    p = path or manifest_path()
    if _remote_host():
        return _remote_call("archive", p, target=target)
    with _locked_manifest(p):
        entries = _load_entries(p, for_update=True)
        hit = next((entry for entry in entries if entry.path == target), None)
        if hit is None:
            return False
        records = [record for record in _archive_records(p, for_update=True) if record["path"] != target]
        records.insert(0, {**asdict(hit), "archived_at": _now()})
        _save_entries(p, [entry for entry in entries if entry.path != target], records)
        return True


def load_archive(path: Path | None = None) -> list[Entry]:
    """Archived entries, newest archive first, for the widget's Archived view."""
    p = path or manifest_path()
    if _remote_host():
        return _remote_entries("load_archive", p)
    if not p.parent.is_dir():
        return []
    with _locked_manifest(p):
        raw = _archive_records(p)
    fields = Entry.__dataclass_fields__
    return [Entry(**{k: v for k, v in item.items() if k in fields})
            for item in raw if reviewable(item["path"])]


def unarchive(target: str, path: Path | None = None) -> bool:
    """Put an archived entry back at the front of the queue. Returns whether it was found."""
    p = path or manifest_path()
    if _remote_host():
        return _remote_call("unarchive", p, target=target)
    remote_target = is_url(target)
    if remote_target:
        with _locked_manifest(p):
            if not any(record["path"] == target for record in _archive_records(p, for_update=True)):
                return False
        try:
            _validated_target(target, outcome=True)
        except (OSError, ValueError):
            return False
    with _locked_manifest(p):
        archived = _archive_records(p, for_update=True)
        hit = next((record for record in archived if record["path"] == target), None)
        if hit is None:
            return False
        if not remote_target:
            try:
                # Standalone media already needed attestation when admitted.
                _validated_target(target, outcome=True)
            except (FileNotFoundError, ValueError):
                return False
        fields = Entry.__dataclass_fields__
        restored = Entry(**{k: v for k, v in hit.items() if k in fields})
        entries = [restored] + [entry for entry in _load_entries(p, for_update=True) if entry.path != target]
        _save_entries(p, entries, archived)
        return True


def mark_read(file_path: str, path: Path | None = None) -> None:
    p = path or manifest_path()
    if _remote_host():
        _remote_call("mark_read", p, file_path=file_path)
        return
    with _locked_manifest(p):
        entries = _load_entries(p, for_update=True)
        for entry in entries:
            if entry.path == file_path and not entry.read:
                entry.read = True
                _save_entries(p, entries)
                break


def unread_count(path: Path | None = None) -> int:
    return sum(1 for e in load(path) if not e.read)


def newest_unread_index(entries: list[Entry]) -> int:
    for i, e in enumerate(entries):
        if not e.read:
            return i
    return 0


def _dispatch(request: dict):
    """Execute an allowlisted queue operation inside the owning host's local locking boundary."""
    operations = {
        "load": load, "load_archive": load_archive, "save": save, "push": _push_prepared,
        "archive": archive, "unarchive": unarchive, "mark_read": mark_read,
    }
    operation = request["operation"]
    handler = operations.get(operation)
    if handler is None or _remote_host():
        raise ValueError("invalid Review Queue operation")
    arguments = request["arguments"]
    if operation == "save":
        arguments = {"entries": [Entry(**item) for item in arguments["entries"]]}
    result = handler(path=Path(request["manifest"]), **arguments)
    return [asdict(entry) for entry in result] if isinstance(result, list) else result


def _main() -> int:
    try:
        if sys.argv[1:] == ["--probe-url"]:
            result = _probe_url(sys.stdin.read())
        else:
            result = _dispatch(json.load(sys.stdin))
        json.dump(result, sys.stdout)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
