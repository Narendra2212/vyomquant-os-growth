#!/usr/bin/env bash
# Build a Linux-side virtualenv for running the test suite inside WSL.
#
# WHY THIS EXISTS. The suite needs PostgreSQL, and the cluster lives inside WSL. Reaching it
# from a Windows-side Python goes through WSL's localhost relay, which on this host drops out
# part-way through a long run: `db.q` opens a fresh connection per statement, so a full run makes
# tens of thousands of them and the relay gives up. The failures that produces are
# `psycopg.errors.ConnectionTimeout` at setup -- infrastructure noise that looks like test
# errors and hides real ones.
#
# Running the suite inside WSL removes the relay from the path entirely: Python and PostgreSQL
# are then on the same side of the boundary and talk over 127.0.0.1 or the Unix socket.
#
# Usage, from the repository root:
#   wsl -d Ubuntu-24.04 -u root -- bash scripts/wsl_testenv.sh
#   wsl -d Ubuntu-24.04 -u root -- bash scripts/wsl_run_tests.sh tests/test_vizard.py
set -euo pipefail

ENV_DIR=/opt/vqtestenv

apt-get install -y python3-venv >/dev/null 2>&1 || true
python3 -m venv "$ENV_DIR"

# The runtime requirements, plus the three test-only packages that deliberately stay out of
# growth_api/requirements.txt because the Dockerfile installs that file into the runtime image.
"$ENV_DIR/bin/pip" install -q --upgrade pip
"$ENV_DIR/bin/pip" install -q \
  'psycopg[binary]==3.2.*' \
  'fastapi==0.115.*' \
  'pydantic>=2.7' \
  'python-multipart==0.0.*' \
  'openai>=1.60' \
  'sentry-sdk==2.*' \
  'uvicorn[standard]==0.32.*' \
  'cryptography>=43.0' \
  pytest httpx hypothesis

"$ENV_DIR/bin/python" -c 'import psycopg, fastapi, pytest, hypothesis, sentry_sdk; print("WSL test env ready")'
