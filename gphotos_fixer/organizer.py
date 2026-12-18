"""
organizer.py
------------
Handles the actual file operations: scanning, copying, and date stamping.

Output structure
~~~~~~~~~~~~~~~~
<output>/
  YYYY/MM/          ← files from year folders (Photos from YYYY)
  albums/<name>/    ← files from album folders
  unknown_date/     ← files whose date could not be resolved
  suspicious_date/  ← files with a future timestamp (likely corrupt metadata)
"""

import hashlib
import os
import shutil
import re
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from . import date_resolver
from .progress import Progress

# Media file extensions that will be processed.
_IMAGE_EXTENSIONS: frozenset[str] = frozenset({
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp",
    ".tiff", ".tif", ".heic", ".heif",
    ".raw", ".cr2", ".nef", ".arw", ".dng",
})

_VIDEO_EXTENSIONS: frozenset[str] = frozenset({
    ".mp4", ".mov", ".avi", ".mkv", ".wmv",
    ".m4v", ".3gp", ".mts",
})

# Motion Photo video components (Pixel/Android "Motion Photo" .jpg+.mp pairs).
# Google Takeout sometimes ships these with a conflict suffix (.mp~2) or as
# a separate .cover thumbnail. A component whose still image is present in the
# same folder is skipped: the still already carries the photo, and the video
# would otherwise be copied on its own (usually into unknown_date/).
_MOTION_EXTENSIONS: frozenset[str] = frozenset({".mp", ".mp~2", ".cover"})

# iPhone "Live Photo" exports can be a still plus a separately named video.
# These are only skipped with --skip-live-videos, since a real video may
# legitimately share a still's name.
_LIVE_VIDEO_EXTENSIONS: frozenset[str] = frozenset({".mp4", ".mov", ".m4v"})

MEDIA_EXTENSIONS: frozenset[str] = (
    _IMAGE_EXTENSIONS | _VIDEO_EXTENSIONS | _MOTION_EXTENSIONS
)

# Folder names to skip entirely (case-insensitive).
_SKIP_FOLDERS: frozenset[str] = frozenset({"çöp kutusu", "trash", "bin"})

# Google Takeout localizes the "Photos from YYYY" folder name to the
# language the Google account was set to when the export was made. Each
# pattern must capture the 4-digit year in group 1.
_YEAR_FOLDER_PATTERNS: tuple[re.Pattern, ...] = (
    re.compile(r"^photos?\s+from\s+(\d{4})$", re.IGNORECASE),                    # English
    re.compile(r"^(\d{4})\s*y[ıi]l[ıi]na\s+ait\s+fotoğraflar$", re.IGNORECASE),  # Turkish
    re.compile(r"^fotos?\s+(?:de|von|from)\s+(\d{4})$", re.IGNORECASE),          # es/pt/de fallback
    # Last resort: a folder name that's just the bare year, nothing else
    # (older Takeout exports and some locales use this).
    re.compile(r"^(\d{4})$"),
)

def _base_name(name: str) -> str:
    """Strip stacked media suffixes: photo.jpg.cover → photo."""
    base = name
    while True:
        suffix = Path(base).suffix.lower()
        if (suffix not in _IMAGE_EXTENSIONS
                and suffix not in _MOTION_EXTENSIONS
                and suffix not in _LIVE_VIDEO_EXTENSIONS):
            return base
        base = Path(base).stem


@lru_cache(maxsize=32)
def _still_bases(parent: Path) -> frozenset[str]:
    """Base names of still images in *parent*, indexed once per directory."""
    try:
        names = os.listdir(parent)
    except OSError:
        return frozenset()
    return frozenset(
        _base_name(name)
        for name in names
        if Path(name).suffix.lower() in _IMAGE_EXTENSIONS
        and os.path.isfile(os.path.join(parent, name))
    )


def is_motion_companion(path: Path, *, include_videos: bool = False) -> bool:
    """
    True if *path* is a photo component whose still image lives in the same
    folder. Such components are skipped rather than copied standalone.

    With *include_videos*, paired .mp4/.mov/.m4v Live Photo videos also count.
    """
    suffix = path.suffix.lower()
    if suffix not in _MOTION_EXTENSIONS:
        if not include_videos or suffix not in _LIVE_VIDEO_EXTENSIONS:
            return False
    return _base_name(path.name) in _still_bases(path.parent)


class Stats(NamedTuple):
    copied:         int = 0
    skipped:        int = 0
    renamed:        int = 0
    no_date:        int = 0
    suspicious:     int = 0
    errors:         int = 0
    motion_skipped: int = 0
    live_skipped:   int = 0
    album_deduped:  int = 0

    def __add__(self, other: "Stats") -> "Stats":
        return Stats(
            self.copied         + other.copied,
            self.skipped        + other.skipped,
            self.renamed        + other.renamed,
            self.no_date        + other.no_date,
            self.suspicious     + other.suspicious,
            self.errors         + other.errors,
            self.motion_skipped + other.motion_skipped,
            self.live_skipped   + other.live_skipped,
            self.album_deduped  + other.album_deduped,
        )


def _md5(path: Path, chunk: int = 65536) -> str | None:
    """Return the MD5 hex digest of *path*, or None if the file is unreadable."""
    try:
        h = hashlib.md5()
        with open(path, "rb") as f:
            while data := f.read(chunk):
                h.update(data)
        return h.hexdigest()
    except (PermissionError, OSError):
        return None


def _say(message: str) -> None:
    """Default logger: same behaviour as the old print(..., flush=True)."""
    print(message, flush=True)


def _file_size(path: Path) -> int:
    """Size of *path* in bytes, or 0 if it can't be read."""
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _set_mtime(path: Path, dt: datetime) -> None:
    """Set the file's modification time to *dt*."""
    try:
        ts = dt.timestamp()
        os.utime(path, (ts, ts))
    except OSError:
        pass


class _VirtualFile(NamedTuple):
    size: int
    md5: str | None


def _safe_copy(
    src: Path,
    dst: Path,
    dt: datetime | None,
    dry_run: bool,
    virtual_seen: dict[Path, _VirtualFile] | None = None,
    log=_say,
) -> str:
    """
    Copy *src* to *dst* and optionally fix the modification timestamp.

    Returns one of: 'copied', 'skipped', 'renamed', 'error'.

    If *dst* already exists:
    - different size → cannot be the same file → append _1, _2 … then copy
    - same size, same MD5 → skip (no copy)
    - same size, different MD5 → append _1, _2 … then copy

    When *dry_run* is True no files are written to disk, but duplicate/
    conflict detection is still simulated via *virtual_seen* — a dict
    shared across the whole run that tracks which destination paths
    "would" exist, with their size and MD5, so dry-run stats match a real run.
    Without *virtual_seen*, dry-run falls back to the old (inaccurate)
    behaviour of always reporting 'copied'.

    If the source file is unreadable (corrupted, locked, permission denied),
    the function returns 'error' and logs a warning — it never raises.
    """
    if dry_run:
        if virtual_seen is None:
            return "copied"

        on_disk = dst.exists()
        seen = on_disk or dst in virtual_seen
        existing_size = _file_size(dst) if on_disk else 0
        existing_hash: str | None = None
        if dst in virtual_seen:
            existing_size, existing_hash = virtual_seen[dst]

        src_size = _file_size(src)
        if seen:
            src_hash = _md5(src)
            if src_hash is None:
                return "error"
            # A size mismatch proves different content, so the destination
            # never needs to be hashed in that case.
            same = src_size == existing_size
            if same and existing_hash is None:
                existing_hash = _md5(dst)
            if same and src_hash == existing_hash:
                return "skipped"
            stem, suffix = dst.stem, dst.suffix
            i = 1
            candidate = dst
            while candidate.exists() or candidate in virtual_seen:
                candidate = dst.parent / f"{stem}_{i}{suffix}"
                i += 1
            virtual_seen[candidate] = _VirtualFile(src_size, src_hash)
            return "renamed"

        virtual_seen[dst] = _VirtualFile(src_size, _md5(src))
        return "copied"

    dst.parent.mkdir(parents=True, exist_ok=True)

    if dst.exists():
        # Different sizes cannot be the same file, so hashing can be skipped
        # entirely in that case.
        same_size = _file_size(src) == _file_size(dst)
        src_hash = _md5(src) if same_size else None
        dst_hash = _md5(dst) if same_size else None
        # If src is unreadable, treat as error; if dst is unreadable, skip the
        # equality check and fall through to rename (safer than silently skipping).
        if same_size and src_hash is None:
            log(f"  ✗ skipped (unreadable): {src.name}")
            return "error"
        if same_size and src_hash == dst_hash:
            return "skipped"
        stem, suffix = dst.stem, dst.suffix
        i = 1
        while dst.exists():
            dst = dst.parent / f"{stem}_{i}{suffix}"
            i += 1
        try:
            shutil.copy2(src, dst)
        except (PermissionError, OSError) as e:
            log(f"  ✗ skipped (unreadable): {src.name} — {e}")
            return "error"
        if dt:
            _set_mtime(dst, dt)
        return "renamed"

    try:
        shutil.copy2(src, dst)
    except (PermissionError, OSError) as e:
        log(f"  ✗ skipped (unreadable): {src.name} — {e}")
        return "error"
    if dt:
        _set_mtime(dst, dt)
    return "copied"


def _destination(photo: Path, dst_root: Path, album: str | None,
                 current_year: int, dt: datetime | None) -> tuple[Path, str]:
    """
    Return (destination_path, category) for *photo*, given its already
    resolved date *dt* (None if unknown).

    category is one of: 'normal', 'no_date', 'suspicious'
    """
    if album is not None:
        return dst_root / "albums" / album / photo.name, "normal"

    if dt is None:
        return dst_root / "unknown_date" / photo.name, "no_date"

    if dt.year > current_year:
        return dst_root / "suspicious_date" / str(dt.year) / photo.name, "suspicious"

    return dst_root / str(dt.year) / f"{dt.month:02d}" / photo.name, "normal"


class Scan(NamedTuple):
    count:   int   # media files that will actually be processed
    size:    int   # their total size in bytes
    trashed: int = 0  # media files left out because they are in a Trash folder
    motion:  int = 0  # motion components skipped because their still is present
    live:    int = 0  # paired Live Photo videos skipped with --skip-live-videos


def scan_media(
    folder: Path, *, skip_trash: bool = False, skip_live_videos: bool = False,
) -> Scan:
    """
    Count the media files under *folder* recursively, and sum their sizes.

    With *skip_trash*, media inside a top-level Trash folder (the same folders
    classify_folders() skips) is reported in `.trashed` instead of being
    counted. Motion components whose still is present are reported in `.motion`
    (or `.live` for paired videos) instead. The totals then match what a Takeout
    run really processes; otherwise the summary would claim files went "missing".
    """
    count = total = trashed = motion = live = 0
    depth = len(folder.parts)
    for f in folder.rglob("*"):
        if f.suffix.lower() not in MEDIA_EXTENSIONS or not f.is_file():
            continue
        if skip_trash and f.parts[depth].lower() in _SKIP_FOLDERS:
            trashed += 1
            continue
        if is_motion_companion(f):
            motion += 1
            continue
        if skip_live_videos and is_motion_companion(f, include_videos=True):
            live += 1
            continue
        count += 1
        total += _file_size(f)
    return Scan(count, total, trashed, motion, live)


def count_media(folder: Path) -> int:
    """Count media files under *folder* recursively."""
    return scan_media(folder).count


def classify_folders(
    base: Path,
) -> tuple[dict[int, Path], list[Path]]:
    """
    Split *base*'s immediate subdirectories into:
      - year_folders: mapping {year: path} for "Photos from YYYY" folders
      - album_folders: all other folders (trash folders excluded)
    """
    year_folders: dict[int, Path] = {}
    album_folders: list[Path] = []

    for folder in base.iterdir():
        if not folder.is_dir():
            continue
        if folder.name.lower() in _SKIP_FOLDERS:
            continue
        year = None
        for pattern in _YEAR_FOLDER_PATTERNS:
            m = pattern.match(folder.name.strip())
            if m:
                year = int(m.group(1))
                break
        if year is not None:
            year_folders[year] = folder
        else:
            album_folders.append(folder)

    return year_folders, album_folders


def process_folder(
    src_folder: Path,
    dst_root: Path,
    *,
    album: str | None = None,
    dry_run: bool = False,
    verbose: bool = True,
    virtual_seen: dict[Path, _VirtualFile] | None = None,
    progress: Progress | None = None,
    dedup_hashes: dict[int, set[str]] | None = None,
    skip_live_videos: bool = False,
) -> Stats:
    """
    Process all media files under *src_folder*.

    Parameters
    ----------
    src_folder   : source directory to scan recursively
    dst_root     : root of the output directory
    album        : if set, place files under albums/<album>/
    dry_run      : simulate without writing any files
    verbose      : print a line per file
    virtual_seen : shared dict (pass the SAME dict across every call in a
                   dry-run) used to simulate duplicate/conflict detection
                   without touching disk. Ignored when dry_run is False.
    progress     : optional Progress shared across every call; advanced once
                   per file (by the file's size) and used for all output.
    dedup_hashes : shared {size: {md5}} index of content already placed in an
                   album. Album calls add to it; year-folder calls skip files
                   found in it. Indexing by size avoids hashing files that
                   cannot have a match.
    skip_live_videos : also skip .mp4/.mov/.m4v files paired with a still.
    """
    current_year = datetime.now().year
    counters = {"copied": 0, "skipped": 0, "renamed": 0,
                "no_date": 0, "suspicious": 0, "errors": 0,
                "motion_skipped": 0, "live_skipped": 0, "album_deduped": 0}
    log = progress.write if progress else _say

    for photo in src_folder.rglob("*"):
        if not photo.is_file():
            continue
        if photo.suffix.lower() not in MEDIA_EXTENSIONS:
            continue

        size = _file_size(photo) if (progress or dedup_hashes is not None) else 0
        if is_motion_companion(photo):
            counters["motion_skipped"] += 1
            if verbose:
                log(f"  - {photo.name} [motion companion of a still; skipped]")
            if progress:
                progress.advance(size)
            continue

        if skip_live_videos and is_motion_companion(photo, include_videos=True):
            counters["live_skipped"] += 1
            if verbose:
                log(f"  - {photo.name} [Live Photo video of a still; skipped]")
            if progress:
                progress.advance(size)
            continue

        src_hash: str | None = None
        if dedup_hashes is not None:
            if album is not None:
                src_hash = _md5(photo)
                if src_hash is not None and src_hash in dedup_hashes.get(size, ()):
                    counters["album_deduped"] += 1
                    if verbose:
                        log(f"  - {photo.name} [duplicate album photo; skipped]")
                    if progress:
                        progress.advance(size)
                    continue
            elif size in dedup_hashes:
                src_hash = _md5(photo)
                if src_hash is not None and src_hash in dedup_hashes[size]:
                    counters["album_deduped"] += 1
                    if verbose:
                        log(f"  - {photo.name} [already in an album; skipped]")
                    if progress:
                        progress.advance(size)
                    continue

        dt = date_resolver.resolve(photo)
        dst, category = _destination(photo, dst_root, album, current_year, dt)

        result = _safe_copy(photo, dst, dt, dry_run, virtual_seen, log)

        if (dedup_hashes is not None and album is not None
                and src_hash is not None and result != "error"):
            dedup_hashes.setdefault(size, set()).add(src_hash)

        if category == "no_date":
            counters["no_date"] += 1
        elif category == "suspicious":
            counters["suspicious"] += 1

        if result == "error":
            counters["errors"] += 1
        else:
            counters[result] += 1

        if verbose:
            symbol = {"copied": "✓", "skipped": "=", "renamed": "~", "error": "✗"}.get(result, "?")
            tag = {"no_date": " [no date]", "suspicious": " [suspicious date]"}.get(
                category, ""
            )
            # Error lines are already printed inside _safe_copy with full detail;
            # skip reprinting them here to avoid duplication.
            if result != "error":
                log(f"  {symbol} {photo.name}{tag}")

        if progress:
            progress.advance(size)

    return Stats(**counters)
