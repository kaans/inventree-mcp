"""Rules for uploading files from the server's own file system to InvenTree."""

from __future__ import annotations

import mimetypes
import os
import re
from collections.abc import Iterable
from pathlib import Path

EXTRA_TYPES = {
    ".kicad_mod": "text/plain",
    ".kicad_sym": "text/plain",
    ".step": "model/step",
    ".stp": "model/step",
}


class UploadRefused(ValueError):
    """A file may not be uploaded. The message names the rule, never the file's content."""


def _norm(p: Path) -> str:
    return os.path.normcase(str(p))


def _is_within(path: Path, root: Path) -> bool:
    p, r = _norm(path), _norm(root)
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def check_upload_path(
    path: str,
    upload_dirs: Iterable[Path],
    max_bytes: int,
    protected_dirs: Iterable[Path] = (),
    protected_files: Iterable[Path] = (),
    cwd: Path | None = None,
) -> tuple[Path, int]:
    """Resolve path (relative to cwd) and check it may be uploaded. Returns (resolved path, size)."""
    p = Path(path).expanduser()
    if not p.is_absolute():
        p = (cwd or Path.cwd()) / p
    try:
        resolved = p.resolve(strict=True)  # follows symlinks
    except (FileNotFoundError, NotADirectoryError):
        raise UploadRefused(f"{path}: file not found") from None
    except OSError as e:
        raise UploadRefused(f"{path}: cannot be read ({e.strerror or type(e).__name__})") from None
    if not resolved.is_file():
        raise UploadRefused(f"{path}: not a regular file")

    roots = [Path(d).expanduser().resolve() for d in upload_dirs]
    root = next((r for r in roots if _is_within(resolved, r)), None)
    if root is None:
        allowed = os.pathsep.join(str(r) for r in roots) or "(none)"
        raise UploadRefused(
            f"{path}: outside the upload folders ({allowed}); see INVENTREE_MCP_UPLOAD_DIRS"
        )
    if any(_is_within(resolved, Path(d).expanduser().resolve()) for d in protected_dirs) or any(
        _norm(resolved) == _norm(Path(f).expanduser().resolve()) for f in protected_files
    ):
        raise UploadRefused(f"{path}: the server's token cache and env files are never uploaded")

    below = resolved.parts[len(root.parts):]
    if any(part.startswith(".") for part in below):
        raise UploadRefused(f"{path}: files in dot folders and dot files are never uploaded")

    size = resolved.stat().st_size
    if size > max_bytes:
        raise UploadRefused(
            f"{path}: {size / 1e6:.1f} MB is over the limit of {max_bytes / 1e6:g} MB "
            "(INVENTREE_MCP_UPLOAD_MAX_MB)"
        )
    return resolved, size


def check_file_name(name: str) -> str:
    """A name for the stored file: not empty, no folders."""
    name = name.strip()
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        raise UploadRefused(f"'{name}' is not a file name (no folders allowed)")
    return name


def guess_content_type(name: str) -> str:
    suffix = Path(name).suffix.lower()
    if suffix in EXTRA_TYPES:
        return EXTRA_TYPES[suffix]
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def same_file_name(stored: str | None, wanted: str) -> bool:
    """True if InvenTree's stored file name is wanted, also when the storage renamed it on a
    clash (Django appends '_' and 7 random letters/digits before the extension)."""
    if not stored:
        return False
    if stored == wanted:
        return True
    w = Path(wanted)
    stem, suffix = (w.name[: -len(w.suffix)], w.suffix) if w.suffix else (w.name, "")
    return re.fullmatch(re.escape(stem) + r"_[A-Za-z0-9]{7}" + re.escape(suffix), stored) is not None
