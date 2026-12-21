#!/usr/bin/env bash
set -euo pipefail
repo_root=$(git rev-parse --show-toplevel)
scan_dir=$(mktemp -d "${TMPDIR:-/tmp}/stlc-secret-scan.XXXXXX")
trap 'rm -rf "$scan_dir"' EXIT
curl --fail --silent --show-error --location \
  https://github.com/gitleaks/gitleaks/releases/download/v8.30.0/gitleaks_8.30.0_linux_x64.tar.gz \
  --output "$scan_dir/gitleaks.tar.gz"
printf '%s  %s\n' '79a3ab579b53f71efd634f3aaf7e04a0fa0cf206b7ed434638d1547a2470a66e' "$scan_dir/gitleaks.tar.gz" | sha256sum --check --status
tar -xzf "$scan_dir/gitleaks.tar.gz" -C "$scan_dir" gitleaks
# Only copy versioned files. Local .env, run evidence and customer-review notes stay outside the scan.
python - "$repo_root" "$scan_dir/source" <<'PY'
import shutil, subprocess, sys
from pathlib import Path
root, destination = map(Path, sys.argv[1:])
for name in subprocess.check_output(['git', 'ls-files', '-z'], cwd=root).decode().split('\0'):
    if not name:
        continue
    source = root / name
    if not source.is_file() or source.is_symlink():
        continue
    target = destination / name
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
PY
"$scan_dir/gitleaks" dir --redact --no-banner "$scan_dir/source"
