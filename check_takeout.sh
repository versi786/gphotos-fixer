#!/usr/bin/env bash
# check_takeout.sh — report motion-photo components and duplicate media.
# Usage: ./check_takeout.sh ["/path/to/Google Photos"] [--motion-only]
# Duplicates require hashing every media file, which is slow on large exports.

set -uo pipefail

motion_only=0
args=()
for arg in "$@"; do
  case $arg in
    --motion-only) motion_only=1 ;;
    *) args+=("$arg") ;;
  esac
done

SRC=${args[0]:-"$HOME/Downloads/Takeout/Google Photos"}
SRC=${SRC%/}
LIMIT=${LIMIT:-20}

if [[ ! -d $SRC ]]; then
  printf 'Input folder not found: %s\n' "$SRC" >&2
  exit 1
fi

if command -v md5sum >/dev/null 2>&1; then
  hash_file() { md5sum -- "$1" | cut -d' ' -f1; }
elif command -v md5 >/dev/null 2>&1; then
  hash_file() { md5 -q "$1"; }
else
  printf 'Need md5sum or md5 on PATH.\n' >&2
  exit 1
fi

base_name() {
  local n=$1 ext
  while [[ $n == *.* ]]; do
    ext=$(printf '%s' "${n##*.}" | tr '[:upper:]' '[:lower:]')
    case $ext in
      jpg|jpeg|png|gif|bmp|webp|tiff|tif|heic|heif|raw|cr2|nef|arw|dng|mp|mp~2|cover|mp4|mov|m4v)
        n=${n%.*} ;;
      *) break ;;
    esac
  done
  printf '%s' "$n"
}

img_exts=(jpg jpeg png gif bmp webp tiff tif heic heif raw cr2 nef arw dng)
vid_exts=(mp4 mov avi mkv wmv m4v 3gp mts)
motion_exts=(mp 'mp~2' cover)

find_args=()
for ext in "${img_exts[@]}" "${vid_exts[@]}" "${motion_exts[@]}"; do
  find_args+=( -iname "*.$ext" -o )
done
unset 'find_args[${#find_args[@]}-1]'

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

printf 'Scanning %s ...\n' "$SRC"
while IFS= read -r -d '' f; do
  dir=${f%/*}
  name=${f##*/}
  ext=$(printf '%s' "${name##*.}" | tr '[:upper:]' '[:lower:]')
  base=$(base_name "$name")
  case $ext in
    jpg|jpeg|png|gif|bmp|webp|tiff|tif|heic|heif|raw|cr2|nef|arw|dng)
      printf '%s\t%s\n' "$dir" "$base" >> "$tmp/stills" ;;
    mp|mp~2|cover)
      printf '%s\t%s\t%s\n' "$dir" "$base" "$f" >> "$tmp/motions" ;;
    mp4|mov|m4v)
      printf '%s\t%s\t%s\n' "$dir" "$base" "$f" >> "$tmp/lives" ;;
  esac
done < <(find "$SRC" -type f \( "${find_args[@]}" \) -print0)
touch "$tmp/stills" "$tmp/motions" "$tmp/lives"

awk -F '\t' '
  FILENAME == ARGV[1] { still[$1 SUBSEP $2] = 1; next }
  FILENAME == ARGV[2] { key = $1 SUBSEP $2
    if (key in still) print "PAIRED\t" $3
    else print "ORPHAN\t" $3; next }
  FILENAME == ARGV[3] { key = $1 SUBSEP $2
    if (key in still) print "LIVE\t" $3 }
' "$tmp/stills" "$tmp/motions" "$tmp/lives" > "$tmp/motion_result"

paired=$(grep -c '^PAIRED' "$tmp/motion_result" || true)
orphan=$(grep -c '^ORPHAN' "$tmp/motion_result" || true)
live=$(grep -c '^LIVE' "$tmp/motion_result" || true)
printf '\nMotion components\n'
printf '  Paired with a still (skipped by the tool): %s\n' "$paired"
printf '  Orphans (would be copied): %s\n' "$orphan"
printf '  Live Photo video pairs (skipped with --skip-live-videos): %s\n' "$live"
if (( orphan > 0 || live > 0 )); then
  n=0
  while IFS=$'\t' read -r kind path; do
    [[ $kind == ORPHAN || $kind == LIVE ]] || continue
    (( n++ ))
    (( n > LIMIT )) && break
    printf '    %-7s %s\n' "$kind" "$path"
  done < "$tmp/motion_result"
  (( orphan + live > LIMIT )) && printf '    ... more (set LIMIT to show all)\n'
fi

(( motion_only )) && exit 0

printf '\nHashing media for duplicates (this can take a while) ...\n'
while IFS= read -r -d '' f; do
  hash=$(hash_file "$f")
  rel=${f#"$SRC"/}
  top=${rel%%/*}
  case $top in
    Photos\ from\ [0-9]*|[0-9][0-9][0-9][0-9]*) tag=D ;;
    Trash|trash|Bin|bin|çöp\ kutusu) tag=T ;;
    *) tag=A ;;
  esac
  printf '%s\t%s\t%s\n' "$hash" "$tag" "$f"
done < <(find "$SRC" -type f \( "${find_args[@]}" \) -print0) \
  | sort -t $'\t' -k1,1 > "$tmp/hashes"

awk -F '\t' -v limit="$LIMIT" '
  function flush(    i) {
    if (n > 1) {
      groups++
      extra += n - 1
      if (hasA && hasD) cross++
      if (groups <= limit) {
        print "  " prev "  (" n " files)"
        for (i = 1; i <= n; i++) print "    " tags[i] "  " paths[i]
      }
    }
    n = 0; hasA = 0; hasD = 0
  }
  $1 != prev { flush(); prev = $1 }
  {
    n++
    tags[n] = $2
    paths[n] = $3
    if ($2 == "A") hasA = 1
    if ($2 == "D") hasD = 1
  }
  END {
    flush()
    printf "\nDuplicate groups: %d, extra copies: %d, dated/album groups: %d\n", groups, extra, cross
    printf "  D = dated folder, A = album folder, T = trash\n"
    if (groups > limit) printf "  ... %d more groups (set LIMIT to show more)\n", groups - limit
  }
' "$tmp/hashes"
