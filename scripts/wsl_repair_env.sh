#!/usr/bin/env bash
# Repair the WSL test virtualenv after a filesystem fault.
#
# WHY THIS EXISTS. A WSL VHD fault left `/opt/vqtestenv/.../site-packages/openai` unreadable:
# every import raised `OSError: [Errno 5] Input/output error`, which pytest reported as 29
# collection errors that looked like application breakage rather than a corrupt file. Removing
# the package directory and reinstalling fixes it; `--force-reinstall` alone does not, because
# pip cannot read the existing metadata either.
#
# Usage, from the repository root:
#   wsl -d Ubuntu-24.04 -u root -- bash scripts/wsl_repair_env.sh
set -uo pipefail
ENV_DIR=/opt/vqtestenv
SITE="$ENV_DIR/lib/python3.12/site-packages"

echo "== removing unreadable package trees =="
# Any directory whose listing fails is corrupt. Remove rather than trust it.
for pkg in openai hypothesis pytest httpx psycopg fastapi; do
  if [ -e "$SITE/$pkg" ] && ! ls "$SITE/$pkg" >/dev/null 2>&1; then
    echo "  corrupt: $pkg"
    rm -rf "$SITE/$pkg" "$SITE/$pkg"-* 2>/dev/null || true
  fi
done
# openai is the one known bad tree; remove unconditionally so the reinstall is clean.
rm -rf "$SITE/openai" "$SITE"/openai-* 2>/dev/null || true

echo "== reinstalling the full test dependency set =="
"$ENV_DIR/bin/pip" install -q --no-cache-dir --force-reinstall \
  'psycopg[binary]==3.2.*' \
  'fastapi==0.115.*' \
  'pydantic>=2.7' \
  'python-multipart==0.0.*' \
  'openai>=1.60' \
  'sentry-sdk==2.*' \
  'uvicorn[standard]==0.32.*' \
  pytest httpx hypothesis 2>&1 | tail -20

echo "== verifying every import the suite needs =="
"$ENV_DIR/bin/python" - <<'PY'
import importlib
mods = ["psycopg", "fastapi", "pydantic", "multipart", "openai",
        "sentry_sdk", "uvicorn", "pytest", "httpx", "hypothesis"]
bad = []
for m in mods:
    try:
        importlib.import_module(m)
    except Exception as exc:
        bad.append(f"{m}: {type(exc).__name__}: {exc}")
if bad:
    print("STILL BROKEN:")
    for line in bad:
        print("  " + line)
    raise SystemExit(1)
print("all test imports resolve")
PY
