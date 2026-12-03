---
inclusion: always
---
# VyomQuant Growth OS: project rules

This repo is the business-automation system for VyomQuant (an algorithmic crypto trading SaaS):
creator discovery + outreach, a zero-upfront creator revenue-share program (20-40%), a user referral
program, lifecycle emails, multi-platform content, launch-platform tracking and partnerships.

Architecture: n8n (schedules/integrations only) → growth-api (FastAPI, all business logic) →
PostgreSQL. Claude API drafts and scores. Every outbound message passes `compliance.check()` and
human approval at `/approvals`.

## Non-negotiable rules
- Admin pages require a signed-in user with the right role (`require_role` in `auth.py`). Never add an admin page
  or form handler without a role dependency, and never weaken password hashing, throttling or the same-origin check.
- Never bypass, weaken or skip the compliance gate (`growth_api/app/compliance.py`) or the approval step.
- Never add claims about VyomQuant that are not in `growth_api/app/data/product_facts.json`.
  Never add any profit, return or win-rate claim anywhere.
- Money logic (`affiliates.py`, `referrals.py`) changes require new or updated tests in `tests/` covering
  the change, including refunds and duplicates.
- Never print, log, echo or commit secrets or `.env`. Never read values back from SSM SecureString
  parameters into chat output.
- Schema changes go in a new numbered, idempotent file in `growth_api/app/sql/`; never edit an applied file's
  meaning, and never rely on docker-entrypoint init scripts (they only run on an empty volume).
- After editing `scripts/build_workflows.py`, regenerate with `python scripts/build_workflows.py`.
- Run the test suite before declaring any task done:
  `docker run -d --rm --name vqpg -e POSTGRES_USER=growth -e POSTGRES_PASSWORD=growth -e POSTGRES_DB=vqtest -p 5433:5432 postgres:16`
  then `GROWTH_DB_URL=postgresql://growth:growth@127.0.0.1:5433/vqtest pytest tests/ -q` (bash), or in Windows PowerShell:
  `$env:GROWTH_DB_URL='postgresql://growth:growth@127.0.0.1:5433/vqtest'; pytest tests/ -q`. Tables are created by the tests.
  `pytest.ini` sets `pythonpath = .` and `testpaths = tests`, so a bare `pytest` resolves
  `growth_api` and collects only `tests/`. Without that file both fail: imports raise
  ModuleNotFoundError, and collection walks the vendored product trees for about 19 minutes.
  Use 127.0.0.1, not localhost: a separate Windows PostgreSQL may already hold port 5432.
  If Docker is unavailable, a native PostgreSQL cluster works. On the current Windows host one
  already exists on port 5434 with database `vqtest`, started with
  `& "C:\Program Files\PostgreSQL\16\bin\pg_ctl.exe" -D "$env:LOCALAPPDATA\Temp\vqtestdb" -o '-p 5434' start`,
  so the only variable needed is
  `$env:GROWTH_DB_URL='postgresql://growth:growth@127.0.0.1:5434/vqtest'`.
  That postmaster dies when the shell call that started it is killed, and a full run takes about
  27 minutes, so start it and run the suite in one command or start it in the background.
  PostgreSQL inside WSL also works, started with
  `wsl -d Ubuntu-24.04 -u root -- systemctl start postgresql`, and the distro must
  stay alive for the whole run.
  **On this host, run the suite inside WSL rather than from Windows against it.** A Windows-side
  Python reaches the WSL cluster through WSL's localhost relay, and `db.q` opens a fresh
  connection per statement, so a full run makes tens of thousands of them and the relay gives up
  part-way. That surfaces as dozens of `psycopg.errors.ConnectionTimeout` errors at *setup*,
  which read like test errors, hide real failures, and move around between runs. Restarting WSL
  fixes it only briefly. Two scripts remove the boundary from the path:
  `wsl -d Ubuntu-24.04 -u root -- bash scripts/wsl_testenv.sh` once, to build a Linux-side
  virtualenv, then
  `wsl -d Ubuntu-24.04 -u root -- bash scripts/wsl_run_tests.sh -q` to run. That recreates the
  database first, unsets the six variables the suite sets with `os.environ.setdefault` (an
  exported `ADMIN_USER` is what makes `test_growth.py` fail with 401s), and is about three times
  faster: a full run is roughly 85 minutes rather than failing at hour two.
  For a backgrounded full run use `scripts/wsl_full_bg.sh`, but note WSL kills background
  processes when the invoking session exits, so the `wsl.exe` call has to stay alive on the
  Windows side -- start it as a background process there, not with `nohup` inside WSL.
  If a run is interrupted, recreate the database first:
  `dropdb vqtest && createdb -O growth vqtest`. This matters more than it sounds: a half-finished
  run leaves rows that make *later, unrelated* modules fail, and a stray `pytest` still writing
  to the same database produces failures that disappear when you investigate them.
  **One database per runner when more than one person or agent is working in this tree.**
  `wsl_run_tests.sh` drops and recreates the database on every invocation, which is right for one
  runner and destructive for two: the second run pulls the database out from under the first, and
  the symptom is not a clear collision but a wall of `FATAL: the database system is shutting down`
  and `terminating connection due to administrator command` errors that look exactly like code
  failures. Set `VQ_TEST_DB` to something unique: `VQ_TEST_DB=vqtest_alice bash
  scripts/wsl_run_tests.sh`. The default is `vqtest`, so a single runner behaves as before.

- **A CHECK an early migration re-creates has exactly one definition, in that early migration.**
  `migrate.run()` executes every file in `app/sql/` in order on *every* startup. Some constraints
  are declared inline in `CREATE TABLE IF NOT EXISTS` and are therefore created once; others --
  `media_assets_provider_check` is the one that bites, because `media_assets` predates the file
  that constrains it -- are dropped and re-added explicitly on every boot.
  Widening the second kind in a later file does not work, and fails in the worst direction: the
  later file widens it, the next boot narrows it again, and then the earlier `ADD CONSTRAINT`
  *fails*, because it validates existing rows and a row written under the wider vocabulary
  violates the narrower one. Every migration after that point silently stops running, on a
  deployment that worked the day before.
  So a new provenance value goes in `019`, whichever later feature needs it, and the later file
  explains the value without redefining the constraint. Check per constraint rather than
  assuming: `obs_commands.operation` is inline, so `025` widens it safely.
  `test_migrations_replay_cleanly_with_data_present` is the guard. It inserts a row for every
  allowed value and then runs the migrations again, because a CHECK that re-adds cleanly against
  an empty table proves nothing -- which is why the first run of the suite passed and the second
  failed.
  Install deps first: `pip install -r growth_api/requirements.txt pytest httpx hypothesis`.
  Test-only deps (`pytest`, `httpx`, `hypothesis`) stay on this line and out of `growth_api/requirements.txt`,
  which the Dockerfile installs into the runtime image.
