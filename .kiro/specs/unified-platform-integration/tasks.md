# Implementation Plan: Unified Platform Integration

## Overview

Implementation language is **Python**, as used throughout `design.md` and the existing `growth_api/app/`
modules. The feature adds five modules (`actions.py`, `registry.py`, `safe.py`, `readiness.py`, `nav.py`,
`products.py`), changes four (`ui.py`, `integrations.py`, `auth.py`, `main.py`), leaves `common.py` and the
`sql/001`–`004` migration files byte-identical, and adds **no database migration**.

Task order follows the acyclic import graph — `actions` → `registry` → `safe` / `readiness` → `nav` → `ui`
→ `products` → `main` — with two overriding constraints:

1. **Pinned-version capture (task 2) precedes every hygiene task (task 18).** Reading a version out of a
   removed tree is impossible and the trees cannot be re-downloaded from here.
2. **Nothing is deleted from disk without explicit user confirmation.** Tasks 18.2 and 18.3 present
   commands and stop; they do not delete.

Three open questions gate implementation and appear as decision tasks in task 1. An executor that reaches
a task marked **[DECISION REQUIRED — STOP]** or **[CONFIRMATION GATE — DO NOT DELETE]** stops and asks
rather than guessing.

## Tasks

- [x] 1. Resolve blocking decisions and add the test dependency

  - [x] 1.1 **[DECISION REQUIRED — STOP]** Resolve Open Question 7: `posthog/capture_event` and catalog rule 1
    - `catalog_violations()` rule 1 requires every write action key to match `^create_[a-z0-9_]+$` or
      `^[a-z0-9_]+_draft$`; `capture_event` matches neither
    - Present the three recorded options to the user and record the chosen one in this spec: (a) rename the
      action, (b) add an exemption list carrying the action key and a written reason, (c) widen rule 1
    - Blocks task 3.3; the catalog guard test cannot pass until one option is chosen
    - _Requirements: 6.7, 7.7_

  - [x] 1.2 **[DECISION REQUIRED — STOP]** Confirm the `Tier_Linked` credential split and the version-capture ordering
    - Open Question 2: confirm that PostHog recording `probe_secret_envs=()` with `probe_auth="none"` and
      `action_secret_envs=("POSTHOG_PROJECT_KEY",)` satisfies R1.4's intent rather than only its letter
    - Open Question 5: confirm that version capture blocks the whole hygiene section, and record what
      happens when a tree yields no version at any of the four lookup steps, since `UNPINNED` fails
      `validate_registry` by design
    - _Requirements: 1.4, 4.4, 10.6, 10.7, 10.8_

  - [x] 1.3 **[DECISION REQUIRED — STOP]** Confirm the five remaining open questions
    - Open Question 1: empty sidebar groups are omitted rather than rendered disabled
    - Open Question 3: group-collapse persistence via the `vq_nav` session cookie ships, or is dropped and
      collapse stays purely client-side for this release
    - Open Question 4: the four `Overlap_Group` winners stay unresolved in this feature
    - Open Question 6: Chatwoot is `vendored_dir="external"` and its README row states that no local copy
      exists
    - Open Question 8: the deployment runs 1 Uvicorn worker, which is what makes the per-worker readiness
      cache divergence unreachable
    - _Requirements: 2.1, 2.2, 10.1, 10.7, 11.5, 11.6, 13.6_

  - [x] 1.4 Add `hypothesis` to the test dependency list
    - Record the dependency alongside `pytest` and `httpx` so the property tests can be installed with one
      command
    - _Requirements: 10.11_

- [x] 2. Capture every pinned version before any tree is touched

  - [x] 2.1 Write the version-capture helper
    - `scripts/capture_pinned_versions.py`, applying the four-step lookup per tree in order: `git -C <tree>
      rev-parse HEAD`; else the ecosystem manifest (`package.json`, `pyproject.toml`/`setup.py`,
      `composer.json`, `go.mod`, `VERSION`, `project.clj`/`deps.edn`); else the newest version in the tree's
      `CHANGELOG`; else the literal `UNPINNED`
    - Emit one `key → version` line per product plus the lookup step that produced it, so a reviewer can
      check each value against its source
    - Treat Chatwoot as `external`: no tree to read, version supplied from its upstream release
    - _Requirements: 10.6, 10.7_

  - [x] 2.2 Run the capture against all nineteen products and commit the result
    - Run while every vendored tree is still present on disk; commit the output verbatim to
      `docs/pinned-versions.md` as the source for task 4.3
    - Acceptance: nineteen rows, each carrying a non-empty version and the step that produced it; any row
      reading `UNPINNED` is escalated per the decision recorded in task 1.2 rather than left in place
    - This task is the blocking predecessor of every subtask of task 18
    - _Requirements: 10.6, 10.7, 10.8_

- [x] 3. Relocate the product action catalog into `actions.py`

  - [x] 3.1 Create `growth_api/app/actions.py`
    - Move the `_ACTIONS` dict out of `integrations.py` verbatim as `ACTIONS: dict[tuple[str, str],
      tuple[str, str, str]]`, importing nothing from the app so `registry.py` can validate against it
      without a cycle
    - Derive `ACTION_KEYS`, `READ_KEYS` (method `GET`) and `WRITE_KEYS` (every other method)
    - Add `TRANSMIT_VOCABULARY` and `catalog_violations()`, which returns one reason string per write entry
      whose action name fails the naming rule or whose path template contains a transmit segment, and an
      empty list when the catalog is compliant
    - _Requirements: 6.2, 6.7, 7.7_

  - [x] 3.2 Rewire `integrations.py` onto the relocated catalog
    - Import from `actions.py` and keep `_ACTIONS = ACTIONS` as a module-level alias so
      `tests/test_integration_actions.py` and every existing import keep working unchanged
    - _Requirements: 6.2_

  - [~]* 3.3 Write the catalog compliance guard test
    - Assert `catalog_violations() == []`, and assert every member of `WRITE_KEYS` is a record-creation or
      draft-creation action
    - Encode the task 1.1 decision: either the renamed key, the recorded exemption list, or the widened rule
    - _Requirements: 6.7, 7.7_

- [ ] 4. Build the product registry, test first

  - [~]* 4.1 Write `tests/test_prop_registry_validation.py`
    - **Property 4: Registry keys unique and every entry satisfies its tier's field set**
    - Generate lists of entries with `st.lists(st.builds(...))`, `st.text` for keys so duplicates are
      reachable, `st.sampled_from` for the tier, and dictionaries with required keys deliberately dropped
    - Assert validation succeeds iff all keys are distinct and every entry holds exactly its tier's required
      field set, and that each failure message names the offending `Registry_Key` and the field
    - Call `validate_registry(..., strict_census=False)` so generated lists are not held to the
      nineteen-entry census
    - **Validates: Requirements 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8, 1.9, 13.2, 13.3, 13.7, 13.8**
    - _Requirements: 1.2, 1.3, 1.4, 1.5, 1.8, 1.9, 13.2, 13.3, 13.7, 13.8_

  - [x] 4.2 Implement the registry types and `validate_registry`
    - `growth_api/app/registry.py`: the `RegistryEntry` frozen dataclass with the field set from the design,
      `RegistryError` carrying `key` and `field`, `GROUP_ORDER`, `TIERS`, `TIER_TEXT`, `UNPINNED`, and the
      `tier_text`, `sidebar_min_role` and `sort_key` properties
    - Implement the ten validation rules in the design's order, raising on the first violation: key pattern;
      duplicate key; non-empty common fields with `purpose` at most 120 characters and `version != UNPINNED`;
      group/tier/overlap membership; the `Tier_Native` field set including `route == f"/admin/products/{key}"`,
      `ROLE_RANK[route_min_role] >= ROLE_RANK["admin"]` and read actions present in `READ_KEYS`; the
      `Tier_Linked` field set; the probe-credential rule (`probe_secret_envs` non-empty unless
      `probe_auth == "none"`, env names matching `^[A-Z][A-Z0-9_]*$`); the `Tier_Declared` field set; and the
      two `strict_census` rules for the nineteen-entry census and the four overlap memberships
    - Return entries in canonical sort order
    - _Requirements: 1.2, 1.3, 1.4, 1.5, 1.8, 1.9, 13.2, 13.3, 13.7_

  - [~] 4.3 Author the nineteen registry entries and the lookup helpers
    - Six `Tier_Native` (Postmill, Twenty, Chatwoot, listmonk, Mautic, n8n), one `Tier_Linked` (PostHog),
      twelve `Tier_Declared`; versions copied verbatim from `docs/pinned-versions.md` produced by task 2.2
    - Record the `Overlap_Group` memberships exactly: `error_tracking` for Sentry and GlitchTip,
      `orchestration` for n8n, Windmill, Activepieces and Temporal, `analytics_bi` for PostHog, Metabase and
      analytics-master, `messaging` for listmonk, Mautic, Novu and Postiz, `none` elsewhere, and no winner
      for any of the four
    - Add `REGISTRY = validate_registry(_ENTRIES)`, `BY_KEY`, `PROBEABLE`, `get()`, `declared_env_names()`,
      `secret_env_names()`
    - _Requirements: 1.1, 1.2, 1.6, 1.7, 10.6, 13.5, 13.6_

  - [ ]* 4.4 Write the registry import-purity and startup-failure tests
    - Importing `registry.py` opens no database connection and performs no socket operation
    - A duplicate key and a tier-required field omission each raise `RegistryError` at import, so the app
      fails startup instead of serving a partially rendered sidebar
    - _Requirements: 1.10, 9.8, 13.8_

- [~] 5. Checkpoint — catalog and registry
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 6. Add the non-disclosure layer

  - [x] 6.1 Implement `growth_api/app/safe.py`
    - `safe_detail` accepting exactly three input kinds — an exception type name, a product HTTP status code,
      and configuration variable names drawn from the registry — and accepting no URL, response body,
      response header or environment value
    - `safe_http_exception` wrapping `safe_detail` for `HTTPException` details so the HTTP path cannot format
      its own string
    - `RedactingFilter`, a `logging.Filter` that scrubs the values of `Authorization`, `api_access_token` and
      `X-N8N-API-KEY` from log records
    - _Requirements: 8.2, 8.3, 8.4_

  - [ ]* 6.2 Write unit tests for `safe.py`
    - `safe_detail` rejects a URL, a response body and an environment value; accepts a variable name from
      `registry.declared_env_names()`
    - `RedactingFilter` removes each of the three header values from a record while leaving the rest of the
      message intact
    - _Requirements: 8.2, 8.3, 8.4_

- [ ] 7. Change the integration layer

  - [~] 7.1 Derive `CONNECTORS` from the registry and add the transport seam
    - Build `CONNECTORS` from `REGISTRY` so a product is addressed through the registry's `base_env` origin
      rather than a hand-maintained table
    - Add the injectable `_build_opener` seam as the single way the probe and action paths reach the network,
      so tests can bind a stub transport
    - Keep `Redirect_Policy` (`_NoCrossHostRedirect`) applied to every probe and every action request, and
      keep `Action_Timeout` and `Response_Read_Cap` enforced
    - _Requirements: 4.11, 6.8, 11.2_

  - [~] 7.2 Rename `status="error"` to `status="probe_error"` at all four sites
    - The `_probe` catch-all branch, `integration_status()`, the status-pill rendering on the integrations
      page, and any test asserting on `"error"`
    - Check the pill mapping last: a missing mapping renders an unstyled pill rather than failing a test
    - _Requirements: 4.10_

  - [~] 7.3 Implement the action failure-to-status mapping
    - 404 for a provider/action pair absent from the catalog; 422 naming the accepted fields for a field
      outside the allow-list, for a missing or empty required field, and for a payload submitted to a
      read-only action (today's 405 becomes 422); 424 naming the missing variable for a missing service
      account variable or account identifier; 502 for a product 401/403 and for an unreachable product; 503
      for a product 429
    - Force `status="draft"` in the Postmill post serialiser regardless of the submitted status value
    - Route every detail string through `safe_detail` / `safe_http_exception`
    - _Requirements: 6.3, 6.4, 6.5, 6.6, 6.9, 6.10, 6.11, 6.12_

  - [~] 7.4 Write audit rows for product write actions
    - On completion, record the acting user identifier, the provider, the action name and the resulting HTTP
      status; on failure, record the provider, the action name and the failure status code
    - Use the existing `(actor, action, target, detail, created_at)` row shape with the product key in
      `target` and a `safe_detail` string in `detail`; add no column and no migration
    - Keep `require_role` at minimum role `admin` on every product action endpoint
    - _Requirements: 6.13, 6.14, 12.1, 12.2, 12.6_

  - [ ]* 7.5 Write `tests/test_prop_action_payloads.py`
    - **Property 11: Action payload validation rejects everything outside the allow-list**
    - Generate a catalog `(provider, action)` pair plus a payload built from the action's allowed fields with
      extra keys, wrong types and empty required values; bind a stub opener through `_build_opener`
    - Assert 422 for an extra key, a missing or empty required field and a payload to a read-only action; 404
      for a pair absent from the catalog; 424 when a required service-account variable is empty
    - **Validates: Requirements 6.2, 6.3, 6.4, 6.5, 6.12**
    - _Requirements: 6.2, 6.3, 6.4, 6.5, 6.12_

  - [ ]* 7.6 Write `tests/test_prop_postmill_draft.py`
    - **Property 12: Postmill creation always produces a draft**
    - Generate Postmill payloads with status drawn from `["draft", "published", "live", None]` plus free text
      for the other fields; assert the serialised payload always carries `status == "draft"`
    - **Validates: Requirements 6.6**
    - _Requirements: 6.6_

- [ ] 8. Build the readiness layer, test first

  - [ ]* 8.1 Write `tests/test_prop_readiness_states.py`
    - **Property 6: Readiness never reports connected without a successful authenticated probe**
    - Generate a connector configuration (base URL string, probe path string, credential presence flag) and a
      transport outcome from `{2xx, 401, 403, 404, other 4xx, 5xx, timeout, transport error, unexpected
      exception}` bound through a stub `_build_opener`; no real network call
    - Assert the state is `connected` iff the configuration is valid, the credential is present and the
      status falls in 200–299, and that the reported state is always one of the eight defined values
    - **Validates: Requirements 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 4.8, 4.9, 4.10**
    - _Requirements: 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 4.8, 4.9, 4.10_

  - [~] 8.2 Implement the `Readiness` record and the state derivation
    - `growth_api/app/readiness.py`: the frozen `Readiness` dataclass with `key`, `state`, `http_status`,
      `detail`, `checked_at` on the monotonic clock, and `age_seconds` computed on read
    - Derive the eight states in the design's evaluation order so a misconfigured product generates no
      outbound traffic: `not_configured` for an empty or non-origin base URL and for a missing credential,
      `configuration_error` for a probe path not beginning with exactly one `/`, then `connected`,
      `auth_error`, `endpoint_mismatch`, `http_error`, `unreachable` and `probe_error`
    - Keep the detail text to a variable name, a numeric status or an exception type name, all through
      `safe_detail`; apply `Probe_Timeout` of 4 s
    - _Requirements: 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 4.8, 4.9, 4.10, 4.11, 11.5_

  - [ ]* 8.3 Write `tests/test_prop_readiness_cache.py`
    - **Property 8: Readiness staleness bounded and the sidebar makes no network call**
    - Generate inter-arrival gaps with `st.lists(st.integers(min_value=0, max_value=300))`, a connector key
      and an explicit-refresh flag; inject a controllable monotonic clock and a call-counting stub opener
    - Assert at most one probe per key per 60-second window except on an explicit refresh, that every served
      state reports an age below 60 s or triggers exactly one refresh, and that the sidebar render path
      records zero transport calls
    - **Validates: Requirements 4.12, 4.13, 4.14, 2.9**
    - _Requirements: 2.9, 4.12, 4.13, 4.14_

  - [~] 8.4 Implement the cache and the refresh orchestration
    - A module-level `dict[str, Readiness]` guarded by a lock, with `Staleness_Bound = 60`
    - `get_cached` serving the stored record and never probing; `get_or_refresh` probing only past the bound;
      `refresh_one` replacing one key's record; `refresh_all` probing the `PROBEABLE` entries concurrently
      and returning a result set within 6 seconds
    - Serve every state with its age in whole seconds
    - _Requirements: 4.12, 4.13, 4.14, 4.15, 12.7_

  - [~] 8.5 Add probe logging and the readiness-transition audit row
    - One log record per probe carrying the `Registry_Key`, the resulting state, the product HTTP status and
      the probe duration in milliseconds, with no credential or origin value in the record
    - An `audit_log` row when a key's state changes from `connected` to any other value, recording the key,
      the previous state and the new state in the existing row shape
    - _Requirements: 9.7, 12.1, 12.2, 12.5_

- [~] 9. Checkpoint — readiness and action layer
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 10. Build the sidebar derivation in `nav.py`

  - [~] 10.1 Implement the navigation records
    - `growth_api/app/nav.py`: the frozen `PageEntry`, `NavItem` and `NavGroup` dataclasses, with
      `href = None` on a `Tier_Declared` item so it can never render as a link
    - `FIRST_PARTY` with the eleven records — the eight `Legacy_Nav` pages and the three
      `Legacy_Unlisted_Route` pages — each carrying its minimum role, group and `order_hint`
    - `COLLAPSE_COOKIE = "vq_nav"`; the `PageEntry` sort key `(0, order_hint, 0, label.casefold(), key)`
      against the registry's `(1, 0, tier_rank, label.casefold(), key)`
    - _Requirements: 2.1, 2.10, 3.1_

  - [~] 10.2 Implement `build_nav`, `pending_drafts` and `sidebar_marker`
    - The seven-step pipeline: candidates from `FIRST_PARTY` plus the registry; role filter on
      `ROLE_RANK[role] >= ROLE_RANK[min_role]` using `entry.sidebar_min_role` for products; bucket by group
      and emit in `GROUP_ORDER`, omitting an empty bucket; sort within a bucket by the total sort key; mark
      the active entry by path equality with the `active` argument as the sub-path fallback; attach the
      pending count to the `approvals` item only when it is above zero; and attach the marker
    - `sidebar_marker` returns the tier text for `declared`, and for `native`/`linked` the tier text plus
      either `"<State> · <age>s"` from a fresh cache slot or `"Status unknown"`, reading only
      `readiness.get_cached` so the function issues no outbound request
    - `pending_drafts` returns the `status='pending'` count or `None` on query failure, and never raises
    - Keep the function pure and free of outbound HTTP
    - _Requirements: 2.1, 2.2, 2.3, 2.5, 2.6, 2.7, 2.8, 2.9, 3.2, 9.1, 9.4, 12.7, 13.1_

- [ ] 11. Carry the request path and nav cookie into the renderer

  - [~] 11.1 Add the request context to `auth.py`
    - Add the frozen `RequestCtx(path, nav_collapsed)` and the `REQUEST_CTX` contextvar, and set it on one
      added line in `require_role`'s dependency, after the existing `CURRENT_USER.set(user)`
    - Add `_nav_collapsed`, which intersects the `vq_nav` cookie with `GROUP_ORDER` so no
      attacker-controlled string reaches the response body
    - Change nothing in the authorisation logic: the session lookup, the 303/401 split, the same-origin
      check, the rank comparison, the scrypt parameters and the login throttling limits stay as they are
    - _Requirements: 2.7, 5.1, 5.2, 5.5, 5.6, 5.7, 5.8, 5.9, 5.10_

  - [ ]* 11.2 Write tests for the request context and the unchanged guard
    - A cookie value outside `GROUP_ORDER` is ignored; an unauthenticated GET still gets 303 to `/login`
      carrying `next`, an unauthenticated non-GET still gets 401, and an under-ranked session still gets 403
    - _Requirements: 5.7, 5.8, 5.9, 5.10_

- [ ] 12. Render the sidebar from `ui.py`

  - [~] 12.1 Replace the top nav with the sidebar shell
    - Delete `NAV`; keep `admin_page(title, body, active="", pending=None)`'s signature byte-identical so the
      twelve existing call sites stay untouched
    - Render the groups returned by `nav.build_nav`, reading the path and collapse set from `REQUEST_CTX`,
      emitting `<details open>` for a group absent from the cookie set, `aria-current="page"` on the active
      item, the pending badge, the tier and readiness markers, and a `Tier_Declared` entry as text with a
      `title` carrying the backlog reason and no hyperlink
    - Keep the signed-in user's name, role and the sign-out control on every page; make `RANK` an alias of
      `auth.ROLE_RANK`
    - HTML-escape every label, group name, marker and href taken from the registry
    - _Requirements: 2.1, 2.2, 2.7, 2.8, 2.10, 2.12, 2.13, 3.2, 13.1_

  - [~] 12.2 Add the sidebar styles and the disclosure controls
    - Extend `STYLE` with the sidebar grid, the sticky column, the group `<details>`/`<summary>` rules, the
      active-item rules and the `.whoami` block
    - Add the `@media (max-width:899px)` rules that collapse the sidebar behind a control labelled `Menu`,
      with the checkbox preceding `.shell` in document order so the `:checked ~ .shell #sidebar` selector
      resolves
    - Add the inline `toggle` listener that writes the `vq_nav` session cookie, per the task 1.3 decision; if
      that decision drops persistence, omit the listener and keep collapse client-side
    - _Requirements: 2.2, 2.11_

  - [ ]* 12.3 Write `tests/test_prop_nav_regression.py`
    - **Property 2: No navigation regression against Legacy_Nav**
    - Generate a role and a valid registry; assert `legacy_hrefs_for(role)` is a subset of
      `rendered_hrefs_for(role)`, every shared href keeps its `Legacy_Nav` label, and the rendered entry
      count is at least 2 for `viewer`, 6 for `editor`, 7 for `admin` and 8 for `owner`
    - **Validates: Requirements 2.4, 2.5, 2.6**
    - _Requirements: 2.4, 2.5, 2.6_

  - [ ]* 12.4 Write `tests/test_prop_sidebar_roles.py`
    - **Property 1: Sidebar entries are a subset of what the role permits**
    - Generate a valid registry, a role from `{viewer, editor, admin, owner}` and a request path; assert
      `Role_Rank[role] >= Role_Rank[entry.min_role]` for every rendered entry, and that an `owner` sees all
      eight `Legacy_Nav` entries, all three unlisted routes and all nineteen product entries
    - **Validates: Requirements 2.3, 2.5, 2.6, 5.3**
    - _Requirements: 2.3, 2.5, 2.6, 5.3_

  - [ ]* 12.5 Write `tests/test_prop_sidebar_determinism.py`
    - **Property 13: Sidebar rendering is order-independent and idempotent**
    - Generate permutations of the registry entry list and a role; assert the rendered set of
      `(group, label, href)` triples is identical across permutations, that within-group order is independent
      of input order, and that rendering the same request twice produces byte-identical HTML
    - **Validates: Requirements 2.1, 2.2**
    - _Requirements: 2.1, 2.2_

  - [ ]* 12.6 Write `tests/test_prop_label_escaping.py`
    - **Property 10: Label escaping round trip**
    - Generate labels, group names and backlog reasons over an alphabet seeded with `<`, `>`, `&`, `"`, `'`
      and non-ASCII code points; assert that parsing the rendered sidebar and reading the entry's text
      content returns the original label unchanged, and that the raw body carries no unescaped generated
      metacharacter
    - **Validates: Requirements 2.12**
    - _Requirements: 2.12_

  - [ ]* 12.7 Write the first-party page smoke test
    - Assert each of the twelve `admin_page` call sites still renders 200 with its existing `active` key for a
      sufficiently ranked session, and that `/admin`, `/approvals`, `/admin/studio`, `/admin/manual`,
      `/admin/affiliates`, `/admin/launch` and `/admin/team` serve 200 while every entry is `not_configured`
    - _Requirements: 2.13, 9.4_

- [~] 13. Checkpoint — sidebar and first-party pages
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 14. Add the product pages and the hand-off route

  - [~] 14.1 Implement `GET /admin/products/{key}`
    - `growth_api/app/products.py`, guarded by `require_role` at the entry's recorded minimum role with the
      decorator floor at `admin` plus the in-handler exact check
    - `Tier_Native`: render the entry's registered read actions through the `Action_Runner` into the Growth OS
      layout when the state is `connected`; `Tier_Linked`: render the readiness state with its age in
      seconds, the governance caution for a product that can message people, and a hand-off control pointing
      at the Growth OS-relative `/go/{key}` rather than the configured origin
    - `Tier_Declared` and an unknown key return 404 from both product routes
    - _Requirements: 3.3, 3.4, 3.5, 3.6, 3.7, 3.8, 5.3, 6.1, 9.6, 12.7_

  - [~] 14.2 Implement `GET /go/{key}`
    - `require_role`-guarded at the entry's minimum role; look the origin up server-side and answer 302 to
      the configured origin joined with `handoff_path`, forwarding no credential and no Growth OS session
      token
    - Render the anchor with `target="_blank"` and `rel="noopener noreferrer"`; 404 for a `Tier_Declared` or
      unknown key
    - _Requirements: 3.4, 3.5, 3.7, 3.8, 5.3, 5.4_

  - [ ]* 14.3 Write the degradation example test
    - A `Tier_Native` page whose product cannot be reached renders the page shell, the failure reason in
      plain language and the configuration variable names to check, and answers within 12 seconds
    - Every other rendered sidebar entry stays usable while one entry is not `connected`
    - _Requirements: 9.1, 9.2, 9.3_

- [ ] 15. Add the readiness page and the refresh endpoints

  - [~] 15.1 Implement the readiness page
    - Admin-guarded; one row per `PROBEABLE` entry carrying the state, the age in whole seconds and a
      `safe_detail` detail string, served from `get_or_refresh`
    - Render the aggregate summary: the count configured and the count `connected` out of the total
      `Tier_Native` plus `Tier_Linked` entries
    - State on the page that Growth OS governs only sends initiated inside Growth OS, and that a person
      signed in directly to a product's own UI can send without the compliance gate and without the approval
      step
    - Import `ui.admin_page` inside the handler so the module import graph stays acyclic
    - _Requirements: 4.16, 9.5, 12.4, 12.7_

  - [~] 15.2 Implement the refresh endpoints
    - A per-product `Test connection` handler calling `refresh_one` and replacing that key's cached record,
      and a full-refresh handler calling `refresh_all`
    - Both guarded by `require_role` at minimum role `admin`, both subject to the same-origin check on the
      non-GET path
    - _Requirements: 4.14, 4.15, 4.16, 5.3, 5.7_

- [ ] 16. Wire the application together

  - [~] 16.1 Update `main.py`
    - Include `readiness.router` and `products.router`
    - Install `RedactingFilter` on the root logger in `lifespan`
    - Add the missing-draft 404 guard in `decide`
    - Leave `/health` answering 200 from process-local state with no product probe, and leave migrations
      running through `growth_api/app/migrate.py` at startup under advisory lock `727274`
    - _Requirements: 8.4, 11.6, 11.7, 11.8_

  - [ ]* 16.2 Write the `/health` smoke test
    - `GET /health` returns 200 and the stub opener records zero calls
    - _Requirements: 11.8_

  - [ ]* 16.3 Write `tests/test_prop_registry_routes.py`
    - **Property 3: Registry to route consistency**
    - Generate a valid registry, a role and a signed-in session; assert every rendered href resolves to a
      route in the app route table and returns a status in `{200, 303}` and never 404, that a session below a
      `Tier_Native` route's recorded minimum gets 403, and that an unauthenticated GET gets 303
    - **Validates: Requirements 2.1, 3.3, 3.5, 3.7, 5.8, 5.9, 5.10**
    - _Requirements: 2.1, 3.3, 3.5, 3.7, 5.8, 5.9, 5.10_

  - [ ]* 16.4 Write `tests/test_prop_compliance_gate.py`
    - **Property 5: No outbound send bypasses the compliance gate**
    - Generate bodies mixing safe phrases with phrases matching every `BLOCK_PATTERNS` and `WARN_PATTERNS`
      rule, a channel from the known set and a draft kind
    - Assert the persisted status is `rejected` whenever `compliance.check()` reports a blocking finding, that
      no draft reaches `approved`, `auto_approved` or `sent` while its stored body produces a blocking
      finding, and that every persisted `Public_Channel` content body carries the ASCI disclaimer text
    - **Validates: Requirements 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7, 7.8**
    - _Requirements: 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7, 7.8_

  - [ ]* 16.5 Write `tests/test_prop_secret_leakage.py`
    - **Property 7: Secrets and configured base URLs never reach rendered output**
    - Generate high-entropy credential values and base URL hosts bound to the connector environment
      variables; render the readiness page, every `Tier_Native` product page and each error response, and
      capture log output
    - Assert no rendered body, error detail or log record contains any generated credential value or generated
      base URL host
    - **Validates: Requirements 8.2, 8.3, 8.4, 3.8**
    - _Requirements: 3.8, 8.2, 8.3, 8.4_

  - [ ]* 16.6 Write `tests/test_prop_migrations_idempotent.py`
    - **Property 9: New migrations are idempotent**
    - Generate a repeat count of 1 to 3 and a shuffled order over migrations numbered 005 and higher; this
      feature adds none, so the generated set is empty and the property reduces to asserting that
      `001_schema.sql`, `002_affiliates_referrals_launch.sql`, `003_content_studio.sql` and
      `004_users_sessions_audit.sql` hash to their committed values
    - **Validates: Requirements 10.9, 10.10, 11.6**
    - _Requirements: 10.9, 10.10, 11.6_

  - [ ]* 16.7 Write the audit row example tests
    - One example each for sign-in, sign-out and a role change, asserting the `audit_log` row records the
      acting user identifier, the action name, the target, a detail string and a timestamp
    - Assert `/admin/activity` serves users at rank `admin` or above
    - _Requirements: 12.1, 12.2, 12.3_

- [~] 17. Checkpoint — full application
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 18. Repository hygiene — version capture is a hard predecessor

  - [~] 18.1 Rewrite `.gitignore` to the final pattern set
    - `.env`, `.venv/`, `node_modules/`, `__pycache__/`, `.pytest_cache/`, `backups/`, `*.bak`, plus one line
      per vendored directory for all eighteen trees
    - Remove the duplicate `backups/` entry so every pattern appears exactly once
    - Requires tasks 2.2 and 4.3 to be complete: the versions must already be captured and committed
    - _Requirements: 8.6, 10.1, 10.2, 10.3_

  - [~] 18.2 **[CONFIRMATION GATE — DO NOT DELETE]** Present the `.bak` removal for approval
    - List all thirteen files by path: the four at the repository root
      (`.env.example.pre_unified_connectors_20261028_012041.bak`,
      `.env.integration.example.pre_auth_patch_20261027_233657.bak`,
      `.env.integration.example.pre_auth_patch_20261027_233728.bak`,
      `.env.pre_connector_setup_20261028_003504.bak`), the two under `tests/`, and the seven under
      `growth_api/app/` (`integrations.py.bak-20261027-221435`,
      `integrations.py.bak-actions-20261027-225341`,
      `integrations.py.pre_auth_patch_20261027_233657.bak`,
      `integrations.py.pre_auth_patch_20261027_233728.bak`,
      `integrations.py.pre_dashboard_actions_20261027_231154.bak`,
      `integrations.py.pre_ui_upgrade.bak`, `main.py.pre_integrations.bak`)
    - Present the deletion commands and wait for explicit user approval; delete nothing on your own
      initiative. The `*.bak` ignore rule stops new ones being committed and removes none of these
    - _Requirements: 10.4, 10.5_

  - [~] 18.3 **[CONFIRMATION GATE — DO NOT DELETE]** Present the nested tree removal and the untracking commands
    - Present the removal of the nested duplicate `vq-growth/` directory so exactly one Growth OS source
      tree remains, rooted at `growth_api/`, and wait for explicit approval
    - Present `git rm -r --cached <dir>` for every vendored tree already in the git index, paired with its
      `.gitignore` line: an ignore rule does not untrack an already-tracked path, so both steps are needed
      and `git rm -r --cached` stages the untracking while leaving the files on disk
    - State in the prompt that the eighteen trees are large and cannot be re-downloaded from this repository,
      so a deletion is unrecoverable here
    - _Requirements: 10.1, 10.5, 10.8_

  - [ ]* 18.4 Write the repository-state test
    - One test covering the `.gitignore` pattern set with each pattern appearing exactly once, the absence of
      any file whose name ends in `.bak`, the absence of a nested duplicate source tree, and a
      `git status --porcelain` run reporting no untracked path inside a vendored tree, `.venv` or
      `node_modules`
    - _Requirements: 10.1, 10.2, 10.3, 10.4, 10.5, 10.8_

- [ ] 19. Documentation and the environment example

  - [~] 19.1 Add the products table, the re-obtain instructions and the scope sentence to `README.md`
    - One row per registry entry — label, upstream URL, pinned version — generated from `registry.py` rather
      than typed, so drift is a test failure; Chatwoot's row states plainly that no local copy exists
    - The `git clone` / `git checkout <pinned-version>` command shape for recovering a removed tree
    - The scope sentence in the introduction: this repository configures and connects products and does not
      install them
    - _Requirements: 10.7, 11.3_

  - [~] 19.2 Add the heavy-products memory table to `README.md`
    - One row each for PostHog, Sentry, Temporal, Metabase and Windmill carrying the minimum memory figure,
      the upstream documentation URL it was transcribed from, and nothing else
    - Open the cited page and copy what it states; where a page states no minimum, write
      `not stated upstream` rather than a guess
    - State that each of those five needs a separately sized host rather than a slot on the Growth OS box
    - _Requirements: 11.4_

  - [~] 19.3 Add the onboarding and secret-handling documentation to `README.md`
    - The onboarding steps for one product: the `RegistryEntry` fields, the environment variable names to add
      to `.env.example`, the default probe path, the `Product_Action_Catalog` entries, and the tests to add
    - The AWS SSM parameter paths, each credential parameter marked type `SecureString`, and instructions for
      setting values without printing any stored value back to a terminal or a transcript
    - _Requirements: 8.7, 8.8, 13.4_

  - [~] 19.4 Regenerate `.env.example` from the registry
    - One placeholder line per name returned by `registry.declared_env_names()`, every credential placeholder
      empty or clearly marked
    - For each product supporting scoped credentials, document the least-privilege scope its registered action
      set requires
    - _Requirements: 5.11, 8.5_

  - [ ]* 19.5 Write the documentation and compose assertions
    - One assertion per required string in `README.md` and `.env.example`, including the nineteen-row products
      table matching `registry.py`
    - One assertion on the parsed `docker-compose.yml`: the service set is exactly `postgres`, `growth-api`,
      `n8n`, `caddy` and `backup`
    - _Requirements: 5.11, 8.5, 10.7, 11.1, 11.3, 11.4, 13.4_

- [~] 20. Final checkpoint — run the recorded suite
  - Install dependencies: `pip install -r growth_api/requirements.txt pytest httpx hypothesis`
  - Start the database:
    `docker run -d --rm --name vqpg -e POSTGRES_USER=growth -e POSTGRES_PASSWORD=growth -e POSTGRES_DB=vqtest -p 5433:5432 postgres:16`
  - PowerShell: `$env:GROWTH_DB_URL='postgresql://growth:growth@localhost:5433/vqtest'; pytest -q`
  - Bash: `GROWTH_DB_URL=postgresql://growth:growth@localhost:5433/vqtest pytest -q`
  - Ensure all tests pass, ask the user if questions arise.
  - _Requirements: 10.11_

## Notes

- Sub-tasks marked `*` are test tasks and can be skipped for a faster MVP; every other sub-task is core
  implementation. Top-level tasks carry no `*`.
- Tasks 1.1, 1.2 and 1.3 are **decision tasks**: an executor presents the question and stops. Task 1.1
  blocks task 3.3, and task 1.3's collapse-persistence answer decides whether task 12.2 ships the inline
  cookie listener.
- Tasks 18.2 and 18.3 are **confirmation gates**: they present commands and wait. Nothing is deleted from
  disk without explicit user approval, because the eighteen vendored trees cannot be re-downloaded from
  here. An ignore rule does not untrack an already-tracked path, so each `.gitignore` line for an
  already-tracked tree is paired with `git rm -r --cached`.
- Task 2 is irreversible-first: all nineteen pinned versions are read and committed before any tree is
  removed or untracked. Every subtask of task 18 depends on task 2.2, and task 4.3 consumes its output.
  A tree yielding no version falls through to `UNPINNED`, which `validate_registry` rejects, so the omission
  cannot ship.
- Tasks 4.1 and 8.1 are deliberately written before their implementations, because `validate_registry`'s ten
  rules and the eight `Readiness_State` values are crisp enough to specify in a test first. They are
  therefore scheduled one wave ahead of the code they cover and are expected to fail until that wave lands.
- Each of the thirteen property tests is one test module at the path fixed by the design, configured for a
  minimum of 100 Hypothesis iterations, and tagged with a comment naming its design property, for example
  `# Feature: unified-platform-integration, Property 6: Readiness never reports connected without a
  successful authenticated probe`.
- No property test performs a real network call: every one binds a stub transport through
  `integrations._build_opener`, and the readiness tests inject a controllable monotonic clock. The live
  product probe test is the only test in the suite that touches the network, and it skips unless that
  product's environment variables are set.
- P4, P6 and P12 run in-process with no database. The other ten property tests and the example tests need
  PostgreSQL at `GROWTH_DB_URL`.
- Steering constraints that hold across every task: `require_role` on every page and form handler; no change
  to the scrypt parameters, the login throttling limits or the same-origin check; no compliance or approval
  bypass; claims only from `product_facts.json`; no profit, return or win-rate claims anywhere; no secret
  printed, logged or committed; schema changes only as new numbered idempotent files, of which this feature
  adds none; and the test suite runs before any task is called done.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2", "1.3", "1.4", "2.1"] },
    { "id": 1, "tasks": ["2.2", "3.1"] },
    { "id": 2, "tasks": ["3.2", "3.3", "4.1"] },
    { "id": 3, "tasks": ["4.2", "6.1"] },
    { "id": 4, "tasks": ["4.3", "6.2"] },
    { "id": 5, "tasks": ["4.4", "7.1"] },
    { "id": 6, "tasks": ["7.2", "8.1"] },
    { "id": 7, "tasks": ["7.3", "8.2"] },
    { "id": 8, "tasks": ["7.4", "8.3", "10.1"] },
    { "id": 9, "tasks": ["7.5", "7.6", "8.4", "11.1"] },
    { "id": 10, "tasks": ["8.5", "10.2", "11.2"] },
    { "id": 11, "tasks": ["12.1"] },
    { "id": 12, "tasks": ["12.2", "14.1", "15.1"] },
    { "id": 13, "tasks": ["12.3", "12.4", "12.5", "12.6", "12.7", "14.2", "15.2"] },
    { "id": 14, "tasks": ["14.3", "16.1"] },
    { "id": 15, "tasks": ["16.2", "16.3", "16.4", "16.5", "16.6", "16.7", "18.1", "19.1", "19.4"] },
    { "id": 16, "tasks": ["18.2", "18.3", "19.2"] },
    { "id": 17, "tasks": ["18.4", "19.3"] },
    { "id": 18, "tasks": ["19.5"] }
  ]
}
```
