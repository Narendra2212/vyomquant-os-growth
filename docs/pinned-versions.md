# Pinned product versions

> **ESCALATE: 9 of 19 products are `UNPINNED`.** Do not invent a version and do not start task 18 with one outstanding. The user supplies the version, or explicitly accepts dropping the product, before task 4.3 authors the registry entries.
>
> `chatwoot`, `glitchtip`, `listmonk`, `mautic`, `metabase`, `n8n`, `novu`, `posthog`, `temporal`

Captured 2026-10-30 (UTC) from the vendored trees **while every tree was still present on disk**, by
**direct file inspection rather than by executing `scripts/capture_pinned_versions.py`**. The shell in this
workspace is unusable: every command echoes back character by character and then times out, both in the
foreground and in the background, and one attempt produced a wrong value before hanging (see
`metabase` below). The four-step lookup the script performs is nothing but reading manifests, so each step
was applied by hand with the same inputs: one directory listing per tree root, one more after descending a
release-zip wrapper directory, and a read of only the allow-listed manifest filenames and the tree's
`CHANGELOG`. No tree was written to, moved, deleted or `git`-mutated, and no `.env` file was opened.
The capture date is carried over from the timestamp of the interrupted run, since the clock could not be
read without a shell.

**This file is the only record of these versions.** The vendored trees cannot be re-downloaded from here,
so once task 18 removes them a version that is not written down below is gone. Task 4.3 copies the
`Version` column into `growth_api/app/registry.py` verbatim. `validate_registry` rejects `UNPINNED` by
design, so an unresolved row cannot reach production (R10.6, R10.7).

Lookup steps, applied per tree in order, stopping at the first hit: **1 git** (a `.git` directory in the
resolved tree root, read through `.git/HEAD` and the ref it names), **2 manifest** (`package.json`,
`pyproject.toml`/`setup.py`, `composer.json`, `go.mod`, `VERSION`, `project.clj`/`deps.edn`), **3 changelog**
(the newest release heading in the tree's `CHANGELOG`), **4 unpinned** (the literal `UNPINNED`). Step
**0 supplied** means the version came from an upstream release rather than a tree. A manifest that exists
but declares no usable version is a miss, not a value, so the lookup continues; the placeholder versions
`${VERSION}`, `0.0.0`, `0.0.0-development` and `unversioned` are rejected. In `go.mod` only the module
path's major-version suffix (`/v3`) counts, never the `go` directive, which is the toolchain version.

No tree contains a `.git` directory, so **step 1 missed for all seventeen trees**. This was confirmed by
listing each resolved tree root, not assumed.

| Key | Product | Vendored dir | Version | Step | Source | Note |
| --- | --- | --- | --- | --- | --- | --- |
| `activepieces` | Activepieces | `activepieces-main` | `0.93.0` | 2 manifest | `activepieces-main/package.json` | flat tree, no wrapper hop; step 1: no .git in the tree |
| `analytics` | analytics-master | `analytics-master` | `v3.2.0` | 3 changelog | `analytics-master/CHANGELOG.md` | flat tree, no wrapper hop; step 1: no .git in the tree; step 2: no allow-listed manifest in the tree root (this is Plausible, an Elixir project, and `mix.exs` is not in the allow-list); heading used: `## v3.2.0 - 2026-01-16`, taken after skipping the `## Unreleased` section |
| `chatwoot` | Chatwoot | `external` | `UNPINNED` | 4 unpinned | `none: no vendored tree` | external product: no tree exists to read, so the version must be supplied from the upstream release (github.com/chatwoot/chatwoot); ESCALATE per task 2.2 |
| `glitchtip` | GlitchTip | `glitchtip-master` | `UNPINNED` | 4 unpinned | `glitchtip-master/glitchtip-master/ (no version found)` | tree root is one level down: glitchtip-master; step 1: no .git in the tree; step 2: no allow-listed manifest in the tree root (this snapshot holds only CI, deployment and documentation files; an `app.json` is present but is a Heroku descriptor and is not in the allow-list); step 3: no CHANGELOG in the tree root; ESCALATE |
| `listmonk` | listmonk | `listmonk-master` | `UNPINNED` | 4 unpinned | `listmonk-master/listmonk-master/ (no version found)` | tree root is one level down: listmonk-master; step 1: no .git in the tree; step 2: no version in go.mod, whose module path `github.com/knadh/listmonk` carries no major-version suffix (`go 1.27.3` is the toolchain directive and does not count); step 3: no CHANGELOG in the tree root; ESCALATE |
| `mautic` | Mautic | `mautic-7.x` | `UNPINNED` | 4 unpinned | `mautic-7.x/mautic-7.x/ (no version found)` | tree root is one level down: mautic-7.x; step 1: no .git in the tree; step 2: no version in package.json (declares the rejected placeholder `0.0.0`), composer.json (declares no version key at all); step 3: no CHANGELOG in the tree root; ESCALATE |
| `metabase` | Metabase | `metabase-master` | `UNPINNED` | 4 unpinned | `metabase-master/metabase-master/ (no version found)` | tree root is one level down: metabase-master; step 1: no .git in the tree; step 2: no version in package.json (declares the rejected placeholder `0.0.0`), deps.edn (declares no project-level `:version`; every `:mvn/version` in it belongs to a dependency inside the `:deps` map); step 3: no CHANGELOG in the tree root; ESCALATE. **Corrects the interrupted run, which reported `0.1.4` from deps.edn: that is the version of the dependency `amalloy/ring-gzip-middleware`, the first `:mvn/version` in the file, not Metabase's own version** |
| `n8n` | n8n | `external` | `UNPINNED` | 4 unpinned | `none: no vendored tree` | external product: no n8n source tree exists anywhere in this repository. The root `n8n/` directory holds only `workflows/`, the seventeen Growth OS workflow JSON files generated by `scripts/build_workflows.py`, so there is no manifest to read. The version must be supplied from the upstream release (github.com/n8n-io/n8n); ESCALATE per task 2.2. Recorded as `external`, exactly as Chatwoot is |
| `novu` | Novu | `novu-next` | `UNPINNED` | 4 unpinned | `novu-next/novu-next/ (no version found)` | tree root is one level down: novu-next; step 1: no .git in the tree; step 2: no version in package.json (the pnpm workspace root, named `root`, declares no version key); step 3: no CHANGELOG in the tree root; ESCALATE |
| `openenrich` | OpenEnrich | `openenrich-main` | `0.1.0` | 2 manifest | `openenrich-main/openenrich-main/package.json` | tree root is one level down: openenrich-main; step 1: no .git in the tree |
| `otel_collector` | OpenTelemetry Collector | `opentelemetry-collector-main` | `v1.70.0` | 3 changelog | `opentelemetry-collector-main/opentelemetry-collector-main/CHANGELOG.md` | tree root is one level down: opentelemetry-collector-main; step 1: no .git in the tree; step 2: no version in go.mod, whose module path `go.opentelemetry.io/collector` carries no major-version suffix; `CHANGELOG.md` preferred over the archived `CHANGELOG-API.md`; heading used: `## v1.70.0/v0.164.0`. That heading carries the project's dual numbering, stable `v1.70.0` alongside beta `v0.164.0`, and only the first token is recorded here: confirm which track the deployment needs |
| `posthog` | PostHog | `posthog-master` | `UNPINNED` | 4 unpinned | `posthog-master/posthog-master/ (no version found)` | tree root is one level down: posthog-master; step 1: no .git in the tree; step 2: no version in package.json, pyproject.toml (both declare the rejected placeholder `0.0.0`); step 3: no release heading in CHANGELOG.md, which is a four-line pointer to posthog.com/changelog and contains no version at all; ESCALATE |
| `postiz` | Postiz | `postiz-app-main` | `1.0.0` | 2 manifest | `postiz-app-main/postiz-app-main/package.json` | tree root is one level down: postiz-app-main; step 1: no .git in the tree; the manifest names the package `gitroom`, Postiz's former name, and `1.0.0` reads like a monorepo-root constant rather than a release number, so confirm it against the upstream release before relying on it. A `version.txt` sits in the same directory but is not in the allow-list, which names `VERSION` exactly |
| `postmill` | Postmill | `postmill-app-main` | `1.3.0` | 2 manifest | `postmill-app-main/postmill-app-main/package.json` | tree root is one level down: postmill-app-main; step 1: no .git in the tree; a `version.txt` sits in the same directory but is not in the allow-list. The manifest describes this tree as a social-media scheduling platform and its root layout matches `postiz-app-main` closely, which does not match the upstream Postmill (a PHP/Symfony link-aggregator forum); confirm the tree is the intended product before pinning |
| `sentry` | Sentry | `sentry-master` | `26.10.0` | 3 changelog | `sentry-master/sentry-master/CHANGES` | tree root is one level down: sentry-master; step 1: no .git in the tree; step 2: no version in package.json, pyproject.toml (both declare the rejected placeholder `0.0.0`, and the pyproject comment points at `setup.cfg`, which is not in the allow-list); heading used: `26.10.0`, the first line of the file, underlined setext-style |
| `temporal` | Temporal | `temporal-main` | `UNPINNED` | 4 unpinned | `temporal-main/temporal-main/ (no version found)` | tree root is one level down: temporal-main; step 1: no .git in the tree; step 2: no version in go.mod, whose module path `go.temporal.io/server` carries no major-version suffix (`go 1.27.0` is the toolchain directive and does not count); step 3: no CHANGELOG in the tree root; ESCALATE |
| `twenty` | Twenty CRM | `twenty-main` | `0.2.1` | 2 manifest | `twenty-main/twenty-main/package.json` | tree root is one level down: twenty-main; step 1: no .git in the tree; the version key sits late in the manifest, after a long `//resolutions` note, and is a top-level key |
| `uptime_kuma` | Uptime Kuma | `uptime-kuma-master` | `3.0.0-beta.0` | 2 manifest | `uptime-kuma-master/uptime-kuma-master/package.json` | tree root is one level down: uptime-kuma-master; step 1: no .git in the tree; this is a pre-release version |
| `windmill` | Windmill | `windmill-main` | `1.850.0` | 3 changelog | `windmill-main/windmill-main/CHANGELOG.md` | tree root is one level down: windmill-main; step 1: no .git in the tree; step 2: no allow-listed manifest in the tree root (the Rust and Svelte manifests sit under `backend/` and `frontend/`, and subdirectories are not inspected); heading used: `## [1.850.0](...) (2026-10-27)`. A `version.txt` sits in the tree root but is not in the allow-list |

## key -> version

```text
activepieces   -> 0.93.0   (step 2 manifest; activepieces-main/package.json)
analytics      -> v3.2.0   (step 3 changelog; analytics-master/CHANGELOG.md)
chatwoot       -> UNPINNED   (step 4 unpinned; none: no vendored tree)
glitchtip      -> UNPINNED   (step 4 unpinned; glitchtip-master/glitchtip-master/ (no version found))
listmonk       -> UNPINNED   (step 4 unpinned; listmonk-master/listmonk-master/ (no version found))
mautic         -> UNPINNED   (step 4 unpinned; mautic-7.x/mautic-7.x/ (no version found))
metabase       -> UNPINNED   (step 4 unpinned; metabase-master/metabase-master/ (no version found))
n8n            -> UNPINNED   (step 4 unpinned; none: no vendored tree)
novu           -> UNPINNED   (step 4 unpinned; novu-next/novu-next/ (no version found))
openenrich     -> 0.1.0   (step 2 manifest; openenrich-main/openenrich-main/package.json)
otel_collector -> v1.70.0   (step 3 changelog; opentelemetry-collector-main/opentelemetry-collector-main/CHANGELOG.md)
posthog        -> UNPINNED   (step 4 unpinned; posthog-master/posthog-master/ (no version found))
postiz         -> 1.0.0   (step 2 manifest; postiz-app-main/postiz-app-main/package.json)
postmill       -> 1.3.0   (step 2 manifest; postmill-app-main/postmill-app-main/package.json)
sentry         -> 26.10.0   (step 3 changelog; sentry-master/sentry-master/CHANGES)
temporal       -> UNPINNED   (step 4 unpinned; temporal-main/temporal-main/ (no version found))
twenty         -> 0.2.1   (step 2 manifest; twenty-main/twenty-main/package.json)
uptime_kuma    -> 3.0.0-beta.0   (step 2 manifest; uptime-kuma-master/uptime-kuma-master/package.json)
windmill       -> 1.850.0   (step 3 changelog; windmill-main/windmill-main/CHANGELOG.md)
```

## Summary

19 products: 10 resolved, 9 `UNPINNED`.

Unresolved, each escalated to the user by task 2.2:

- `chatwoot` (`external`) - external product: no tree exists to read, so the version must be supplied from the upstream release (github.com/chatwoot/chatwoot); ESCALATE per task 2.2
- `glitchtip` (`glitchtip-master`) - no .git; no allow-listed manifest in the tree root; no CHANGELOG in the tree root; ESCALATE
- `listmonk` (`listmonk-master`) - no .git; no version in go.mod; no CHANGELOG in the tree root; ESCALATE
- `mautic` (`mautic-7.x`) - no .git; no version in package.json, composer.json; no CHANGELOG in the tree root; ESCALATE
- `metabase` (`metabase-master`) - no .git; no version in package.json, deps.edn; no CHANGELOG in the tree root; ESCALATE
- `n8n` (`external`) - external product: no n8n source tree exists in this repository, so the version must be supplied from the upstream release (github.com/n8n-io/n8n); ESCALATE per task 2.2
- `novu` (`novu-next`) - no .git; no version in package.json; no CHANGELOG in the tree root; ESCALATE
- `posthog` (`posthog-master`) - no .git; no version in package.json, pyproject.toml; no release heading in CHANGELOG.md; ESCALATE
- `temporal` (`temporal-main`) - no .git; no version in go.mod; no CHANGELOG in the tree root; ESCALATE

## Tree census: seventeen, not eighteen

This capture read **seventeen** vendored trees, not the eighteen that requirements.md R10.1 and R10.4, the
`Vendored_Tree` glossary entry and the design's `.gitignore` list all name. The glossary counts `n8n` as a
vendored tree; on disk, `n8n/` holds only `workflows/` and the seventeen generated Growth OS workflow JSON
files, with no n8n source anywhere in the repository. So two of the nineteen products are external-only,
Chatwoot and n8n, and 17 + 2 = 19 still holds. The product count this capture reports is unchanged;
the tree count is not. The user needs to decide whether to correct R10.1, R10.4, the glossary and the
`.gitignore` list to seventeen trees plus two external products.

## Near-misses deliberately not used

Each of these would have yielded a version, and none was used, because the four-step lookup is fixed by
the spec and widening it here would change the result without the user's agreement. Recorded so the user
can decide whether to amend the spec and re-capture **before task 18 removes the trees**:

- `mautic` - `app/release_metadata.json`, below the tree root and not an allow-listed manifest name.
- `listmonk` - the `Makefile`'s `ldflags`, which inject a version at build time.
- `postiz`, `postmill`, `windmill` - a `version.txt` in the tree root. The allow-list names `VERSION`
  exactly, so `version.txt` does not match.
- `sentry` - `setup.cfg`, which its own `pyproject.toml` comment names as the versioning source.
- `otel_collector` - `versions.yaml` in the tree root.
- `glitchtip` - nothing: this snapshot carries no version in any form, so only the upstream release can
  supply it.

Repository root read: `vq-growth`. No vendored tree was modified.
