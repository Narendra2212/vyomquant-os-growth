#!/usr/bin/env bash
# Deploy the current main onto the Lightsail instance, from /srv/vq/app on that instance.
#
# This is the lean-stack counterpart to aws_deploy.sh. That script builds a release, uploads it
# and drives the instance through SSM Run Command; this one is the three commands the README's
# "Operating it" section documents, with the checks that make them safe to run unattended.
# Neither replaces the other: use this one on the host that actually serves growth.vyomquant.in.
#
# WHY A DUMP IS TAKEN FIRST AND IS NOT OPTIONAL. main.py's lifespan calls migrate.run(), which
# globs every file in growth_api/app/sql/ and executes all of them on every container start.
# So starting a container *is* applying migrations, and a deploy that brings in a new SQL file
# changes the schema of the money tables before anything has asked. A local dump is the thing
# that makes that reversible.
#
# The S3 upload is best-effort by contrast, and deliberately so. The local dump protects against
# a bad migration, which is the risk this script introduces, and the host is fine in that
# scenario. The off-host copy protects against losing the host, which a deploy does not threaten,
# so a transient S3 failure should not block a deploy that is otherwise safe to make.
#
# WHY IT DOES NOT ROLL BACK BY ITSELF. By the time a health check fails the new container has
# already run migrate.run(). Putting the old code back under a schema the new code migrated is a
# worse state than being down with a known cause, because the old code has never seen that
# schema. On failure this prints the rollback target and the commands, and stops.
#
# Usage, on the instance:
#   /srv/vq/app/scripts/deploy.sh [--dry-run] [--skip-backup] [--no-upload]
#
# --dry-run      report what would happen, change nothing
# --skip-backup  do not dump first. For a code-only deploy you have already inspected
# --no-upload    dump locally, do not copy to S3
set -euo pipefail

APP_DIR=${APP_DIR:-/srv/vq/app}
COMPOSE_FILE=${COMPOSE_FILE:-docker-compose.lean.yml}
PUBLIC_URL=${PUBLIC_URL:-https://growth.vyomquant.in}
DEPLOY_KEY=${DEPLOY_KEY:-$HOME/.ssh/gh_deploy}
HEALTH_TIMEOUT=${HEALTH_TIMEOUT:-120}

DRY_RUN=0
SKIP_BACKUP=0
NO_UPLOAD=0
for arg in "$@"; do
  case "$arg" in
    --dry-run)     DRY_RUN=1 ;;
    --skip-backup) SKIP_BACKUP=1 ;;
    --no-upload)   NO_UPLOAD=1 ;;
    -h|--help)     tail -n +2 "$0" | grep '^#' | sed 's/^#\( \)\?//'; exit 0 ;;
    *) echo "unknown argument: $arg (try --help)" >&2; exit 2 ;;
  esac
done

TS() { date -u +%FT%TZ; }
say() { echo "$(TS) $*"; }
die() { echo "$(TS) FAILED: $*" >&2; exit 1; }
run() { if [ "$DRY_RUN" = 1 ]; then echo "$(TS) would run: $*"; else "$@"; fi; }

# ---------------------------------------------------------------------------------------------
# Preconditions. Each one is a failure that is cheaper to find now than halfway through.
# ---------------------------------------------------------------------------------------------
cd "$APP_DIR" || die "no $APP_DIR on this host. Is this the Lightsail instance?"
[ -f "$COMPOSE_FILE" ] || die "no $COMPOSE_FILE in $APP_DIR"
# Containers read .env at start, so deploying without it brings the stack up unconfigured.
[ -f .env ] || die "no .env in $APP_DIR"
command -v docker >/dev/null || die "docker is not on PATH"
docker compose version >/dev/null 2>&1 || die "docker compose v2 is not available"
git rev-parse --git-dir >/dev/null 2>&1 || die "$APP_DIR is not a git checkout"
[ -r "$DEPLOY_KEY" ] || die "deploy key $DEPLOY_KEY is not readable, so the pull cannot authenticate"

COMPOSE="docker compose -f $COMPOSE_FILE"
BEFORE=$(git rev-parse HEAD)
BRANCH=$(git rev-parse --abbrev-ref HEAD)

# A detached checkout would make $BRANCH the literal string "HEAD", and `git fetch origin HEAD`
# plus `git rev-parse origin/HEAD` both resolve, so the deploy would appear to work while
# tracking whatever origin/HEAD happens to point at. Found by running --dry-run in a detached
# worktree, which printed "branch HEAD" and carried on.
[ "$BRANCH" = HEAD ] && die "the checkout is on a detached HEAD, so there is no branch to track.
Put it back on a branch first: git checkout main"

say "app dir        $APP_DIR"
say "branch         $BRANCH"
say "at commit      $BEFORE"
[ "$DRY_RUN" = 1 ] && say "DRY RUN, nothing will change"

# A dirty checkout is refused rather than merged over. Someone edited a file on the server, and
# either that edit matters or it does not -- but a deploy is not where that gets decided, and
# --ff-only would fail on it anyway after the backup had already run.
if ! git diff --quiet || ! git diff --cached --quiet; then
  git status --short
  die "the checkout has local modifications. Commit, stash or discard them, then deploy."
fi

# ---------------------------------------------------------------------------------------------
# Backup, before anything can apply a migration
# ---------------------------------------------------------------------------------------------
if [ "$SKIP_BACKUP" = 1 ]; then
  say "WARNING: --skip-backup. Nothing will be reversible if a new migration misbehaves."
else
  say "dumping every database in the cluster"
  # pg-backup.sh runs inside the backup container: that is where PGPASSWORD is set and where
  # the host is reachable as `postgres`. ./scripts is mounted there read-only.
  run $COMPOSE exec -T backup /scripts/pg-backup.sh /backups \
    || die "the dump failed. Not deploying, because a new migration would be irreversible."
  if [ "$NO_UPLOAD" = 1 ]; then
    say "--no-upload, keeping the dump on this host only"
  elif [ -x ./scripts/upload-backup.sh ]; then
    say "copying the dump and an encrypted .env to S3 (best effort)"
    # Not fatal: the local dump is what protects this deploy, and it has already been taken.
    run ./scripts/upload-backup.sh || say "WARNING: S3 upload failed; the local dump stands"
  else
    say "WARNING: scripts/upload-backup.sh is not executable, keeping the dump on this host only"
  fi
fi

# ---------------------------------------------------------------------------------------------
# Pull. Fast-forward only: an unattended merge or rebase on a production checkout is how a
# server ends up running a commit that exists nowhere else.
# ---------------------------------------------------------------------------------------------
say "fetching"
run env GIT_SSH_COMMAND="ssh -i $DEPLOY_KEY -o IdentitiesOnly=yes" git fetch --quiet origin "$BRANCH"
TARGET=$(git rev-parse "origin/$BRANCH")

if [ "$TARGET" = "$BEFORE" ]; then
  say "already at origin/$BRANCH ($TARGET). Rebuilding anyway, so an image change still lands."
else
  say "pulling $BEFORE -> $TARGET"
  git --no-pager log --oneline "$BEFORE..$TARGET" | sed "s/^/$(TS)   /"
  # Any new file here is a schema change that applies itself on the next container start, so it
  # is called out separately rather than left inside the commit list.
  NEW_SQL=$(git diff --name-only --diff-filter=A "$BEFORE..$TARGET" -- growth_api/app/sql/ || true)
  if [ -n "$NEW_SQL" ]; then
    say "new migrations, which migrate.run() will apply when growth-api starts:"
    echo "$NEW_SQL" | sed "s/^/$(TS)   /"
  fi
  run env GIT_SSH_COMMAND="ssh -i $DEPLOY_KEY -o IdentitiesOnly=yes" git merge --ff-only "origin/$BRANCH" \
    || die "not a fast-forward. The server has diverged from origin/$BRANCH; resolve it by hand."
fi

if [ "$DRY_RUN" = 1 ]; then
  say "DRY RUN complete. Nothing was dumped, pulled, built or restarted."
  exit 0
fi

# ---------------------------------------------------------------------------------------------
# Build and start
# ---------------------------------------------------------------------------------------------
say "building and starting"
if ! $COMPOSE up -d --build; then
  $COMPOSE ps >&2 || true
  die "compose up failed. The stack may be partly started; see '$COMPOSE logs --tail 80 growth-api'"
fi

# ---------------------------------------------------------------------------------------------
# Health. Checked on the compose network first, because growth-api is `expose`d and not
# published: reaching it directly separates "the app is broken" from "Caddy or TLS is broken".
# ---------------------------------------------------------------------------------------------
say "waiting up to ${HEALTH_TIMEOUT}s for growth-api to report healthy"
HEALTHY=0
DEADLINE=$(( $(date +%s) + HEALTH_TIMEOUT ))
while [ "$(date +%s)" -lt "$DEADLINE" ]; do
  if $COMPOSE exec -T caddy wget -q -O - http://growth-api:8080/health 2>/dev/null | grep -q '"ok":true'; then
    HEALTHY=1
    break
  fi
  sleep 3
done

if [ "$HEALTHY" != 1 ]; then
  echo "$(TS) ---- growth-api logs ----" >&2
  $COMPOSE logs --tail 80 growth-api >&2 || true
  cat >&2 <<EOF
$(TS) FAILED: growth-api did not become healthy within ${HEALTH_TIMEOUT}s.

Not rolling back automatically. The container has already run migrate.run(), so the schema may
be ahead of the previous commit, and the old code has never run against it.

If the logs show a migration error, fix it forward: the schema is where the problem is.
If the logs show application code, roll the code back and restart:

    cd $APP_DIR
    git -c advice.detachedHead=false checkout $BEFORE
    $COMPOSE up -d --build

The pre-deploy dumps are in $APP_DIR/backups.
EOF
  exit 1
fi
say "growth-api is healthy on the compose network"

# The public path as well: DNS, Caddy and the Let's Encrypt certificate are all outside the
# compose network and all able to fail on their own.
if command -v curl >/dev/null; then
  if curl -fsS --max-time 15 "$PUBLIC_URL/health" | grep -q '"ok":true'; then
    say "healthy at $PUBLIC_URL"
  else
    # The app answered on the compose network a moment ago, so this is Caddy, DNS or the
    # certificate rather than growth-api. Named here so nobody reads logs in the wrong container.
    say "WARNING: $PUBLIC_URL/health did not answer; check caddy, DNS or the certificate"
  fi
fi

say "deployed $BEFORE -> $(git rev-parse HEAD)"
$COMPOSE ps
