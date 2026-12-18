"""
cli.py
------
Command-line interface for gphotos-fixer.

Usage (interactive):
    python -m gphotos_fixer

Usage (non-interactive):
    python -m gphotos_fixer --input /path/to/Google Photos --output /path/to/out
    python -m gphotos_fixer --input ... --output ... --dry-run
"""

import argparse
import sys
from pathlib import Path

from . import __version__
from .organizer import classify_folders, scan_media, process_folder, Stats
from .progress import Progress, fmt_bytes
from .date_resolver import pillow_available


# ── Helpers ───────────────────────────────────────────────────────────────────

def _print_banner() -> None:
    print("=" * 62)
    print("  gphotos-fixer  v" + __version__)
    print("  Google Photos Takeout Organizer")
    print("=" * 62)


def _print_summary(stats: Stats, source_count: int, dry_run: bool) -> None:
    output_count = stats.copied + stats.renamed
    missing = (source_count - output_count - stats.skipped
               - stats.errors - stats.album_deduped)

    dry_tag = "  [DRY RUN — no files were written]\n" if dry_run else ""

    print("\n" + "=" * 62)
    print("  Done!" + (" (dry run)" if dry_run else ""))
    print(dry_tag, end="")
    print(f"  📥 Source files       : {source_count}")
    print(f"  ✓  Copied             : {stats.copied}")
    print(f"  =  Skipped (duplicate): {stats.skipped}")
    if stats.motion_skipped:
        print(f"  -  Motion companions skipped: {stats.motion_skipped}")
    if stats.live_skipped:
        print(f"  -  Live Photo videos skipped: {stats.live_skipped}")
    if stats.album_deduped:
        print(f"  -  Album duplicates skipped: {stats.album_deduped}")
    print(f"  ~  Renamed (conflict) : {stats.renamed}")
    print(f"  ?  No date found      : {stats.no_date}  → unknown_date/")
    print(f"  ⚠  Suspicious date    : {stats.suspicious}  → suspicious_date/")

    if stats.errors > 0:
        print(f"  ✗  Read errors        : {stats.errors}  (corrupted or locked files — skipped)")

    if missing > 0:
        print(f"\n  ❌ MISSING: {missing} file(s) may not have been transferred!")
        print(f"     (source: {source_count}, output: {output_count + stats.skipped})")
    else:
        print(f"\n  ✅ All files accounted for.")
    print("=" * 62)


# ── Interactive mode ──────────────────────────────────────────────────────────

def _ask_path(prompt: str) -> Path:
    while True:
        raw = input(f"  {prompt}: ").strip()
        if raw:
            return Path(raw)
        print("  Please enter a path.")


def _interactive(dry_run: bool) -> tuple[Path, Path]:
    print()
    print("── Input folder ─────────────────────────────────────────────")
    print("  This is the 'Google Photos' folder inside your Takeout export.")
    input_dir = _ask_path("Input path")

    print()
    print("── Output folder ────────────────────────────────────────────")
    print("  Destination folder for organised photos (will be created if needed).")
    output_dir = _ask_path("Output path")

    print()
    print(f"  📂 Input  : {input_dir}")
    print(f"  📂 Output : {output_dir}")
    if dry_run:
        print("  🔍 Mode   : DRY RUN (no files will be written)")
    print()
    answer = input("  Start? [Y/n]: ").strip().lower()
    if answer and answer not in ("y", "yes", "e", "evet"):
        print("Aborted.")
        sys.exit(0)

    return input_dir, output_dir


# ── Main entry point ──────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="gphotos-fixer",
        description="Organize a Google Photos Takeout export into a clean folder structure.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Interactive mode
  python -m gphotos_fixer

  # Non-interactive
  python -m gphotos_fixer --input ~/Takeout/Google\\ Photos --output ~/Photos

  # Dry run (no files written)
  python -m gphotos_fixer --input ~/Takeout/Google\\ Photos --output ~/Photos --dry-run

  # Fix dates in a plain folder of photos (not a Takeout export)
  python -m gphotos_fixer --input ~/sdcard_photos --output ~/fixed --flat
""",
    )
    parser.add_argument(
        "--input", "-i", metavar="DIR",
        help="Path to the 'Google Photos' folder inside your Takeout export.",
    )
    parser.add_argument(
        "--output", "-o", metavar="DIR",
        help="Destination folder for organised photos.",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Scan and report without copying any files.",
    )
    parser.add_argument(
        "--flat", action="store_true",
        help=(
            "Treat --input as a plain folder of photos/videos (NOT a Takeout "
            "export) — no 'Photos from YYYY' / album structure expected. "
            "Every file is recursively scanned and organized purely by the "
            "date resolved from its EXIF data (or filename pattern as a "
            "fallback). Useful for fixing dates corrupted by moving files "
            "between phone storage and an SD card, cloud sync tools, etc."
        ),
    )
    parser.add_argument(
        "--skip-live-videos", action="store_true",
        help=(
            "Skip .mp4/.mov/.m4v files that share a filename with a still in "
            "the same folder (iPhone Live Photo style exports)."
        ),
    )
    parser.add_argument(
        "--dedup-global", action="store_true",
        help=(
            "Albums take priority: process album folders first, then skip any "
            "dated-folder file whose content is already in an album. Identical "
            "files in two albums are also copied only once. Takeout mode only."
        ),
    )
    parser.add_argument(
        "--quiet", "-q", action="store_true",
        help="Suppress per-file output; only show the summary.",
    )
    parser.add_argument(
        "--no-progress", action="store_true",
        help=(
            "Disable the progress bar / ETA. By default a progress bar is "
            "shown on stderr, even with --quiet."
        ),
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}",
    )
    args = parser.parse_args(argv)

    _print_banner()

    if not pillow_available():
        print("\n⚠  Pillow is not installed — EXIF date extraction disabled.")
        print("   Install it with: pip install Pillow\n")

    # Resolve paths
    if args.input and args.output:
        input_dir  = Path(args.input)
        output_dir = Path(args.output)
        if args.dry_run:
            print("\n🔍 DRY RUN — no files will be written.\n")
    else:
        input_dir, output_dir = _interactive(dry_run=args.dry_run)

    if not input_dir.exists():
        print(f"\n❌ Input folder not found: {input_dir}")
        sys.exit(1)

    # Scan source
    print("\n🔍 Scanning source folder…")
    # In Takeout mode a top-level Trash folder is skipped on purpose, so it
    # must not count towards the totals. --flat processes everything.
    source_count, source_bytes, trashed, motion_skipped, live_skipped = scan_media(
        input_dir, skip_trash=not args.flat,
        skip_live_videos=args.skip_live_videos,
    )
    print(f"   Found {source_count} media file(s) ({fmt_bytes(source_bytes)}).")
    if motion_skipped:
        print(f"   Skipped {motion_skipped} motion companion file(s) "
              "(a matching still exists in the same folder).")
    if live_skipped:
        print(f"   Skipped {live_skipped} Live Photo video(s) "
              "(a matching still exists in the same folder).")
    if trashed:
        print(f"   Skipped {trashed} file(s) in the Trash folder. To organize them too,")
        print("   run again with --flat and --input pointing at that Trash folder.")
    print()

    # Progress goes to stderr and is shown even with --quiet (that's the
    # whole point: a quiet run on a big export should not look frozen).
    progress = Progress(
        source_count, source_bytes,
        enabled=not args.no_progress,
        verbose=not args.quiet,
    )

    if args.flat:
        virtual_seen: dict = {} if args.dry_run else None
        print("── Flat mode: organizing purely by resolved EXIF/filename date ──")
        with progress:
            total = process_folder(
                input_dir, output_dir,
                dry_run=args.dry_run,
                verbose=not args.quiet,
                virtual_seen=virtual_seen,
                progress=progress,
                skip_live_videos=args.skip_live_videos,
            )
        _print_summary(total, source_count, dry_run=args.dry_run)
        return

    year_folders, album_folders = classify_folders(input_dir)

    # Guard against pointing --input at the Takeout root (or any folder one
    # level above where it should be) instead of the "Google Photos" folder
    # itself. In that case classify_folders finds zero "Photos from YYYY"
    # folders and silently treats the *entire* export as one giant album,
    # flattening all year/album structure into albums/<that folder's name>/.
    if not year_folders:
        nested_hit = None
        for folder in album_folders:
            nested_year, _ = classify_folders(folder)
            if nested_year:
                nested_hit = folder
                break
        print("\n❌ No \"Photos from YYYY\" folders found directly inside the input folder.")
        if nested_hit:
            print(f"   It looks like '{nested_hit.name}/' inside your input folder is")
            print("   the actual 'Google Photos' folder from your Takeout export.")
            print(f"   Try again with --input pointing to: {nested_hit}")
        else:
            print("   Make sure --input points to the 'Google Photos' folder found")
            print("   inside your extracted Takeout export, not the Takeout root,")
            print("   a zip file, or an album folder within it.")
        sys.exit(1)

    total = Stats()
    # Shared across every process_folder call so dry-run duplicate/conflict
    # detection matches what a real run would produce, even across
    # different year/album folders.
    virtual_seen: dict = {} if args.dry_run else None
    # With --dedup-global, album content is indexed first so identical files
    # in the dated folders can be skipped.
    dedup_hashes: dict[int, set[str]] | None = {} if args.dedup_global else None

    year_tasks = [(year_folders[y], None) for y in sorted(year_folders)]
    album_dirs = (sorted(album_folders, key=lambda f: f.name)
                  if args.dedup_global else album_folders)
    album_tasks = [(folder, folder.name) for folder in album_dirs]
    sections = (
        [("album", album_tasks), ("year", year_tasks)] if args.dedup_global
        else [("year", year_tasks), ("album", album_tasks)]
    )

    with progress:
        for kind, tasks in sections:
            if kind == "year":
                print(f"── Year folders ({len(tasks)}) ──────────────────────────────────")
            else:
                print(f"── Album folders ({len(tasks)}) ─────────────────────────────────")
            marker = "📅" if kind == "year" else "📁"
            for folder, album in tasks:
                progress.write(f"\n{marker} {folder.name}")
                s = process_folder(
                    folder, output_dir,
                    album=album,
                    dry_run=args.dry_run,
                    verbose=not args.quiet,
                    virtual_seen=virtual_seen,
                    progress=progress,
                    dedup_hashes=dedup_hashes,
                    skip_live_videos=args.skip_live_videos,
                )
                total = total + s

    _print_summary(total, source_count, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
