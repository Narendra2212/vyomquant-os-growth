# Requirements Document

## Introduction

This feature turns the eighteen product source trees sitting at the root of this repository, plus the
externally hosted Chatwoot instance, into one navigable platform fronted by the existing Growth OS
admin UI (`growth_api/`, FastAPI, PostgreSQL).

### What "unified" means here, stated plainly

Eighteen heterogeneous products written in TypeScript, Python, PHP, Go, Rust, Elixir and Clojure cannot
merge into one FastAPI process. No amount of work makes PostHog, Sentry, Temporal, Metabase and Mautic
a single application. Unification in this feature happens at exactly four layers, and nowhere else:

1. **Navigation.** One grouped, role-gated left sidebar, generated from a product registry, is the single
   entry point for every feature in the platform. A team member stops memorising URLs.
2. **Identity.** Growth OS is the only user-facing login. Each product is reached with a per-product
   service account held in environment variables.
3. **Data.** Selected products are read and written through an allow-listed action catalog, and the
   results render inside Growth OS pages in the Growth OS layout.
4. **Operations.** One readiness view, one audit trail, one set of configuration variable names, one
   deployment story.

### Confirmed scope decisions

- **Integration model.** Two integration depths ship: a registry-driven sidebar with readiness status and
  hand-off links to each product's own UI, and native Growth OS pages that call product APIs and render
  the data in the Growth OS layout. Reverse-proxy embedding of product UIs under `/apps/<product>` is out
  of scope. A source-level merge of the vendored products is out of scope.
- **Hosting.** This repository configures and connects; it does not install products. `docker-compose.yml`
  gains no new services. Deploying the heavy products is a separate concern.
- **First batch.** The integration framework plus the seven products that already have environment
  plumbing and probe code in `growth_api/app/integrations.py`: Postmill, Twenty, Chatwoot, PostHog,
  listmonk, Mautic and n8n. Chatwoot has no vendored directory and is external-only. The remaining twelve
  products are recorded at `Tier_Declared`, so the sidebar shows an honest backlog instead of dead links.
- **Identity.** No new identity provider, and no product-to-Growth-OS single sign-on.
- **Committability.** The vendored trees leave version control, each product's version is pinned in the
  registry, the stray `.bak` files are deleted, and the nested duplicate `vq-growth/` directory is deleted.
- **Overlap groups get no winner yet.** Error tracking (Sentry, GlitchTip), orchestration (n8n, Windmill,
  Activepieces, Temporal), analytics and BI (PostHog, Metabase, analytics-master) and messaging (listmonk,
  Mautic, Novu, Postiz) each contain more than one product doing the same job. The registry records the
  overlap group per entry so the duplication stays visible as a pending decision.
- **Navigation shape.** The current horizontal top nav becomes a grouped collapsible left sidebar driven by
  the registry, with the existing role semantics preserved exactly.
- **Sends.** Every send that Growth OS initiates passes the compliance gate and the approval step.

### Honest limits

- Growth OS governs only the sends that Growth OS initiates. A person who signs in directly to listmonk,
  Mautic, Postmill, Novu or Postiz can send a message without passing the Growth OS compliance gate or the
  approval step. The UI states this limit rather than implying control it does not have.
- Readiness is a probe result with an age, not a guarantee. A product can break in the seconds after a
  successful probe.
- A configured base URL is not proof of working credentials, and a `connected` probe of a read endpoint is
  not proof that every registered action is permitted by the service account's scopes.
- `Tier_Declared` entries do nothing except appear in the backlog. No data flows for those twelve products.

### Correction to the recorded scope note

The scope decision recorded "the remaining eleven" products as `Tier_Declared`. Counting the eighteen
vendored directories against the seven-product first batch gives **twelve**, because only six of the first
batch are vendored (listmonk, Mautic, n8n, PostHog, Postmill, Twenty) while Chatwoot is external-only:
18 − 6 = 12. This document uses twelve and names all twelve in the Glossary so the count is unambiguous.

---

## Glossary

- **Growth_OS**: The FastAPI service in `growth_api/`, its admin HTML pages, and its PostgreSQL database.
  Growth_OS is the only component this feature adds code to.
- **Repository**: The working tree rooted at the directory containing `docker-compose.yml` and `growth_api/`.
- **Product**: One of the nineteen third-party systems in scope: the eighteen vendored products plus Chatwoot.
- **Vendored_Tree**: One of the eighteen product source directories at the Repository root:
  `activepieces-main`, `analytics-master`, `glitchtip-master`, `listmonk-master`, `mautic-7.x`,
  `metabase-master`, `n8n`, `novu-next`, `openenrich-main`, `opentelemetry-collector-main`,
  `posthog-master`, `postiz-app-main`, `postmill-app-main`, `sentry-master`, `temporal-main`,
  `twenty-main`, `uptime-kuma-master`, `windmill-main`.
- **First_Batch**: The seven Products with existing environment plumbing and probe code in
  `growth_api/app/integrations.py`: Postmill, Twenty, Chatwoot, PostHog, listmonk, Mautic, n8n.
- **Backlog_Twelve**: The twelve Products recorded at `Tier_Declared` in this feature: Activepieces,
  analytics-master, GlitchTip, Metabase, Novu, OpenEnrich, OpenTelemetry Collector, Postiz, Sentry,
  Temporal, Uptime Kuma, Windmill.
- **Product_Registry**: One declarative, in-process data structure in `growth_api/app/` that holds one
  Registry_Entry per Product and is readable without a database connection and without network access.
- **Registry_Entry**: One record in the Product_Registry describing a single Product.
- **Registry_Key**: The stable lowercase identifier of a Registry_Entry, used in URLs and in cache keys.
- **Integration_Tier**: The declared integration depth of a Registry_Entry. Exactly three values exist:
  - **Tier_Native**: Product data is read and written through the Product_Action_Catalog and rendered
    inside a Growth_OS page. Displayed to users as `Built in`.
  - **Tier_Linked**: Growth_OS shows readiness and a hand-off control that opens the Product's own UI.
    Displayed to users as `Opens in product`.
  - **Tier_Declared**: The Product is recorded with a backlog reason and carries no link, no probe and no
    route. Displayed to users as `Planned`.
- **Overlap_Group**: The name of the capability a Registry_Entry duplicates with other entries. Permitted
  values: `error_tracking`, `orchestration`, `analytics_bi`, `messaging`, `none`.
- **Sidebar_Renderer**: The Growth_OS component that produces the left sidebar HTML for a request, replacing
  the hardcoded module-level `NAV` list in `growth_api/app/ui.py`.
- **Sidebar_Group**: One of the five collapsible groups the Sidebar_Renderer emits: `Growth`, `Content`,
  `Revenue`, `Products`, `Operations`.
- **Role_Rank**: The existing ordering in `growth_api/app/ui.py` and `growth_api/app/auth.py`:
  `viewer` = 1, `editor` = 2, `admin` = 3, `owner` = 4.
- **Legacy_Nav**: The pre-change hardcoded module-level `NAV` list in `growth_api/app/ui.py`, as
  `(key, href, label, minimum role)` tuples, rendered as a horizontal top nav bar:

  | key | href | label | minimum role |
  | --- | --- | --- | --- |
  | dashboard | `/admin` | Dashboard | viewer |
  | studio | `/admin/studio` | Content studio | editor |
  | approvals | `/approvals` | Approvals | editor |
  | manual | `/admin/manual` | Post manually | editor |
  | creators | `/admin/affiliates` | Creators | viewer |
  | payouts | `/admin/payouts` | Payouts | admin |
  | launch | `/admin/launch` | Launch | editor |
  | team | `/admin/team` | Team | owner |

  Legacy_Nav renders an entry when the signed-in user's Role_Rank is greater than or equal to the entry's
  minimum role rank, which yields exactly: `viewer` → Dashboard, Creators (2 entries); `editor` → those
  plus Content studio, Approvals, Post manually, Launch (6 entries); `admin` → those plus Payouts
  (7 entries); `owner` → those plus Team (8 entries).
- **Legacy_Unlisted_Route**: An existing role-gated Growth_OS page absent from Legacy_Nav and therefore
  reachable today only by typing the URL: `/admin/integrations` (admin), `/admin/activity` (admin),
  `/account` (viewer).
- **Readiness_Prober**: The Growth_OS component that performs one read-only authenticated HTTP GET against
  a Product and maps the outcome to a Readiness_State. Implemented today as `_probe` in
  `growth_api/app/integrations.py`.
- **Readiness_State**: Exactly one of eight values: `not_configured`, `configuration_error`, `connected`,
  `auth_error`, `endpoint_mismatch`, `http_error`, `unreachable`, `probe_error`. The first seven are the
  values `_probe` emits today; `probe_error` is the normalised name for the generic `error` value that
  `_probe` currently emits from its catch-all handler.
- **Readiness_Cache**: The in-process store that holds the most recent Readiness_State and its capture
  timestamp per Registry_Key.
- **Staleness_Bound**: 60 seconds. The maximum age at which the Readiness_Cache serves a stored
  Readiness_State without issuing a new outbound request.
- **Probe_Timeout**: 4 seconds, the existing per-probe socket timeout.
- **Action_Timeout**: 10 seconds, the existing per-action socket timeout.
- **Response_Read_Cap**: 1,000,000 bytes, the existing maximum number of bytes read from a Product response.
- **Redirect_Policy**: The existing `_NoCrossHostRedirect` handler, which refuses any redirect that changes
  scheme, host or port.
- **Product_Action_Catalog**: The existing `_ACTIONS` allow-list in `growth_api/app/integrations.py`,
  mapping a `(provider, action)` pair to an HTTP method, a path template and a payload validation mode.
- **Product_Action**: One `(provider, action)` pair present in the Product_Action_Catalog.
- **Action_Runner**: The existing `run_integration_action` handler, the only component that issues
  business HTTP calls to a Product.
- **Service_Account**: The per-Product credential set, supplied only through process environment variables,
  that Growth_OS uses to authenticate to that Product.
- **Secret_Variable**: Any environment variable holding a token, key, password or Authorization value.
- **Compliance_Gate**: `compliance.check()` in `growth_api/app/compliance.py`.
- **Draft_Chokepoint**: `save_draft()` in `growth_api/app/common.py`, the single function through which
  every outbound message becomes a `drafts` row after Compliance_Gate runs.
- **Approval_Step**: The human decision at `/approvals` and `/admin/studio`, which moves a draft from
  `pending` to `approved` or `rejected`.
- **Public_Channel**: A channel in the existing `PUBLIC_CHANNELS` set in `growth_api/app/compliance.py`.
- **Audit_Log**: The `audit_log` table and the `audit()` helper in `growth_api/app/auth.py`.
- **Migration_File**: A numbered `.sql` file in `growth_api/app/sql/`, applied in filename order at startup
  under a PostgreSQL advisory lock by `growth_api/app/migrate.py`. Files `001_schema.sql`,
  `002_affiliates_referrals_launch.sql`, `003_content_studio.sql` and `004_users_sessions_audit.sql` exist.
- **Product_Facts**: `growth_api/app/data/product_facts.json`, the only permitted source of claims about
  VyomQuant.

---

## Requirements

### Requirement 1: Product registry as the single source of truth

**User Story:** As the Growth OS owner, I want one declarative registry that describes every product in the
platform, so that navigation, readiness, documentation and the integration backlog cannot drift apart.

#### Acceptance Criteria

1. THE Product_Registry SHALL contain exactly nineteen Registry_Entry records: one for each of the eighteen
   Vendored_Tree products and one for Chatwoot.
2. THE Product_Registry SHALL record, for every Registry_Entry, a Registry_Key, a display label, a
   Sidebar_Group, an Integration_Tier, an Overlap_Group value, a pinned version or commit reference, a
   vendored directory name or the value `external`, and a purpose description of at most 120 characters.
3. WHERE a Registry_Entry declares Tier_Native, THE Product_Registry SHALL additionally record the base URL
   environment variable name, the Service_Account environment variable names, the probe path environment
   variable name, the default probe path, the Growth_OS route path, the minimum role for that route, and at
   least one Product_Action present in the Product_Action_Catalog.
4. WHERE a Registry_Entry declares Tier_Linked, THE Product_Registry SHALL additionally record the base URL
   environment variable name, the probe path environment variable name, the default probe path, the
   Service_Account environment variable names, and the hand-off path of the Product's own UI.
5. WHERE a Registry_Entry declares Tier_Declared, THE Product_Registry SHALL additionally record a backlog
   reason of at least 20 characters, and SHALL record no Service_Account environment variable name.
6. THE Product_Registry SHALL assign Tier_Native or Tier_Linked to exactly the seven First_Batch Products
   and Tier_Declared to exactly the twelve Backlog_Twelve Products.
7. THE Product_Registry SHALL record the Overlap_Group value `error_tracking` for Sentry and GlitchTip,
   `orchestration` for n8n, Windmill, Activepieces and Temporal, `analytics_bi` for PostHog, Metabase and
   analytics-master, `messaging` for listmonk, Mautic, Novu and Postiz, and `none` for every other
   Registry_Entry.
8. IF two Registry_Entry records share a Registry_Key, THEN THE Growth_OS SHALL fail startup with a message
   naming the duplicated Registry_Key.
9. IF a Registry_Entry omits a field that the entry's declared Integration_Tier requires, THEN THE Growth_OS
   SHALL fail startup with a message naming the Registry_Key and the missing field name.
10. THE Product_Registry SHALL load without a database connection and without an outbound network request.

---

### Requirement 2: Sidebar navigation generated from the registry

**User Story:** As a signed-in team member, I want one grouped left sidebar that lists every feature my role
permits, so that I can reach the whole platform without memorising URLs.

#### Acceptance Criteria

1. THE Sidebar_Renderer SHALL build every rendered navigation entry from Legacy_Nav, the
   Legacy_Unlisted_Route set and the Product_Registry.
2. WHEN a signed-in user requests any Growth_OS admin page, THE Sidebar_Renderer SHALL render the navigation
   as a left sidebar containing the five Sidebar_Group groups, each group collapsible.
3. WHILE a signed-in user's Role_Rank is lower than a navigation entry's minimum role rank, THE
   Sidebar_Renderer SHALL omit that entry from the rendered HTML.
4. THE Sidebar_Renderer SHALL render, for each of the four roles in Role_Rank, every Legacy_Nav href and
   label that Legacy_Nav rendered for that role, with the same href and the same label text.
5. WHEN a user whose role is `viewer` requests an admin page, THE Sidebar_Renderer SHALL render the `/admin`
   and `/admin/affiliates` entries and SHALL omit the `/admin/studio`, `/approvals`, `/admin/manual`,
   `/admin/launch`, `/admin/payouts`, `/admin/team`, `/admin/integrations` and `/admin/activity` entries.
6. WHEN a user whose role is `owner` requests an admin page, THE Sidebar_Renderer SHALL render all eight
   Legacy_Nav entries, all three Legacy_Unlisted_Route entries, and one entry for each of the nineteen
   Registry_Entry records.
7. WHEN the requested path equals a rendered entry's href, THE Sidebar_Renderer SHALL mark that entry as the
   active entry.
8. WHILE the `/approvals` entry is rendered and at least one draft has status `pending`, THE Sidebar_Renderer
   SHALL render the count of pending drafts on that entry.
9. THE Sidebar_Renderer SHALL complete rendering without issuing an outbound HTTP request.
10. WHERE a Registry_Entry declares Tier_Declared, THE Sidebar_Renderer SHALL render the entry label with the
    `Planned` marker and without a hyperlink.
11. WHEN the rendered viewport width is below 900 pixels, THE Sidebar_Renderer SHALL render the sidebar
    collapsed behind a control labelled `Menu`.
12. THE Sidebar_Renderer SHALL HTML-escape every label, group name, marker and href taken from the
    Product_Registry before writing those values into the response body.
13. THE Sidebar_Renderer SHALL render the signed-in user's name, role and the sign-out control on every
    admin page, as `admin_page` does today.

---

### Requirement 3: Integration tiers and the guarantee each tier carries

**User Story:** As an admin, I want each product's integration depth labelled in the UI, so that nobody
mistakes a hand-off link for a working integration.

#### Acceptance Criteria

1. THE Growth_OS SHALL support exactly the three Integration_Tier values Tier_Native, Tier_Linked and
   Tier_Declared.
2. THE Growth_OS SHALL label every rendered Product entry with the plain-language tier text `Built in` for
   Tier_Native, `Opens in product` for Tier_Linked, and `Planned` for Tier_Declared.
3. WHERE a Registry_Entry declares Tier_Native, THE Growth_OS SHALL serve a page at the entry's recorded
   Growth_OS route that renders data obtained through the Product_Action_Catalog, and SHALL guard that route
   with `require_role` at the entry's recorded minimum role.
4. WHERE a Registry_Entry declares Tier_Linked, THE Growth_OS SHALL render a hand-off control that opens the
   Product's own UI in a new browsing context, together with the entry's current Readiness_State and the age
   of that state in seconds.
5. WHERE a Registry_Entry declares Tier_Declared, THE Growth_OS SHALL render the recorded backlog reason and
   SHALL serve HTTP 404 for every product route built from that Registry_Key.
6. THE Growth_OS SHALL render Product data exclusively from Growth_OS templates populated by JSON responses
   obtained through the Action_Runner.
7. IF a request reaches a Tier_Native product route whose Registry_Key is absent from the Product_Registry,
   THEN THE Growth_OS SHALL respond with HTTP 404.
8. WHERE a Registry_Entry declares Tier_Linked, THE Growth_OS SHALL render the hand-off target host as
   configured by the deployment operator without disclosing the configured base URL string in the page body.

---

### Requirement 4: Readiness status from authenticated probes, with bounded staleness

**User Story:** As an admin, I want honest per-product readiness with a visible age, so that I can tell
"configured" from "connected" and know how fresh that answer is.

#### Acceptance Criteria

1. THE Readiness_Prober SHALL report exactly one Readiness_State value for every Registry_Entry whose
   Integration_Tier is Tier_Native or Tier_Linked.
2. WHEN a Registry_Entry's base URL variable is empty, or holds a value that is not an HTTP or HTTPS origin
   free of embedded credentials, path, query and fragment, THE Readiness_Prober SHALL report
   `not_configured`.
3. IF a Registry_Entry's configured probe path does not begin with exactly one `/` character, THEN THE
   Readiness_Prober SHALL report `configuration_error` and SHALL name the probe path variable in the detail
   text.
4. IF a Registry_Entry's required Service_Account variable is empty, THEN THE Readiness_Prober SHALL report
   `not_configured` and SHALL name the missing variable in the detail text.
5. WHEN an authenticated probe returns an HTTP status from 200 to 299, THE Readiness_Prober SHALL report
   `connected`.
6. WHEN an authenticated probe returns HTTP 401 or HTTP 403, THE Readiness_Prober SHALL report `auth_error`.
7. WHEN an authenticated probe returns HTTP 404, THE Readiness_Prober SHALL report `endpoint_mismatch` and
   SHALL name the probe path variable in the detail text.
8. WHEN an authenticated probe returns any other HTTP status outside 200 to 299, THE Readiness_Prober SHALL
   report `http_error` together with the numeric status.
9. IF a probe exceeds Probe_Timeout, or the transport fails, THEN THE Readiness_Prober SHALL report
   `unreachable` and SHALL include only the exception type name in the detail text.
10. IF a probe raises any error other than a transport error or an HTTP error, THEN THE Readiness_Prober
    SHALL report `probe_error` and SHALL include only the exception type name in the detail text.
11. THE Readiness_Prober SHALL apply Redirect_Policy to every probe request.
12. WHILE the Readiness_Cache holds a Readiness_State for a Registry_Key with an age below Staleness_Bound,
    THE Readiness_Cache SHALL serve the stored value and THE Readiness_Prober SHALL issue no outbound
    request for that Registry_Key.
13. THE Readiness_Cache SHALL serve each Readiness_State together with the age of that state in whole
    seconds.
14. WHEN an admin submits the per-product `Test connection` control, THE Readiness_Prober SHALL issue a
    fresh probe for that Registry_Key and THE Readiness_Cache SHALL replace the stored value for that
    Registry_Key.
15. WHEN a full refresh of all configured entries runs, THE Readiness_Prober SHALL probe concurrently and
    SHALL return a result set within 6 seconds.
16. THE Growth_OS SHALL guard every readiness endpoint and every readiness page with `require_role` at
    minimum role `admin`.

---

### Requirement 5: Single user-facing login with per-product service accounts

**User Story:** As the owner, I want one login for the whole platform and no second identity system, so that
access control stays in one place and offboarding one person is one action.

#### Acceptance Criteria

1. THE Growth_OS SHALL authenticate every human user through the existing session login at `/login`.
2. THE Growth_OS SHALL remain the only identity authority for the Growth_OS admin UI.
3. THE Growth_OS SHALL guard every admin page and every form handler added by this feature with
   `require_role` at the minimum role recorded for that route in the Product_Registry.
4. THE Growth_OS SHALL authenticate to each Product using only that Product's Service_Account environment
   variables.
5. THE Growth_OS SHALL retain the existing scrypt password hashing parameters n = 16384, r = 8, p = 1 and a
   16-byte random salt.
6. THE Growth_OS SHALL retain the existing login throttling limits of 5 failed attempts per login and 20
   failed attempts per client IP address within 15 minutes.
7. THE Growth_OS SHALL retain the existing same-origin check on every request whose method is not GET.
8. IF an unauthenticated GET request reaches a page added by this feature, THEN THE Growth_OS SHALL respond
   with HTTP 303 to `/login` carrying the requested path and query in the `next` parameter.
9. IF an unauthenticated request whose method is not GET reaches a handler added by this feature, THEN THE
   Growth_OS SHALL respond with HTTP 401.
10. IF a signed-in user's Role_Rank is lower than a route's recorded minimum role rank, THEN THE Growth_OS
    SHALL respond with HTTP 403.
11. WHERE a Product supports scoped credentials, THE Repository SHALL document in `.env.example` the least
    privilege scope that the entry's registered Product_Action set requires.

---

### Requirement 6: Native product data inside Growth OS pages

**User Story:** As an admin, I want to read and create records in connected products from inside Growth OS,
so that routine work does not require signing in to a second tool.

#### Acceptance Criteria

1. WHEN an admin requests a Tier_Native product route and that entry's Readiness_State is `connected`, THE
   Growth_OS SHALL render the results of that entry's registered read Product_Action set in the Growth_OS
   layout.
2. THE Action_Runner SHALL execute only Product_Action pairs present in the Product_Action_Catalog.
3. IF a requested provider and action pair is absent from the Product_Action_Catalog, THEN THE Action_Runner
   SHALL respond with HTTP 404.
4. IF a submitted payload contains a field outside the requested action's allow-list, THEN THE Action_Runner
   SHALL respond with HTTP 422 and a message naming the accepted fields.
5. IF a payload is submitted to a read-only action, THEN THE Action_Runner SHALL respond with HTTP 422.
6. WHEN the Action_Runner creates a Postmill post, THE Action_Runner SHALL set the post status to `draft`
   regardless of the status value in the submitted payload.
7. THE Product_Action_Catalog SHALL expose write actions limited to record creation and draft creation.
8. THE Action_Runner SHALL apply Action_Timeout to every request, SHALL apply Redirect_Policy, and SHALL
   read at most Response_Read_Cap bytes of each Product response.
9. IF a Product rejects credentials with HTTP 401 or HTTP 403, THEN THE Action_Runner SHALL respond with
   HTTP 502 and a message naming the provider and the Product status code.
10. IF a Product returns HTTP 429, THEN THE Action_Runner SHALL respond with HTTP 503 and a message asking
    for a later retry.
11. IF a Product is unreachable, THEN THE Action_Runner SHALL respond with HTTP 502 and a message naming the
    provider and the exception type name.
12. IF a required Service_Account variable or required account identifier is missing, THEN THE Action_Runner
    SHALL respond with HTTP 424 and a message naming the missing variable.
13. WHEN the Action_Runner completes a write action, THE Growth_OS SHALL write an Audit_Log row recording the
    acting user identifier, the provider, the action name and the resulting HTTP status.
14. THE Growth_OS SHALL guard every Product_Action endpoint with `require_role` at minimum role `admin`.

---

### Requirement 7: Every Growth OS-initiated send passes the compliance gate

**User Story:** As the owner, I want every message that Growth OS sends to pass the compliance gate and a
human approval, so that adding eighteen products does not open a path around the gate.

#### Acceptance Criteria

1. THE Growth_OS SHALL create every outbound message as a `drafts` row through the Draft_Chokepoint.
2. THE Draft_Chokepoint SHALL call the Compliance_Gate before persisting a draft.
3. IF the Compliance_Gate returns at least one blocking finding, THEN THE Draft_Chokepoint SHALL persist the
   draft with status `rejected`.
4. WHEN the Compliance_Gate returns corrected text, THE Draft_Chokepoint SHALL persist the corrected text as
   the draft body.
5. WHEN an editor approves a draft whose body was edited in the Approval_Step, THE Growth_OS SHALL run the
   Compliance_Gate on the edited body, and IF a blocking finding remains, THEN THE Growth_OS SHALL respond
   with HTTP 400 and leave the draft status unchanged.
6. THE Growth_OS SHALL send only drafts whose status is `approved` or `auto_approved`.
7. WHERE a Product can deliver messages to people, THE Product_Action_Catalog SHALL expose record creation
   and draft creation actions only.
8. WHEN Growth_OS content targets a Public_Channel, THE Compliance_Gate SHALL ensure the ASCI disclaimer
   text is present in the persisted body.
9. THE Growth_OS SHALL restrict every claim about VyomQuant rendered in a page, draft or Product payload to
   statements present in Product_Facts.
10. THE Growth_OS SHALL exclude profit claims, return claims and win-rate claims from every page, draft,
    log record and Product payload.
11. WHEN a signed-in user whose Role_Rank is below the rank of `editor` requests an Approval_Step handler,
    THE Growth_OS SHALL respond with HTTP 403.
12. THE Growth_OS SHALL write an Audit_Log row for every approval decision, recording the acting user
    identifier and the draft identifier.

---

### Requirement 8: Secret handling

**User Story:** As the owner, I want product credentials to stay in the environment and out of pages, logs
and the repository, so that adding nineteen integrations does not multiply the leak surface.

#### Acceptance Criteria

1. THE Growth_OS SHALL read every Product base URL and every Service_Account credential from a process
   environment variable.
2. THE Growth_OS SHALL render readiness pages, product pages and error responses without any
   Secret_Variable value and without any configured base URL value.
3. IF a probe or a Product_Action fails, THEN THE Growth_OS SHALL include in the response only the exception
   type name, the Product HTTP status, and the names of configuration variables to check.
4. THE Growth_OS SHALL write log records without any Secret_Variable value and without the values of the
   `Authorization`, `api_access_token` and `X-N8N-API-KEY` request headers.
5. THE Repository SHALL list every configuration variable name added by this feature in `.env.example` with
   an empty or clearly marked placeholder value.
6. THE Repository SHALL exclude `.env` from version control.
7. WHERE a deployment reads configuration from AWS SSM Parameter Store, THE Repository documentation SHALL
   name every required parameter path and SHALL mark every credential parameter as type `SecureString`.
8. THE Repository documentation SHALL describe setting SSM parameter values without printing any stored
   value back to a terminal or a chat transcript.

---

### Requirement 9: Graceful degradation

**User Story:** As a team member, I want Growth OS to stay usable when products are down or unconfigured,
so that one broken integration does not block the day's work.

#### Acceptance Criteria

1. WHILE a Registry_Entry's Readiness_State holds any value other than `connected`, THE Sidebar_Renderer
   SHALL render that entry with the current Readiness_State label and SHALL keep every other rendered entry
   usable.
2. IF a Tier_Native product page cannot obtain data, THEN THE Growth_OS SHALL render the page shell, the
   failure reason in plain language, and the names of the configuration variables to check.
3. IF a Product is unreachable, THEN THE Growth_OS SHALL respond to that Product's page request within
   12 seconds.
4. WHILE every Registry_Entry's Readiness_State is `not_configured`, THE Growth_OS SHALL serve `/admin`,
   `/approvals`, `/admin/studio`, `/admin/manual`, `/admin/affiliates`, `/admin/launch` and `/admin/team`
   with HTTP 200 for a user holding sufficient role.
5. THE Growth_OS SHALL state on the readiness page that Growth_OS governs only sends initiated inside
   Growth_OS, and that a person signed in directly to a Product's own UI can send messages without the
   Compliance_Gate and without the Approval_Step.
6. WHERE a Registry_Entry describes a Product that can deliver messages to people, THE Growth_OS SHALL
   render that caution beside the entry's hand-off control.
7. WHEN a Registry_Entry's Readiness_State changes from `connected` to any other value, THE Growth_OS SHALL
   write an Audit_Log row recording the Registry_Key, the previous Readiness_State and the new
   Readiness_State.
8. IF the Product_Registry fails validation at startup, THEN THE Growth_OS SHALL fail startup rather than
   serve a partially rendered sidebar.

---

### Requirement 10: Repository hygiene and committability

**User Story:** As a developer, I want a repository I can clone, commit and test, so that eighteen vendored
product trees do not make version control unusable.

#### Acceptance Criteria

1. THE Repository SHALL exclude every Vendored_Tree from version control through `.gitignore` entries that
   name each of the eighteen directories.
2. THE Repository SHALL exclude `.env`, `.venv`, `node_modules`, `__pycache__`, `.pytest_cache` and
   `backups/` from version control.
3. THE `.gitignore` file SHALL list each ignore pattern exactly once.
4. THE Repository SHALL contain zero files whose name ends in `.bak`, replacing the 13 present today: 4 at
   the Repository root, 2 under `tests/` and 7 under `growth_api/app/`.
5. THE Repository SHALL keep exactly one copy of the Growth_OS source tree, rooted at `growth_api/`.
6. THE Product_Registry SHALL record a pinned version or commit reference for every Registry_Entry, so that
   an excluded Vendored_Tree stays reproducible.
7. THE Repository SHALL document in `README.md` how to obtain each Product at the pinned version recorded in
   the Product_Registry.
8. WHEN `git status --porcelain` runs on a clean checkout of the Repository, THE Repository SHALL report no
   untracked path inside a Vendored_Tree and no untracked path inside `.venv` or `node_modules`.
9. WHERE this feature adds a database table, column or view, THE Repository SHALL add the definition in a new
   Migration_File numbered 005 or higher and SHALL leave Migration_Files 001 through 004 byte-identical.
10. WHEN a Migration_File added by this feature is applied twice in sequence against the same database, THE
    Migration_File SHALL complete successfully both times and SHALL leave the same schema.
11. WHEN the test suite runs with the command recorded in `.kiro/steering/growth-os.md`, THE Repository SHALL
    report zero failures.
12. WHERE this feature changes money logic in `growth_api/app/affiliates.py` or
    `growth_api/app/referrals.py`, THE Repository SHALL add tests under `tests/` covering the change
    including refunds and duplicate payments.

---

### Requirement 11: Deployment and resource boundary

**User Story:** As the operator, I want the deployment boundary stated explicitly, so that nobody tries to
run eighteen products on one small instance and then blames the integration.

#### Acceptance Criteria

1. THE `docker-compose.yml` file SHALL declare exactly the services `postgres`, `growth-api`, `n8n`, `caddy`
   and `backup`.
2. THE Growth_OS SHALL reach every Product over an HTTP or HTTPS origin supplied by an environment variable.
3. THE Repository documentation SHALL state that the Repository configures and connects Products and does
   not install Products.
4. THE Repository documentation SHALL record, for PostHog, Sentry, Temporal, Metabase and Windmill, the
   minimum memory each Product's own published documentation requires, and SHALL state that each of those
   five Products needs a separately sized host.
5. WHERE a Product is not deployed, THE Product_Registry SHALL keep that Registry_Entry present and THE
   Readiness_Prober SHALL report `not_configured` for that Registry_Key.
6. WHEN the `growth-api` service starts, THE Growth_OS SHALL apply pending Migration_Files in filename order
   under the existing advisory lock before serving requests.
7. THE Repository SHALL apply schema changes through `growth_api/app/migrate.py` at startup rather than
   through PostgreSQL container entrypoint initialisation scripts.
8. WHEN `/health` is requested, THE Growth_OS SHALL respond with HTTP 200 without issuing a Product probe.

---

### Requirement 12: Observability and audit

**User Story:** As the owner, I want one place that shows who did what and which products are healthy, so
that I can answer questions about the platform without reading container logs.

#### Acceptance Criteria

1. WHEN a user signs in, signs out, approves a draft, rejects a draft, changes a team member's role, or runs
   a Product write action, THE Growth_OS SHALL write an Audit_Log row.
2. THE Audit_Log row SHALL record the acting user identifier, the action name, the target, a detail string
   and a timestamp.
3. THE Growth_OS SHALL serve `/admin/activity` to users whose Role_Rank is greater than or equal to the rank
   of `admin`.
4. THE Growth_OS SHALL render an aggregate readiness summary stating the count of Registry_Entry records
   that are configured and the count whose Readiness_State is `connected`, out of the total count of
   Tier_Native and Tier_Linked entries.
5. THE Growth_OS SHALL write one log record per probe, recording the Registry_Key, the resulting
   Readiness_State, the Product HTTP status and the probe duration in milliseconds.
6. IF a Product write action fails, THEN THE Growth_OS SHALL write an Audit_Log row recording the provider,
   the action name and the failure status code.
7. THE Growth_OS SHALL render the age in seconds of every Readiness_State value shown in a page.

---

### Requirement 13: Onboarding the next product

**User Story:** As a developer, I want adding the next product to be a registry edit plus configuration, so
that the remaining twelve products do not each require UI surgery.

#### Acceptance Criteria

1. WHEN a developer adds one Registry_Entry holding the field set that the declared Integration_Tier
   requires, THE Growth_OS SHALL render that Product in the sidebar without further edits to
   `growth_api/app/ui.py`.
2. WHEN Growth_OS starts, THE Growth_OS SHALL validate every Registry_Entry against the field set its
   declared Integration_Tier requires.
3. IF validation of a Registry_Entry fails at startup, THEN THE Growth_OS SHALL fail startup with a message
   naming the Registry_Key and the failing field name.
4. THE Repository SHALL document the onboarding steps for one Product: the Registry_Entry fields, the
   environment variable names to add to `.env.example`, the default probe path, the Product_Action_Catalog
   entries, and the tests to add.
5. WHERE a newly added Registry_Entry duplicates the capability of an existing Registry_Entry, THE
   Registry_Entry SHALL record the matching Overlap_Group value.
6. THE Product_Registry SHALL record no winner for the `error_tracking`, `orchestration`, `analytics_bi` and
   `messaging` Overlap_Group values in this feature.
7. WHEN a developer promotes a Registry_Entry from Tier_Declared to Tier_Linked or Tier_Native, THE
   Growth_OS SHALL require the target tier's full field set before startup succeeds.
8. THE Repository SHALL include a registry validation test that fails when a Registry_Entry violates the
   field set its declared Integration_Tier requires.

---

## Correctness Properties

Each property below is written to be executable as a property-based test. The strategy column names the
generated inputs. Properties P1 through P8 and P10 through P13 run against the in-process registry, the
sidebar renderer, the compliance gate and a stubbed HTTP transport, so no property test issues a real
network call. Items listed under "Example-based instead" are deliberately excluded from property testing.

### P1 — Sidebar entries are a subset of what the role permits (invariant)

**Generate:** a valid Product_Registry, a role drawn from `{viewer, editor, admin, owner}`, a request path.
**Assert:** for every entry in the rendered sidebar, `Role_Rank[role] >= Role_Rank[entry.min_role]`.
**Covers:** Requirement 2 criteria 3, 5, 6; Requirement 5 criterion 3.

### P2 — No navigation regression against Legacy_Nav (invariant)

**Generate:** a role drawn from `{viewer, editor, admin, owner}`, a valid Product_Registry.
**Assert:** `legacy_hrefs_for(role) ⊆ rendered_hrefs_for(role)` and every shared href keeps its Legacy_Nav
label. Concretely, the rendered entry count is at least 2 for `viewer`, 6 for `editor`, 7 for `admin` and 8
for `owner`.
**Covers:** Requirement 2 criteria 4, 5, 6.

### P3 — Registry to route consistency (metamorphic)

**Generate:** a valid Product_Registry, a role, a signed-in session for that role.
**Assert:** every rendered href resolves to a route present in the application route table, and requesting
it returns a status in `{200, 303}` and never 404; and for every Tier_Native route, a session whose
Role_Rank is below the recorded minimum receives 403 while an unauthenticated GET receives 303.
**Covers:** Requirement 2 criterion 1; Requirement 3 criteria 3, 5, 7; Requirement 5 criteria 8, 9, 10.

### P4 — Registry keys are unique and every entry satisfies its tier's field set (invariant)

**Generate:** lists of Registry_Entry records, including entries with missing fields and duplicate keys.
**Assert:** `validate(registry)` succeeds if and only if all keys are distinct and every entry holds the
exact field set its declared Integration_Tier requires; on failure the raised message contains the offending
Registry_Key and field name.
**Covers:** Requirement 1 criteria 2 through 9; Requirement 13 criteria 2, 3, 7, 8.

### P5 — No outbound send bypasses the compliance gate (invariant)

**Generate:** message bodies built from a vocabulary that mixes safe phrases with phrases matching every
`BLOCK_PATTERNS` and `WARN_PATTERNS` rule, plus a channel drawn from the known channel set and a draft kind.
**Assert:** for every generated input, the persisted draft status is `rejected` whenever
`compliance.check()` reports a blocking finding; no draft reaches status `approved`, `auto_approved` or
`sent` while its stored body produces a blocking finding; and every persisted body for a Public_Channel
content draft contains the ASCI disclaimer text.
**Covers:** Requirement 7 criteria 1 through 8.

### P6 — Readiness is never `connected` without a successful authenticated probe (invariant)

**Generate:** a connector configuration (base URL string, probe path string, credential presence flag) and a
stubbed transport outcome drawn from `{2xx, 401, 403, 404, other 4xx, 5xx, timeout, transport error,
unexpected exception}`.
**Assert:** the reported Readiness_State equals `connected` if and only if the configuration is valid, the
credential is present, and the stubbed status is in 200 to 299; and the reported state is always one of the
eight Readiness_State values.
**Covers:** Requirement 4 criteria 1 through 10.

### P7 — Secrets and configured base URLs never reach rendered output (invariant)

**Generate:** random high-entropy credential values and random base URL hosts bound to the connector
environment variables, then render the readiness page, every Tier_Native product page, each error response,
and capture the log output.
**Assert:** no rendered body, error detail or log record contains any generated credential value or any
generated base URL host.
**Covers:** Requirement 8 criteria 2, 3, 4; Requirement 3 criterion 8.

### P8 — Readiness staleness is bounded and the sidebar makes no network call (invariant)

**Generate:** a sequence of page requests with generated inter-arrival gaps and a controlled clock.
**Assert:** the stubbed transport records at most one probe per Registry_Key per 60-second window except
when an explicit `Test connection` refresh occurs; every served Readiness_State reports an age below 60
seconds or triggers exactly one refresh; and the sidebar render path records zero transport calls.
**Covers:** Requirement 4 criteria 12, 13, 14; Requirement 2 criterion 9.

### P9 — New migrations are idempotent (round trip)

**Generate:** a repeat count from 1 to 3 and a shuffled application order of the Migration_Files numbered
005 and higher.
**Assert:** applying the Migration_Files that many times leaves an identical schema snapshot (tables,
columns, types, indexes, views) and reports no error; and Migration_Files 001 through 004 hash to their
committed values.
**Covers:** Requirement 10 criteria 9, 10; Requirement 11 criterion 6.

### P10 — Label escaping round trip (round trip)

**Generate:** registry labels, group names and backlog reasons containing `<`, `>`, `&`, `"`, `'` and
non-ASCII characters.
**Assert:** parsing the rendered sidebar HTML and reading the entry's text content returns the original
label string unchanged, and the raw response body contains no unescaped generated metacharacter.
**Covers:** Requirement 2 criterion 12.

### P11 — Action payload validation rejects everything outside the allow-list (error conditions)

**Generate:** a Product_Action pair drawn from the Product_Action_Catalog plus a payload built from the
action's allowed fields with zero or more extra keys, wrong types, and empty required values.
**Assert:** the Action_Runner returns 422 whenever an extra key is present or a required field is missing or
empty, returns 404 for a pair absent from the catalog, returns 422 for a payload submitted to a read-only
action, and returns 424 when a required Service_Account variable is empty.
**Covers:** Requirement 6 criteria 2, 3, 4, 5, 12.

### P12 — Postmill creation always produces a draft (invariant)

**Generate:** Postmill post payloads with every status value, including `published`, `live` and absent.
**Assert:** the payload the Action_Runner serialises always carries `status == "draft"`.
**Covers:** Requirement 6 criterion 6.

### P13 — Sidebar rendering is order-independent and idempotent (confluence and idempotence)

**Generate:** permutations of the Registry_Entry list and a role.
**Assert:** the rendered set of `(group, label, href)` triples is identical across permutations, the entries
within each Sidebar_Group appear in a deterministic order independent of registry input order, and rendering
the same request twice produces byte-identical HTML.
**Covers:** Requirement 2 criteria 1, 2.

### Example-based instead of property-based

The following acceptance criteria are verified with 1 to 3 representative examples, because the behaviour
does not vary meaningfully with generated input, or because the subject under test is a third-party service
rather than Growth_OS code:

- Real authenticated probes against a running Product instance (Requirement 4) — integration test, one
  example per configured Product.
- The `docker-compose.yml` service list (Requirement 11 criterion 1) — single assertion on the parsed file.
- `.gitignore` contents, absence of `.bak` files, absence of a nested duplicate source tree, and the
  `git status --porcelain` check (Requirement 10 criteria 1 through 5, 8) — single repository-state test.
- Documentation presence checks for `README.md` and `.env.example` (Requirements 8, 11, 13) — single
  assertion per required string.
- `/health` returning 200 without a probe (Requirement 11 criterion 8) — smoke test.
- Audit_Log row creation for sign-in, sign-out and role change (Requirement 12 criterion 1) — one example
  per action, since the row shape does not vary with input.
