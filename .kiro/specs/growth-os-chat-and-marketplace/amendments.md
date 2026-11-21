# Requirement amendments carried by the implementation

`design.md` found contradictions inside `requirements.md`. They are resolved in the
implementation rather than by editing `requirements.md`, so that a 30-requirement document is not
churned for three lines and so that each choice stays visible and reversible. This file is the
authoritative record of those resolutions. Task 1 of `tasks.md` carries three of them, one per
sub-task, and each writes its own section here.

A reader who finds the code disagreeing with `requirements.md` on one of these points is meant to
find the reason here. Every section names the requirement amended, the contradiction, the exact
amended text, the code sites that carry it, and what reversing it costs.

Sections present: Amendment 1 (task 1.1), Amendment 2 (task 1.2), Amendment 3 (task 1.3). All three
are recorded; task 1 is complete.

---

## Amendment 1 — a twelfth Decision_Kind, `reopened`

| | |
| --- | --- |
| Amends | **R20.11** and the **Decision_Kind** glossary entry (`requirements.md`, "Marketplace terms") |
| Also bears on | R22.1, R19.5, R19.6, R22.5 |
| Recorded by | task 1.1 |
| Status | Applied in the implementation. `requirements.md` is deliberately unchanged. |

### The contradiction

Three parts of the contract cannot all hold as written:

- **R20.11** requires that a Listing_Creator may reopen a `rejected` Listing, moving the
  Listing_Status to `draft`.
- **R22.1** requires exactly one Review_Decision record for **every** Listing_Status change,
  recording a Decision_Kind among other fields.
- The **Decision_Kind** glossary entry closes the set at eleven values: `submitted`,
  `changes_requested`, `resubmitted`, `approved`, `rejected`, `approval_revoked`, `published`,
  `suspended`, `restored`, `archived`, `creator_reassigned`.

The `rejected → draft` transition therefore owes a decision row that has no honest kind to carry.
R20.11 is also the only status-changing criterion in Requirement 20 that does not name its own
Decision_Kind, which is where the gap hid: criteria 1, 6, 7, 8, 10 and 12 each name theirs.

### Why no existing value fits

- `approval_revoked` would assert that an approval was withdrawn. A `rejected` Listing was never
  approved, so the row would record an event that did not happen, in the one table the contract
  exposes as read-only and retains for the lifetime of the Listing (R22.3, R22.4). A false audit
  trail is worse than a missing feature.
- `resubmitted` is the kind R19.5 counts to derive the resubmission count, which R19.6 renders
  next to the status label. Reusing it for a reopen would inflate a number shown to reviewers.
- Appending no row at all would break R22.1 for this one transition, and with it Property 17's
  claim that the decision chain replays the status history from `from_status`/`to_status` alone.

### The amendment

A twelfth Decision_Kind, `reopened`, meaning "the creator reopened a rejected listing for
further work". Both edits are one line each, and are recorded here rather than made in
`requirements.md`. The text below is what `requirements.md` would read if the amendment is folded
in later.

**Glossary entry, as written (eleven values):**

> - **Decision_Kind**: Exactly one of `submitted`, `changes_requested`, `resubmitted`, `approved`,
>   `rejected`, `approval_revoked`, `published`, `suspended`, `restored`, `archived`,
>   `creator_reassigned`.

**Glossary entry, as amended (twelve values, `reopened` inserted after `approval_revoked`):**

> - **Decision_Kind**: Exactly one of `submitted`, `changes_requested`, `resubmitted`, `approved`,
>   `rejected`, `approval_revoked`, `reopened`, `published`, `suspended`, `restored`, `archived`,
>   `creator_reassigned`.

**R20.11, as written:**

> 11. WHEN a Listing_Creator reopens a Listing whose Listing_Status is `rejected`, THE
>     Marketplace_Service SHALL set the Listing_Status to `draft` and SHALL retain every existing
>     Review_Decision for that Listing.

**R20.11, as amended (the kind is named, as every neighbouring criterion names its own):**

> 11. WHEN a Listing_Creator reopens a Listing whose Listing_Status is `rejected`, THE
>     Marketplace_Service SHALL set the Listing_Status to `draft`, SHALL append a Review_Decision
>     of Decision_Kind `reopened`, and SHALL retain every existing Review_Decision for that
>     Listing.

The insertion position is not cosmetic: the glossary, the CHECK constraint and the
`DECISION_KINDS` tuple list the twelve values in the same order, so the three can be diffed
against each other by eye.

### Code sites that carry it

Named here so neither file is missed, since the amendment is worthless if only one of them holds
the value. Neither is written by task 1.1.

| Site | File | Written by | Must contain |
| --- | --- | --- | --- |
| The `listing_decisions.kind` CHECK constraint | `growth_api/app/sql/017_marketplace.sql` | task 13.1 | twelve literals, `'reopened'` between `'approval_revoked'` and `'published'` (`design.md`, the `listing_decisions` DDL) |
| The `DECISION_KINDS` tuple | `growth_api/app/marketplace.py` | task 14.1 | the same twelve values in the same order (`design.md`, the marketplace constants block) |
| The `reopen` row of `ACTIONS` | `growth_api/app/marketplace.py` | task 14.1 | `"reopen": Action("reopen", "Reopen", frozenset({"rejected"}), "draft", ACTOR_CREATOR, "reopened")` |

The CHECK constraint is what makes the amendment binding on every writer, including a future one
that bypasses `marketplace.perform`. The tuple is what makes it visible in Python. The `ACTIONS`
row is what makes the transition reachable at all, because `available_actions` derives the
rendered controls from `ACTIONS` (R20.13).

### Consequences checked

- **R22.1 holds** for the reopen transition: exactly one decision row, with a kind that describes
  what happened, `from_status` `rejected` and `to_status` `draft`.
- **R19.5 and R19.6 are unchanged.** A `reopened` row is not a `resubmitted` row, so the
  resubmission count and the label rendered beside `pending_review` do not move when a creator
  reopens a rejected listing.
- **R22.5 renders the new value** in the decision history on the review screen and on the
  creator's own listing screen, alongside the eleven existing kinds.
- **No existing value changes meaning**, so no other requirement text is affected. Every
  criterion that names a specific kind, including R20.1, R20.6 to R20.8, R20.10, R20.12, R21.7,
  R22.7, R24.1, R26.5 and R27.1, is untouched.

### If the amendment is refused

The reversal is recorded so that refusing it is a decision with a known cost rather than a
rewrite:

1. Remove the `"reopen"` entry from `ACTIONS`. The control then disappears from every listing
   screen without further edits, because the rendered set is derived from that table. `archive`
   becomes the only action a creator holds from `rejected`, so a rejected listing is terminal for
   its creator in practice.
2. Remove `'reopened'` from `DECISION_KINDS` and from the `listing_decisions.kind` CHECK
   constraint. Before `017_marketplace.sql` has been applied anywhere, editing that file is
   enough. After it has been applied, dropping the value needs a later migration that drops and
   re-adds the constraint, because `CREATE TABLE IF NOT EXISTS` never revisits an existing table.
3. Record **R20.11 as not implemented**, in this section and in the Phase 6 row of the
   implementation status table in `docs/growth-os-expansion.md`.

What the reversal must not do is keep the transition and mislabel its decision row. R20.11
unimplemented and recorded is honest; R20.11 implemented as `approval_revoked` or `resubmitted`
is a corrupt audit trail or a wrong count, and neither is visible to the reader of a listing
screen.

---

## Amendment 2 — R8.12 narrowed by four types, so R8.8's video element can play

| | |
| --- | --- |
| Amends | **R8.12** (narrowed) and **Requirement 8** (one criterion added, numbered 13) |
| Also bears on | R8.6, R8.7, R8.8, R8.9, R8.10, R8.11, R14.10 |
| Recorded by | task 1.2 |
| Status | Applied in the implementation. `requirements.md` is deliberately unchanged. |

### The contradiction

- **R8.8** requires that an Attachment whose stored MIME type is `video/mp4`, `video/quicktime`,
  `video/webm` or `video/x-m4v` renders an HTML video element whose source is the authenticated
  Attachment route.
- **R8.12** requires a `Content-Disposition: attachment` response header on every Attachment whose
  stored MIME type is outside the four image types of R8.7. The four video types of R8.8 are
  outside that set, so the header is required on exactly the responses R8.8's element loads.
- A browser will not play a media element whose response carries an attachment disposition.
  Chromium and Firefox treat that response as a download.

This is not the same shape of contradiction as Amendment 1. Nothing here is unsatisfiable: the
element renders, so R8.8 is met as written; the header is sent, so R8.12 is met; and the control is
still dead. The conflict is between the letter of R8.12 and the purpose of R8.8, which is the
harder kind to notice, because a conformance check against the criteria passes.

The premise is one observable browser behaviour rather than a reading of a specification, so it is
worth re-checking rather than trusting this file: serve one `.mp4` with the header and one without
from the same route, load each in a `<video controls>` element, and press play. If a current
browser plays the response that carries the header, this amendment has no reason to exist and
should be reversed through step 1 of the refusal procedure at the end of this section.

### Why following R8.12 as written does not work

Four ways out were available. Three are worse than the amendment, and recording why is the point of
this section.

1. **Render the element anyway and state the limitation on the page**, which is what `design.md`
   currently plans (its paragraph 2, superseded by this section). R8.8 is then satisfied in letter
   only: a member sees a player that downloads a file when pressed. Elsewhere this spec treats that
   defect as a bug worth a property test. Property 3 asserts that no control is rendered for an
   action the handler would refuse (task 8.6). A player that cannot play is the same defect on a
   different surface, and a caveat printed beside it does not make the control work.
2. **Drop the video element and serve videos through R8.9's download control.** Honest, and it
   leaves R8.8 unimplemented. It buys no security: R8.9's control points at the same route, which
   serves the same attacker-supplied bytes from the same origin under the same headers. The
   reachable surface is identical, so this is a feature given up for nothing.
3. **Serve video from a second origin, or from storage directly through a signed URL.** This is the
   real remedy for untrusted bytes on our own origin, and it is out of scope here. Growth OS has
   one origin behind Caddy; R8.10 requires the membership and Session_Org checks to be re-made *at
   request time*, which a public pre-signed URL cannot do; and R14.10 requires every key to be
   derived through the Attachment_Store, which a direct storage presign routes around.
4. **Fetch the bytes in script and play from a blob URL.** This keeps the header and still plays.
   It also loads whole videos into memory and gives up range requests, and therefore seeking. And
   it makes the inline `<script>` of task 8.5, deliberately a poll loop and nothing else,
   load-bearing for content rendering, which breaks the no-script path R30.3 requires.

### The amendment

Two edits. The first narrows R8.12 by four types. The second adds the criterion that carries the
two controls the narrowing relies on, because `requirements.md` does not currently require either
of them anywhere. The text below is what `requirements.md` would read if the amendment is folded
in later, and is quoted at the file's own indentation so it can be pasted verbatim.

**R8.12, as written:**

> 12. THE Chat_Service SHALL serve every Attachment whose stored MIME type is outside the four image
>     types named in criterion 7 with a `Content-Disposition: attachment` response header.

**R8.12, as amended (the exemption set gains the four video types of criterion 8):**

> 12. THE Chat_Service SHALL serve every Attachment whose stored MIME type is outside the four image
>     types named in criterion 7 and the four video types named in criterion 8 with a
>     `Content-Disposition: attachment` response header.

**Criterion 13, as written:** absent. Requirement 8 ends at criterion 12.

**Criterion 13, as amended (new, appended after criterion 12):**

> 13. THE Chat_Service SHALL serve every Attachment with a `Content-Type` response header equal to
>     that Attachment's stored MIME type, SHALL take that value from the Attachment_Store
>     allow-list and never from the request, and SHALL serve every Attachment with an
>     `X-Content-Type-Options: nosniff` response header.

#### Why the second edit is not optional

What R8.12 exists for is written down twice in this repository, in the two routes that already do
it: the stored MIME type comes from our own allow-list, but an uploaded file is still
attacker-controlled content served from our origin, and forcing a download rather than inline
rendering is what keeps it from executing in an admin's session
(`growth_api/app/tasks.py` `download_attachment`, `growth_api/app/media.py` `_stream`).

The exposure that sentence names is script execution in our origin, and the narrowing is safe
against it for four reasons, each checkable in the tree rather than asserted here:

1. **The served type is ours, not the requester's.** `storage.check_type` resolves the MIME type
   from `ALLOWED_TYPES` keyed on the extension and corroborates it against the file signature
   (`_MAGIC`, `_MAGIC_AT_4`); R8.6 records that resolved value; the route serves the recorded
   value. No request parameter reaches the header.
2. **No script-executable type can be stored at all.** `storage.ALLOWED_TYPES` contains no
   `text/html`, no `image/svg+xml`, no `application/xhtml+xml` and no `application/xml`. The file
   that would execute is refused at upload by R8.2, so the disposition header is the second line of
   defence here, never the first.
3. **`nosniff` forbids re-interpretation.** A response typed `video/mp4` may not be treated as
   anything else on the strength of its bytes.
4. **None of the four video types executes script.** A malformed file of those types reaches the
   platform media decoder, which is the same surface the inline preview of R8.7 already hands
   images to under R8.12's existing exemption. The amendment admits no class of exposure that
   exemption did not already admit; it applies the same logic to the four types the next criterion
   requires to be playable.

Reasons 2 and 4 need no amendment to hold. Reason 2 is already contractual, through R8.2 and the
Attachment_Store glossary entry, and reason 4 is a fact about browsers rather than a promise
anybody makes. **Reasons 1 and 3 are required nowhere in `requirements.md`**: R8.6 requires the
stored MIME type to be *recorded*, not to be the type *served*, and no criterion in the document
mentions `X-Content-Type-Options`. Narrowing R8.12 on its own would therefore remove a stated
control and replace it with two that live only in design prose, leaving a conforming implementation
free to serve a video attachment with a request-echoed `Content-Type` and no `nosniff`. Criterion
13 moves both into the contract, where they bind the next person to touch the route whether or not
they read this file.

### Code sites that carry it

| Site | File | Written by | Must contain |
| --- | --- | --- | --- |
| The attachment route `GET /admin/chat/{id}/attachment/{aid}` | `growth_api/app/chat.py` | **task 8.3** | the disposition decided from the stored MIME type — sent for every type outside the eight, omitted for the eight — plus `Content-Type` from the stored value and `X-Content-Type-Options: nosniff` on every response, unconditionally |
| The two MIME-type sets | `growth_api/app/chat.py` | task 8.3 | one declaration of R8.7's four image types and R8.8's four video types, read by both the route and the renderer, so the set that gets a player and the set that is served playably cannot drift apart |
| The attachment renderer | `growth_api/app/chat.py` | task 8.5 | the video element for the four video types, and **not** the "downloads rather than plays" caveat `design.md` asks for while the amendment is pending |

**Task 8.3 is the downstream carrier**, and the task list already records it as the site where this
amendment is applied. Nothing in task 1.2 writes code; this section is the whole of task 1.2.

The route is where the amendment becomes real, because it is the only place the disposition is
decided. The shared MIME sets are what stop the two halves of R8.8 from disagreeing: a type that
renders a player but is served with the header is the original bug, reintroduced by a copy-paste.
The renderer row is a deletion, not an addition: once the element plays, the caveat is false.

No property in the design covers response headers. Property 4 (task 8.7) walks the attachment path,
but it asserts *who* may reach the route, not *what* the route sends. The eight-exempt split and the
two unconditional headers are therefore example-test assertions in `tests/test_chat.py`, written
with task 8.3.

### Consequences checked

- **R8.7 is unchanged.** The four image types were already exempt; the inline preview and the
  480-pixel cap are untouched.
- **R8.8 becomes implementable in substance**, with one honest limit: the amendment removes the
  response header as a cause of failure, and promises nothing about decoding. `video/mp4` and
  `video/webm` play in current Chromium and Firefox; `video/quicktime` and `video/x-m4v` depend on
  the codecs inside the container and on the platform's decoders, so a `.mov` may still refuse to
  play. R8.8 requires the element, not a successful decode of all four.
- **R8.9 is unchanged in population and in behaviour.** "Every other Attachment" already meant
  outside criteria 7 and 8, so no attachment moves between R8.9 and R8.8, and every type R8.9
  covers still carries the disposition header. This includes the three audio types in
  `ALLOWED_TYPES` (`audio/mpeg`, `audio/mp4`, `audio/wav`): an `<audio>` element over them would be
  inert for the same reason R8.8's was, and the amendment deliberately does not widen to cover them,
  because no criterion asks for an audio player. If one is ever added, it needs this amendment
  extended rather than worked around.
- **R8.10 and R8.11 are unchanged.** The amendment changes one response header and nothing about
  who may reach the route. A video attachment is exactly as unreachable to a non-member, and to
  another organisation, after the amendment as before: the request-time membership and Session_Org
  re-check and the 404 `No such file.` are untouched.
- **R8.6 and R14.10 are unchanged**, and criterion 13 leans on both: the recorded MIME type is what
  gets served, and the derived key is still the only path to the bytes.
- **No other requirement mentions `Content-Disposition`.** Searching `requirements.md` for the
  header name matches criterion 12 and nothing else, so narrowing it affects no other criterion.
- **The two existing download routes are not touched.** `tasks.download_attachment` serves task
  evidence and `media._stream` serves media assets; no criterion asks either to render inline, and
  both keep the unconditional header. After this amendment the repository has exactly one route
  that omits the disposition for a named set of types, and exactly one place to look when asking
  why.

### If the amendment is refused

1. **Restore the single rule in the route** (task 8.3): send `Content-Disposition: attachment` for
   every stored MIME type outside R8.7's four image types. One condition, one line.
2. **Keep criterion 13's two controls regardless.** They cost nothing, both existing download
   routes already do both, and refusing the narrowing is not a reason to stop sending `nosniff` or
   to start trusting a request-supplied content type. This step is independent of step 1 and should
   survive any decision about step 1.
3. **Choose one of two honest outcomes for R8.8, and record which here and in the Phase 3 table,
   "group communication", of `docs/growth-os-expansion.md`:** either render the element with the
   limitation stated beside it, as `design.md` plans, and accept a control that downloads when
   pressed; or render videos through R8.9's download control and record **R8.8 as not
   implemented**. The second is the one that leaves no false affordance on the screen.

The combination that must not happen is the narrowing without criterion 13. That trades a control
the contract states for two controls it does not state, and it is the only outcome among these
that leaves the system weaker than it was before anybody noticed the contradiction.

---

## Amendment 3 — re-publishing after exhaustion is an operation on the job, not on the listing

| | |
| --- | --- |
| Amends | the operator path implied by **R26.4** — one clause added to R26.4, one criterion added to **Requirement 26** numbered 14, and the **Job_Queue** glossary entry extended to name the control criterion 14 leans on |
| Also bears on | R26.3, R26.8, R26.9, R19.7, R19.8, R23.8, R27.2 |
| Recorded by | task 1.3 |
| Status | Applied in the implementation. `requirements.md` is deliberately unchanged. |

### The contradiction

R26.4's key is correct and this amendment does not touch it. What is missing is the sentence
after it.

- **R26.4** requires the publication job to carry an idempotency key derived from the Listing
  identifier and the approved Content_Fingerprint. That key is what stops a retry creating a
  second listing on the Marketplace_Target.
- **`jobs.enqueue` returns the existing row for a known key and queues nothing**
  (`growth_api/app/jobs.py:111-146`). The insert is
  `ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING ... RETURNING`
  (line 134), which returns no row on a conflict, so line 141 re-reads the row that already holds
  the key and returns it. `uq_jobs_idempotency`, the partial unique index at
  `growth_api/app/sql/012_org_jobs_notifications.sql:117-118`, is what makes the conflict fire.
  The behaviour is not incidental: the docstring states it (lines 122-124), the migration comment
  states it ("the partial unique index below makes a second enqueue a no-op. This is what stops a
  retried publish from creating a second post"), and
  `tests/test_jobs_notify.py:57-64` asserts both halves — the same key returns the first row's
  `id`, and **the second call does not overwrite the payload**.
- **R26.8** retries a failed attempt up to `max_attempts`, default 5. **R26.9** then leaves the
  Listing_Status `approved`, derives the Publication_State `attempts_exhausted` and notifies every
  active user of rank at least 4.
- **R26.3** requires the publication control to be rendered while no implementation is registered.

So the control is rendered, is reachable by a reviewer, and queues nothing: `jobs.enqueue` hands
back the `failed` row, whose `attempts` is already at `max_attempts`, and even the payload of that
dead row is left as it was. R26.9 tells four-plus ranks that the push failed, and no criterion in
the document says what any of them does next.

This is a third shape of contradiction, and naming it matters because the remedy differs.
Amendment 1 resolved an unsatisfiable set of criteria. Amendment 2 resolved a criterion whose
letter defeated a neighbour's purpose. Here **nothing in `requirements.md` is wrong** — the
contract is silent, and the silence reads as an affordance that does not exist. The amendment
therefore adds text rather than narrowing any.

**One correction to how the gap has been described so far.** `design.md`'s "Three honest holes"
(lines 2484-2493) and task 19.2 both say the one path that produces a new key is a fresh approval.
That holds only when the content moved. The key is (Listing identifier, approved
Content_Fingerprint), so revoking an approval and re-approving byte-identical content recomputes
the **same** key and gets the same dead row back. The fingerprint is a SHA-256 over the
Reviewable_Field_Set in a declared field order, so "same content" is exact and reachable: a
reviewer who revokes, re-reads and re-approves without the creator editing anything lands here.
The Job_Queue retry is therefore not the preferred recovery for an exhausted job; for unchanged
content it is the **only** one.

### Why the existing wording does not work, and why the key is not cleared

Four ways out. The first is refused by R26.4 itself; the second is the precedent set elsewhere in
this repository and is the one worth arguing about.

1. **Mix an attempt counter into the key.** Refused, and R26.4 is the reason: a key that varies
   per attempt makes one approval transmittable more than once, which is the thing the key
   exists to prevent. Not reconsidered here.

2. **Clear the key, then re-enqueue** — what `publishing.retry_route`
   (`growth_api/app/publishing.py:1272`) does at lines 1290-1292:

   ```sql
   UPDATE jobs SET idempotency_key = NULL
    WHERE idempotency_key = %s AND status IN ('done','failed','cancelled')
   ```

   and then `jobs.enqueue("publish_target", ..., idempotency_key=f"publish:{target['id']}")` at
   line 1300. Two other modules do the same: `media.retry_variant`
   (`growth_api/app/media.py:877`, clear at 893-895) and `video.retry_stage`
   (`growth_api/app/video.py:1024`, clear at 1034-1036). Three modules facing the same
   `jobs.enqueue` behaviour, all solving it the same way, is a precedent, and consistency between
   modules that face the same problem is worth something. **The marketplace diverges anyway**, and
   the reason is not taste:

   | | the three precedents | the marketplace |
   | --- | --- | --- |
   | What the key names | a work item: `publish:{target_id}`, `media_variant:{variant_id}`, `video:{project_id}:{stage}` | an approval: the Listing identifier **and the approved Content_Fingerprint** (R26.4) |
   | Where the retry state lives | a domain status column the same handler resets — `social_platform_targets.status` → `approved` (publishing.py:1293-1295), `media_variants.status` → `planned`, `video_projects.status` → `queued` | nowhere. R19.7 forbids any column holding the Publication_State, and R26.9 requires the Listing_Status to stay `approved` |
   | What finds the in-progress attempt after the key is cleared | that status column | nothing, in exactly the two cases below |

   The decisive reason is the third row. `publication_state` derives `in_flight` from "a jobs row
   with this listing's idempotency key in ('queued', 'running')" and `attempts_exhausted` from
   "that jobs row is `failed`" (`design.md:1120-1133`). The key *is* the join. Two states become
   underivable without it, and they are not corner cases:

   - **`in_flight` before the first attempt.** A queued job has written no
     `listing_publications` row yet, so that table's `job_id` column
     (`design.md:1959-1981`, the column at 1969) cannot find it. Only the key can.
   - **`attempts_exhausted` when the handler never ran.** `jobs.reap`
     (`growth_api/app/jobs.py:225-242`) marks a row `failed` when `attempts >= max_attempts`
     without the handler running, which is the second of the design's own honest holes. Again no
     attempt row exists, and again only the key finds the job.

   Nulling the key therefore removes R26.9's required state from every screen in the cases it
   exists for, while `listing_publications` still holds the failed attempts — a listing that reads
   `not_attempted` with failures recorded against it, which is the kind of false display R19.7 and
   R19.8 are written to prevent. The three precedents are immune because each has a column to fall
   back on, and the marketplace deliberately has none.

   Two lesser reasons, recorded so the trade is complete. A `failed` attempt does not prove nothing
   reached the Marketplace_Target: a timeout after the remote create is indistinguishable from a
   transport failure, and `uq_listing_publications_external` only refuses a *second confirmation
   naming the same external identifier* — it cannot refuse a second create that returns a different
   one. Keeping the key keeps one durable record that this (listing, fingerprint) pair has been
   dispatched, which is also what a receiving API could dedupe on when it exists. And clearing the
   key needs a new marketplace route, a new audit action and a new rendered control, for a weaker
   guarantee than the control that already exists.

   **If consistency with the three precedents is later preferred over this divergence**, the price
   is known: `listing_publications.job_id` must be written on the enqueue rather than only by the
   handler, `publication_state` must find the owning job through that column instead of through the
   key, and task 19.4's Property 23 must be restated against it. That is a schema-writer change in
   task 13.1 and a derivation change in 19.3 — not a rewrite, but not free either, and it buys a
   second retry surface where one already works.

3. **Add a marketplace-local retry route that resets the jobs row.** It would reimplement
   `jobs.retry_job` (`growth_api/app/jobs.py:280-299`) one requirement at a time: the same
   `attempts = 0`, the same `WHERE id = %s AND status = 'failed'`, a second audit action beside
   `job_retried`, and a second place for the rule "only a failed job may be retried" to drift from.
   `jobs_page`'s own docstring already records that this surface "is shared by every module that
   enqueues work rather than reimplemented per module" (`growth_api/app/jobs.py:325-327`).

4. **Leave it unrecorded**, which is the status quo. The operator sees a rendered `Publish`
   control, presses it, gets a redirect and no new work, and nothing on the screen or in the
   contract explains why. R26.9's notification makes this worse rather than better: it tells the
   people with rank 4 and above that something needs attention, and points them at the one control
   that cannot provide it.

### The amendment

Three edits. The first makes R26.4's consequence explicit instead of leaving it to be derived from
`jobs.enqueue`. The second states the recovery path. The third names the Job_Queue capability the
second relies on, for the same reason Amendment 2 had to add criterion 13: criterion 14 would
otherwise lean on a control that `requirements.md` never claims exists. The text below is what
`requirements.md` would read if the amendment is folded in later, quoted at the file's own
indentation so it can be pasted verbatim.

**R26.4, as written:**

> 4. WHEN a Marketplace_Reviewer publishes a Listing whose Listing_Status is `approved`, THE
>    Marketplace_Service SHALL enqueue exactly one publication job through the Job_Queue carrying an
>    idempotency key derived from the Listing identifier and the approved Content_Fingerprint.

**R26.4, as amended (the consequence of the fixed key is stated, not implied):**

> 4. WHEN a Marketplace_Reviewer publishes a Listing whose Listing_Status is `approved`, THE
>    Marketplace_Service SHALL enqueue exactly one publication job through the Job_Queue carrying an
>    idempotency key derived from the Listing identifier and the approved Content_Fingerprint, and
>    SHALL queue no further work and change no existing job's payload WHEN that key is one the
>    Job_Queue already holds.

**Criterion 14, as written:** absent. Requirement 26 ends at criterion 13.

**Criterion 14, as amended (new, appended after criterion 13):**

> 14. WHILE the derived Publication_State of a Listing is `attempts_exhausted`, THE
>     Marketplace_Service SHALL render, in place of the publication control for that Listing, that
>     publication job's identifier together with text stating that a further publication request
>     for that Listing queues no work because the idempotency key is fixed at the Listing
>     identifier and the approved Content_Fingerprint, and that the retry is performed on the
>     Job_Queue operations screen; and WHERE an implementation is registered for the
>     Marketplace_Target and the acting user's Platform_Role rank is at least 4, SHALL render that
>     text as a link to that screen filtered to the publication job kind and the `failed` status.

**Job_Queue glossary entry, as written:**

> - **Job_Queue**: The existing durable queue in `growth_api/app/jobs.py`, ticked by `POST /jobs/run`
>   from the n8n schedule every 15 minutes, with exponential backoff, idempotency keys, lease
>   reaping and a per-job attempt limit (`jobs.max_attempts`, default 5).

**Job_Queue glossary entry, as amended (the operator control is named):**

> - **Job_Queue**: The existing durable queue in `growth_api/app/jobs.py`, ticked by `POST /jobs/run`
>   from the n8n schedule every 15 minutes, with exponential backoff, idempotency keys, lease
>   reaping and a per-job attempt limit (`jobs.max_attempts`, default 5). Its operations screen
>   lists every job with its attempt count and last error, and offers a manual retry of a `failed`
>   job that resets that job's attempt count to zero, returns it to `queued` with its payload and
>   its idempotency key unchanged, records an audit entry, and is restricted to a Platform_Role
>   rank of at least 4.

#### Why the third edit is not optional

Every clause of it is a fact about code that is already in the tree, and criterion 14 is only
honest if they hold. `retry_job` (`growth_api/app/jobs.py:280-299`) sets
`status = 'queued', attempts = 0, run_after = now()` under `WHERE id = %s AND status = 'failed'`
(lines 295-297), rejects a missing job with 404 and a non-`failed` job with 400 (lines 290-294),
writes `audit("job_retried", f"job #{job_id}", row["kind"])` (line 298), and carries
`dependencies=[Depends(require_admin)]` (line 280), which `auth.ROLE_RANK` places at 4. It touches
neither `payload` nor `idempotency_key`, which is exactly why the retried job transmits the same
approval under the same key rather than a new one. Without this edit, criterion 14 would point at
behaviour no requirement states, and a future change to `retry_job` — say, clearing the key for
consistency with `publishing.retry_route` — would silently break R26.4 with nothing to fail against
it.

Two details of the amendment deserve their reasons on the record, because both look like
hedging and neither is.

**Why the link is withheld below rank 4.** `/admin/jobs` and `POST /jobs/{id}/retry` both require
rank 4 (`growth_api/app/jobs.py:280`, `:321`), while `/admin/marketplace/{id}` is a viewer route
and R23.8 shows a creator their own listings with the derived state. A creator at rank 2 would
follow the link to a 403. Rendering the sentence and the job number without the link is the same
rule this spec applies everywhere else: no control that the handler would refuse. The audience that
keeps the link is precisely R26.9's notification audience, so the people told that the push failed
are the people who can act on it.

**Why the link is withheld while `PUBLICATION_INTERFACE` is empty.** Today the registry holds zero
implementations (R26.1), so `_dispatch_publication` raises, the job fails five times and lands in
`failed`. `attempts_exhausted` is therefore not an exceptional state on day one — it is the
*expected* end state of every `Publish` ever pressed, and a retry provably cannot succeed until the
registry is non-empty. While that is true, R26.3's text naming the missing write API is the
explanation that fits, and the job identifier is rendered so an administrator can still find the
row from the navigation. Offering a retry link in that window would invite five more pointless
attempts and read as though the failure were transient.

### Code sites that carry it

Nothing in task 1.3 writes code; this section is the whole of task 1.3. Both carriers are named by
the task list as the places the amendment is applied, and neither can hold it alone: the state is
inert without a renderer, and the renderer has nothing to render without the state.

| Site | File | Written by | Must contain |
| --- | --- | --- | --- |
| `publication_state` returning `attempts_exhausted` | `growth_api/app/marketplace.py` | **task 19.3** | the owning job found by this listing's idempotency key, `in_flight` for `('queued','running')` and `attempts_exhausted` for `failed`, with the Listing_Status left `approved` and no column anywhere holding the value (`design.md:1120-1133`) |
| The listing renderer's `attempts_exhausted` branch | `growth_api/app/marketplace.py` | **task 20.3** | the publication control replaced by the job identifier plus the sentence from criterion 14; the `/admin/jobs?kind=listing_publish&status=failed` link only at rank ≥ 4 and only while `PUBLICATION_INTERFACE` is non-empty; on every screen showing a listing, including the creator's own (R19.8, R23.8) |
| The publish enqueue's key | `growth_api/app/marketplace.py` | task 19.2 | a key recomputable at render time from the listing row and its most recent `approved` decision, so `publication_state` can find the job without storing a reference. `listing_publish:{listing_id}:{fingerprint}` is the shape; whatever shape is chosen, the renderer and the enqueue must derive it from one function and not from two format strings |
| `jobs.py` | `growth_api/app/jobs.py` | **nobody** | no change. `design.md` §11 declares the single edit to this file to be `_HANDLER_MODULES`, and the amendment is built so that stays true |

The last two rows are the ones a later reader is most likely to break. A key assembled separately
in the enqueue and in the renderer is the same copy-paste failure Amendment 2 guards against with
its shared MIME sets: the two drift, the lookup misses, and the listing quietly reports
`not_attempted` while a failed job sits on the operations page.

**The deep link is a filter, not an anchor.** `jobs_page` accepts `status` and `kind` and nothing
else (`growth_api/app/jobs.py:321-334`), and the rendered rows carry no per-row anchor
(`_row_actions`, lines 377-384), so no URL addresses one job. Adding an `id` filter was considered
and rejected: it is a second edit to `jobs.py` beyond the one `design.md` §11 permits, and it buys
nothing the filtered link plus the printed job number does not already give an administrator, who
lands on a page listing the failed publication jobs with a `Retry` button on each.

No property in the design covers this. Property 23 (task 19.4) asserts that the derived state is a
function of the attempt rows, the listing status and the owning job row, which covers
`attempts_exhausted` but says nothing about what is rendered for it. The rank gate, the empty-registry
gate and the link target are therefore example-test assertions in `tests/test_marketplace.py`,
written with task 20.3.

### Consequences checked

- **R26.4 is unchanged in substance.** The key still derives from the Listing identifier and the
  approved Content_Fingerprint, one approval is still transmitted at most once, and the added clause
  only writes down what `jobs.enqueue` already does.
- **R26.9 is unchanged.** The Listing_Status stays `approved`, the state is still derived, and the
  notification still goes to every active user of rank at least 4 — who are now exactly the users
  the amendment gives a working control to.
- **R26.3 keeps precedence while the registry is empty**, so no screen implies that a retry could
  succeed before the Marketplace_Target write API exists, and no listing shows a `Published` state.
- **R19.7 and R19.8 hold, and the amendment is why.** Refusing to clear the key is what keeps the
  owning job findable, so the state stays derivable from the attempt rows plus that job, and still
  no column holds it.
- **R27.2 is untouched but inherits the same mechanics.** A withdrawal job that exhausts its
  attempts leaves `withdrawal_unconfirmed`, and the same `/admin/jobs` path recovers it under kind
  `listing_withdraw`. The amendment deliberately does not extend criterion 14's rendering rule to
  that state, because R27.2 already fixes what a suspended listing renders
  (`Suspended, withdrawal unconfirmed`) and widening it here would amend a criterion nobody has
  found fault with.
- **R26.12 is not weakened.** The retry link names a job identifier, never a credential. The
  `last_error` text that `/admin/jobs` renders is the same text `jobs.fail` already truncates and
  stores (`growth_api/app/jobs.py:184-205`), whose docstring records that `safe.RedactingFilter`
  covers the log and not that column, which is why task 19.2 must keep credential values out of the
  raised message.
- **No existing requirement changes meaning.** R26.4 gains a clause, Requirement 26 gains a
  criterion, the Job_Queue glossary entry gains a sentence about code that already exists. Nothing
  renumbers: criterion 14 appends after 13, so every `R26.n` reference in `tasks.md` and `design.md`
  still resolves.
- **No existing module changes.** `jobs.py`, `publishing.py`, `media.py` and `video.py` are all
  untouched, so the three key-clearing retries keep working exactly as they do, and the divergence
  is one-directional: the marketplace declines to copy them, and asks nothing of them.

### If the amendment is refused

1. **Keep the third edit regardless.** The Job_Queue glossary sentence describes `retry_job` as it
   is already written; recording it costs nothing and it is what stops a later "consistency" change
   from clearing the idempotency key under R26.4's feet. This step is independent of the others.
2. **Choose one of two honest outcomes for the exhausted state, and record which here and in the
   Phase 6 row of the implementation status table in `docs/growth-os-expansion.md`:**
   - *Render the state and no recovery path.* `publication_state` still returns
     `attempts_exhausted` (R26.9 requires it), the renderer shows it with R26.3's text, and the
     screen says plainly that recovery is an operations task. Honest, and it leaves the operator to
     find `/admin/jobs` unaided.
   - *Adopt the `publishing.retry_route` precedent instead.* Then pay its price in full, in this
     order and not partially: write `listing_publications.job_id` on the enqueue (task 13.1 DDL and
     task 19.2), re-derive `publication_state` from that column rather than the key (task 19.3),
     restate Property 23 against the new derivation (task 19.4), and add the marketplace retry
     route that clears the key, resets nothing on the listing and writes its own audit action
     (task 20.1, beside the single action route). Record in this section that a cleared key means
     a second create at the Marketplace_Target is guarded only by
     `uq_listing_publications_external`, which cannot refuse a create that returns a different
     external identifier.
3. **Do not remove the `Publish` control's refusal.** Whatever is decided about the rendering, a
   publish request against a consumed key must keep returning the existing job rather than
   appearing to queue work. That behaviour is `jobs.enqueue`'s, not the marketplace's, and the one
   outcome that must not happen is a marketplace-local workaround that varies the key per attempt
   to make the button feel responsive. That trades a false affordance for a duplicated listing on
   the SaaS, which is the one failure in this requirement that is not reversible from Growth OS.
