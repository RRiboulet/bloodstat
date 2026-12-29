#!/usr/bin/env bash
# Conservative, deterministic formatting checks for .blood source files.
#
# Blood 0.0.26 ships no formatter, so this enforces a small formatting subset:
# LF line endings, a final newline, no trailing whitespace, and no indentation
# tabs. With no arguments it checks only tracked *.blood files, so untracked
# or generated files are ignored. Pass explicit paths to check other files.
set -euo pipefail
export LC_ALL=C

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(git -C "$script_dir" rev-parse --show-toplevel)"

files=()
if [ "$#" -gt 0 ]; then
  files=("$@")
else
  while IFS= read -r -d '' path; do
    files+=("$repo_root/$path")
  done < <(git -C "$repo_root" ls-files -z -- '*.blood')
fi

status=0
for file in "${files[@]}"; do
  if [ ! -f "$file" ]; then
    printf '%s: not a regular file\n' "$file" >&2
    status=1
    continue
  fi

  awk -v path="$file" '
    function report(line, msg) {
      printf "%s:%d: %s\n", path, line, msg > "/dev/stderr"
      bad = 1
    }
    {
      text = $0
      if (index(text, "\r") > 0) report(FNR, "CR byte found; use LF line endings")
      sub(/\r$/, "", text)
      if (text ~ /[ \t]+$/) report(FNR, "trailing whitespace")
      if (text ~ /^[ \t]*\t/) report(FNR, "tab indentation; use spaces")
    }
    END { exit bad ? 1 : 0 }
  ' "$file" || status=1

  if [ "$(tail -c 1 -- "$file" | wc -l)" -ne 1 ]; then
    printf '%s: missing final newline\n' "$file" >&2
    status=1
  fi
done

if [ "$status" -eq 0 ]; then
  printf 'ok: %d .blood file(s) pass limited formatting checks\n' "${#files[@]}"
fi
exit "$status"
