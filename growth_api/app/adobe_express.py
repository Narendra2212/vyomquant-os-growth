"""Adobe Express provider adapter: integration state, public SDK configuration, brand kit.

The boundary module for one external product, in the shape `veo.py` and `vizard.py` establish:
no database handle, no FastAPI dependency, no HTML. `creative.py` owns the rows and the pages.

WHY THIS MODULE IS MOSTLY A STATE MACHINE AND NOT MOSTLY AN SDK CLIENT.

The Adobe Express Embed SDK needs credentials from the Adobe Developer Console, and a new
integration needs Adobe's business approval before it may be used in production. Neither of
those is something this repository can grant itself, and at the time of writing neither has been
granted for this deployment.

That makes the honest primary object the *state*, not the capability. A module that shipped an
SDK client and a disabled button would be claiming an integration exists and is one configuration
value away, when in fact it is one commercial agreement away. So `integration_state()` is the
centre of this module, every capability is conditional on it, and the dashboard renders the exact
step that is outstanding.

The second consequence is that the manual path is not a stub. An operator can design in Adobe
Express today, in their own browser, export a PNG or a PDF, and import it here -- and that import
writes the same `adobe_express_sessions` row and the same `media_assets` row that an approved SDK
would write. Nothing downstream distinguishes them. When approval lands, the SDK path becomes an
additional writer of rows that already exist, which is why it is a feature flag and not a
migration.

WHAT MAY REACH A BROWSER.

Exactly one credential: the API key Adobe documents as the public client identifier, which is
sent to the browser by every Embed SDK integration by design. `public_config()` is the only
function that produces browser-visible configuration, and it is a closed dict with no
passthrough, so a secret cannot be added to it by forgetting to filter something.

`ADOBE_EXPRESS_CLIENT_SECRET` and any technical-account credential are read only by server-side
code, are listed in `safe.FIRST_PARTY_SECRET_ENVS` so the log filter scrubs their values, and
are never placed in a template. This module never returns them.

THE EMBED SDK AND THE EXPRESS API ARE DIFFERENT PRODUCTS.

The Embed SDK embeds an interactive editor in a host application. The Express / Firefly Services
API is a server-to-server content API with its own entitlements and its own OAuth flow. They are
not interchangeable and approval for one is not approval for the other, so this module probes
them separately and the dashboard reports them separately. No Express API operation is
implemented here, because no credential exists to verify one against, and an unverified client
for a billable API is worse than an honest gap.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

# ---------------------------------------------------------------------------------------------
# product constants
# ---------------------------------------------------------------------------------------------

#: The currently supported major version of the Embed SDK. v1 and v2 are obsolete and are not
#: targeted; the version is recorded here so the dashboard can state what the integration is
#: written against rather than leaving it implicit in a script URL.
SUPPORTED_SDK_VERSION = "v4"

#: The documented script origin for the Embed SDK. Overridable only so a test can assert the
#: value is read from configuration rather than hardcoded into a template; a deployment should
#: not normally change it.
DEFAULT_SDK_SCRIPT_URL = "https://cc-embed.adobe.com/sdk/v4/CCEverywhere.js"

#: Design kinds the manual import and the eventual SDK path share. The vocabulary is also a
#: CHECK constraint in 019, so these two must agree -- a value added here without the migration
#: is an insert that fails.
DESIGN_KINDS: dict[str, str] = {
    "social_post": "Social media graphic",
    "youtube_thumbnail": "YouTube thumbnail",
    "instagram_carousel": "Instagram carousel",
    "linkedin_graphic": "LinkedIn graphic",
    "poster": "Promotional poster",
    "banner": "Banner or social cover",
    "cover": "Profile or channel cover",
    "other": "Other creative asset",
}

#: Extensions an Adobe Express export may be imported as. A subset of `storage.ALLOWED_TYPES`,
#: because Express exports images and documents and an uploaded `.mp4` under this route would
#: be a video mislabelled as a design.
IMPORTABLE_EXTENSIONS: tuple[str, ...] = (".png", ".jpg", ".jpeg", ".pdf")

#: The nine sections requirement 4.8 names. A skeleton, deliberately empty: a default that
#: carried colour values or logo names would be this file inventing brand assets, which the
#: requirement forbids. Asset fields hold `media_assets` ids, so a kit can only ever point at a
#: file an operator already approved into the library.
DEFAULT_BRAND_KIT: dict = {
    "logo_variations": [],
    "brand_colors": [],
    "typography": {"heading": "", "body": "", "mono": ""},
    "background_patterns": [],
    "button_styles": [],
    "cta_templates": [],
    "thumbnail_layouts": [],
    "social_post_templates": [],
    "disclaimer_placement": {
        "position": "",
        # Not a value this module invents: the required wording is owned by compliance.py and
        # read from there, so a kit cannot drift from the disclaimer the gate enforces.
        "text_source": "growth_api/app/compliance.py:ASCI_FULL",
    },
}

#: The sections an operator must fill before a kit is usable for design work. Reported by
#: `brand_kit_gaps()` so the dashboard can say what is missing rather than rendering an empty
#: kit as if it were configured.
REQUIRED_KIT_SECTIONS: tuple[str, ...] = (
    "logo_variations", "brand_colors", "typography",
)


# ---------------------------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------------------------

def _env(name: str, default: str = "") -> str:
    return (os.getenv(name, default) or "").strip()


def _flag(name: str, default: bool = False) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def enabled() -> bool:
    """Whether the Adobe module is switched on at all. False by default.

    Off means the dashboard section renders as not configured. It does not mean the section is
    hidden: an operator needs to find the module in order to learn what obtaining access
    involves.
    """
    return _flag("ADOBE_EXPRESS_ENABLED", False)


def sdk_enabled() -> bool:
    """Whether the Embed SDK may be loaded into a page.

    Separate from `enabled()` and from approval, because all three have to hold. This is the
    flag that stays false while the manual workflow carries the feature, so that approval
    landing is a configuration change rather than a deploy.
    """
    return _flag("ADOBE_EXPRESS_SDK_ENABLED", False)


def client_id() -> str:
    """The public client identifier, which Adobe documents as browser-visible.

    The only credential this module will place in a page, and the only one `public_config()`
    returns.
    """
    return _env("ADOBE_EXPRESS_CLIENT_ID")


def has_client_secret() -> bool:
    """Whether a server-side secret is configured, as a boolean and never as a value.

    Used by the state machine to detect a contradictory configuration. The secret itself is not
    returned by this or any other function here.
    """
    return bool(_env("ADOBE_EXPRESS_CLIENT_SECRET"))


def approval_state() -> str:
    """The recorded state of Adobe's business approval, from configuration.

    Configuration rather than a probe, because there is no endpoint that answers "has Adobe
    approved this integration". Someone with the email from Adobe sets this, and the dashboard
    shows what was set -- which is why `requested` and `approved_production` are distinct
    values and why the default is `none`.
    """
    value = _env("ADOBE_EXPRESS_APPROVAL_STATE", "none").lower()
    return value if value in ("none", "requested", "development", "approved_production") \
        else "none"


def sdk_script_url() -> str:
    return _env("ADOBE_EXPRESS_SDK_SCRIPT_URL") or DEFAULT_SDK_SCRIPT_URL


def redirect_origin() -> str:
    """The origin Adobe's identity service redirects back to after authentication.

    Must match a redirect URI registered in the Developer Console, which is why a mismatch is
    reported as a configuration error rather than discovered as a failed handshake.
    """
    return _env("ADOBE_EXPRESS_REDIRECT_ORIGIN") or _env("GROWTH_PUBLIC_URL")


def express_api_enabled() -> bool:
    """Whether the server-to-server Express API is configured as available.

    Independent of the Embed SDK: different product, different entitlement. False by default and
    no operation is implemented against it.
    """
    return _flag("ADOBE_EXPRESS_API_ENABLED", False)


def last_error() -> str:
    """An SDK handshake failure recorded by the front end, if any.

    Configuration rather than state in a table, because it is a transient diagnostic an
    operator clears by fixing the cause, and a table would make it look like history worth
    keeping.
    """
    return _env("ADOBE_EXPRESS_LAST_ERROR")[:500]


# ---------------------------------------------------------------------------------------------
# the state machine
# ---------------------------------------------------------------------------------------------

#: Every state, with the sentence the dashboard renders and whether the SDK may load in it. The
#: table is the specification: a state not in it cannot be returned, and the two booleans are
#: what every caller actually branches on.
STATES: dict[str, tuple[str, bool]] = {
    "not_configured": (
        "ADOBE_EXPRESS_ENABLED is false. The Adobe Express module is switched off; the manual "
        "export and import workflow is still available.", False),
    "approval_required": (
        "Adobe business approval has not been requested. A new Embed SDK integration must be "
        "approved by Adobe before it may be used, so the SDK is not loaded and the manual "
        "export and import workflow carries this feature.", False),
    "awaiting_access": (
        "Adobe business approval has been requested and not yet granted. Nothing further can "
        "be configured until Adobe responds; the manual workflow remains available.", False),
    "credentials_configured": (
        "An Embed SDK client id is configured but no approval state has been recorded. Set "
        "ADOBE_EXPRESS_APPROVAL_STATE once Adobe confirms the integration.", False),
    "development": (
        "Approved for development origins only. The SDK may be loaded against a registered "
        "development redirect URI; it is not approved for production use.", True),
    "production_approved": (
        "Approved for production. The Embed SDK is configured and may be loaded.", True),
    "disconnected": (
        "Configured and approved, but the last SDK handshake failed. The manual workflow "
        "remains available while the cause is found.", False),
    "error": (
        "The Adobe configuration is contradictory. See the reason for the variable to fix.",
        False),
}


@dataclass(frozen=True, slots=True)
class Integration:
    """The resolved integration state. What the dashboard and every guard read.

    `sdk_may_load` is derived from the state table rather than recomputed by callers, so there
    is one answer to "may this page include Adobe's script" and it cannot drift.
    """

    state: str
    summary: str
    sdk_may_load: bool
    #: What an operator should do next. Fixed sentences naming variables, never values.
    next_steps: tuple[str, ...] = field(default_factory=tuple)
    #: Set only in the `error` state: which variable is contradictory.
    problem_var: str = ""

    @property
    def available(self) -> bool:
        """Whether interactive editing is available at all."""
        return self.sdk_may_load


def integration_state() -> Integration:
    """Resolve exactly one of the eight documented states.

    The order of the branches is the order the gates actually apply, so a deployment is never
    told to fix a later step while an earlier one is outstanding: switched on, then approval
    requested, then approval granted, then credentials, then handshake.
    """
    if not enabled():
        return _state("not_configured", (
            "Set ADOBE_EXPRESS_ENABLED=true to switch the module on.",
            "Until then, use the manual export and import workflow.",
        ))

    approval = approval_state()

    # A client secret with no client id is the one genuinely contradictory configuration worth
    # its own state: it means someone pasted half of a credential pair, and reporting
    # 'approval_required' would send them to Adobe for something they already have.
    if has_client_secret() and not client_id():
        return _state("error", (
            "ADOBE_EXPRESS_CLIENT_SECRET is set but ADOBE_EXPRESS_CLIENT_ID is empty. The "
            "Embed SDK needs the client id, which is the public half of the pair.",
        ), problem_var="ADOBE_EXPRESS_CLIENT_ID")

    if approval == "none":
        return _state("approval_required", (
            "Request Embed SDK access for this application in the Adobe Developer Console.",
            "Record the outcome in ADOBE_EXPRESS_APPROVAL_STATE.",
            "The manual export and import workflow is available meanwhile.",
        ))

    if approval == "requested":
        return _state("awaiting_access", (
            "Wait for Adobe to grant access to the Embed SDK integration.",
            "Set ADOBE_EXPRESS_APPROVAL_STATE=development or approved_production when it is "
            "granted.",
        ))

    # Approved, so credentials are the next gate.
    if not client_id():
        return _state("awaiting_access", (
            "Adobe has granted access, but ADOBE_EXPRESS_CLIENT_ID is empty. Create Embed SDK "
            "credentials for this project in the Adobe Developer Console and set the API key.",
        ))

    if not redirect_origin():
        return _state("error", (
            "Set ADOBE_EXPRESS_REDIRECT_ORIGIN (or GROWTH_PUBLIC_URL) to an origin registered "
            "as a redirect URI in the Adobe Developer Console. Adobe's identity service "
            "refuses a handshake to an unregistered origin.",
        ), problem_var="ADOBE_EXPRESS_REDIRECT_ORIGIN")

    if last_error():
        return _state("disconnected", (
            "The last SDK handshake failed. Confirm the redirect URI registered in the Adobe "
            "Developer Console matches ADOBE_EXPRESS_REDIRECT_ORIGIN, then clear "
            "ADOBE_EXPRESS_LAST_ERROR.",
        ))

    if not sdk_enabled():
        # Approved and credentialled, but the flag that actually loads the script is off. This
        # is a legitimate steady state -- a deployment may approve the integration before it
        # wants operators using it -- so it reports as configured rather than as an error.
        return _state("credentials_configured", (
            "Set ADOBE_EXPRESS_SDK_ENABLED=true to load the Embed SDK for operators.",
        ))

    if approval == "development":
        return _state("development", (
            "Approved for development only. Do not use this configuration on the production "
            "host until Adobe grants production approval.",
        ))
    return _state("production_approved", ())


def _state(name: str, steps: tuple[str, ...], problem_var: str = "") -> Integration:
    summary, may_load = STATES[name]
    return Integration(state=name, summary=summary, sdk_may_load=may_load,
                       next_steps=steps, problem_var=problem_var)


# ---------------------------------------------------------------------------------------------
# capability probes
# ---------------------------------------------------------------------------------------------

def embed_sdk_status() -> tuple[bool, str]:
    """Whether the Embed SDK may be used, and why not when it cannot."""
    integration = integration_state()
    return integration.sdk_may_load, integration.summary


def express_api_status() -> tuple[bool, str]:
    """Whether the server-to-server Express API is available. Assessed separately from the SDK.

    Always reports unavailable with a reason, because no operation is implemented against it:
    the SDK and the API have different entitlements, and shipping an unverified client for a
    billable API would be the kind of claim this feature is required not to make.
    """
    if not express_api_enabled():
        return False, ("ADOBE_EXPRESS_API_ENABLED is false. The Express / Firefly Services API "
                       "is a separate product from the Embed SDK with its own entitlement and "
                       "its own OAuth server-to-server flow; approval for the SDK is not "
                       "approval for it.")
    return False, ("ADOBE_EXPRESS_API_ENABLED is true, but no Express API operation is "
                   "implemented in this deployment. The adapter reports the gap rather than "
                   "shipping a client that has never been verified against the product.")


def manual_workflow_status() -> tuple[bool, str]:
    """The fallback path, which is always available and is the point of saying so.

    True in every integration state: an operator can export from Adobe Express by hand and
    import the file here, with the campaign reference and metadata preserved, whatever Adobe has
    or has not approved.
    """
    return True, ("Available. Export from Adobe Express, then import the file with its campaign "
                  "so it joins the media library with the same provenance an approved SDK "
                  "import would record.")


def capabilities() -> dict[str, tuple[bool, str]]:
    """For the dashboard. Same contract as `veo.capabilities()` and `vizard.capabilities()`."""
    return {
        "enabled": (enabled(), "ADOBE_EXPRESS_ENABLED is true." if enabled()
                    else "ADOBE_EXPRESS_ENABLED is false."),
        "approval": (approval_state() in ("development", "approved_production"),
                     f"ADOBE_EXPRESS_APPROVAL_STATE is {approval_state()!r}."),
        "client_id": (bool(client_id()), "Configured." if client_id()
                      else "ADOBE_EXPRESS_CLIENT_ID is empty."),
        "embed_sdk": embed_sdk_status(),
        "express_api": express_api_status(),
        "manual_import": manual_workflow_status(),
        "sdk_version": (True, f"Written against Embed SDK {SUPPORTED_SDK_VERSION}. "
                              f"Versions 1 and 2 are obsolete and are not used."),
    }


def ready() -> tuple[bool, list[str]]:
    """Whether interactive editing can be offered, and every reason it cannot."""
    integration = integration_state()
    if integration.sdk_may_load:
        return True, []
    return False, [integration.summary, *integration.next_steps]


# ---------------------------------------------------------------------------------------------
# browser-visible configuration
# ---------------------------------------------------------------------------------------------

def public_config() -> dict:
    """The only configuration this module will place in a page.

    A closed dict, built field by field. There is no passthrough of the environment, no `**`
    expansion of a settings object and no caller-supplied key, so a secret cannot arrive here by
    someone forgetting to filter it -- which is the failure mode that puts client secrets in
    page source.

    Returns an empty dict when the SDK may not load, so a template cannot render a partially
    configured integration as a working one.
    """
    integration = integration_state()
    if not integration.sdk_may_load:
        return {}
    return {
        "clientId": client_id(),
        "sdkVersion": SUPPORTED_SDK_VERSION,
        "scriptUrl": sdk_script_url(),
        "redirectOrigin": redirect_origin(),
        "environment": "production" if approval_state() == "approved_production"
                       else "development",
    }


# ---------------------------------------------------------------------------------------------
# brand kit
# ---------------------------------------------------------------------------------------------

def normalise_kit(kit: dict | None) -> dict:
    """A stored kit merged over the skeleton, so a missing section reads as empty not absent.

    Unknown keys are preserved: an operator may extend the kit, and silently dropping a section
    they added would lose their work. Known keys keep the skeleton's type, so a section stored
    as the wrong shape by an older version does not break a renderer.
    """
    merged = {k: (v.copy() if isinstance(v, (dict, list)) else v)
              for k, v in DEFAULT_BRAND_KIT.items()}
    for key, value in (kit or {}).items():
        if key in merged and type(value) is not type(merged[key]):  # noqa: E721
            continue
        merged[key] = value
    return merged


def brand_kit_gaps(kit: dict | None) -> list[str]:
    """Which required sections are still unset.

    Rendered on the dashboard so an empty kit is labelled as unset rather than shown as
    configured. Requirement 4.8 forbids inventing brand assets, so an unset section stays unset
    and is reported.
    """
    normalised = normalise_kit(kit)
    gaps = []
    for section in REQUIRED_KIT_SECTIONS:
        value = normalised.get(section)
        if not value or (isinstance(value, dict) and not any(value.values())):
            gaps.append(section)
    return gaps


# ---------------------------------------------------------------------------------------------
# manual import validation
# ---------------------------------------------------------------------------------------------

class AdobeImportInvalid(ValueError):
    """A manual import that cannot be accepted. The message is shown to the operator."""


def validate_import(*, filename: str, design_kind: str,
                    external_reference: str = "") -> tuple[str, str]:
    """Check a manual import and return (design_kind, external_reference).

    Deliberately narrow: the bytes are validated by `storage.save_stream`, which already owns
    the extension allow-list, the magic-byte check, the digest and the size ceiling. What is
    checked here is only what storage has no opinion about -- that the file is a design rather
    than a video, that the kind is in the shared vocabulary, and that any Adobe reference is a
    URL and not arbitrary text.
    """
    from pathlib import Path

    extension = Path((filename or "").strip()).suffix.lower()
    if extension not in IMPORTABLE_EXTENSIONS:
        raise AdobeImportInvalid(
            f"{extension or 'That file type'} is not an Adobe Express export this module "
            f"imports. Export the design as "
            + ", ".join(IMPORTABLE_EXTENSIONS)
            + ". A video belongs in the media library upload form instead.")

    if design_kind not in DESIGN_KINDS:
        raise AdobeImportInvalid(
            f"{design_kind!r} is not a design kind. Choose one of: "
            + ", ".join(sorted(DESIGN_KINDS)) + ".")

    reference = (external_reference or "").strip()
    if reference:
        if not reference.lower().startswith(("https://", "http://")):
            raise AdobeImportInvalid(
                "An Adobe design reference must be the https link to the design, or left "
                "empty.")
        if len(reference) > 2000:
            raise AdobeImportInvalid("That design link is too long to store.")
    return design_kind, reference
