#!/usr/bin/env python3
"""Regenerate the connector block of .env.example from the Product_Registry.

Serves R8.6, R8.7 and R11.8: every variable the registry declares gets a placeholder, every
credential placeholder is empty, and the list is derived rather than hand-maintained. The
hand-maintained version had drifted -- it documented POSTHOG_PROJECT_TOKEN and LISTMONK_TOKEN
while the code read POSTHOG_PROJECT_KEY and LISTMONK_PASSWORD, and omitted every probe path.

Only the block below MARKER is rewritten; everything above it is left alone.

Usage: python scripts/sync_env_example.py [--check]
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from growth_api.app import registry  # noqa: E402
from growth_api.app.agents import config as agents  # noqa: E402

MARKER = "# ---- product connectors (generated from growth_api/app/registry.py) ----"

#: Variables the application reads that the registry does not model as credentials, each mapped
#: to (value, why). Listed so an operator is not left guessing: dropping them from .env.example
#: once lost real configuration.
#:
#: Every entry carries a documented safe default or an empty value and never a live one (R22.1).
#: The three credential-shaped entries -- SENTRY_DSN, SAAS_READONLY_DSN, FX_RATE_API_KEY -- are
#: empty for that reason: this file is tracked, and a real value has reached it twice before.
#: The numeric knobs carry their real defaults instead, matching DAILY_SEND_CAP and SESSION_DAYS
#: above the marker, because an empty value here becomes an empty string in a copied .env and
#: int("") raises.
EXTRAS: dict[str, tuple[str, str]] = {
    "MAUTIC_AUTH_MODE": ("", "basic or bearer; selects which Mautic credential set is used"),
    "POSTHOG_INGEST_BASE_URL": ("", "optional separate ingestion origin for event capture"),
    # Read by the Error_Bridge and by both systems' SDK initialisation. SENTRY_ORG_SLUG is
    # deliberately not a registry action_secret_env: safe._secret_values() redacts any declared
    # credential value of six characters or more, and an org slug is a readable word, so
    # declaring it would scrub the company name out of every log line that mentions it.
    "SENTRY_ORG_SLUG": ("", "Sentry organisation slug; read by the issue list and resolve action"),
    "SENTRY_DSN": ("", "where both systems report errors; unset disables error reporting"),
    # Declared rather than read undeclared. Task 20.2 added a sweep asserting every variable the
    # application names is declared somewhere, and an environment label that only existed in
    # main.py would be exactly the undocumented surface that sweep exists to prevent.
    "SENTRY_ENVIRONMENT": ("production", "separates staging error streams from production ones"),
    "SAAS_READONLY_DSN": (
        "", "read-only DSN for the SaaS database; unset disables backfill and reconcile"
    ),
    "FX_RATE_BASE_URL": ("https://api.frankfurter.dev", "FX rate source; ECB daily reference rates"),
    "FX_RATE_API_KEY": ("", "empty for Frankfurter; sent as a bearer token when set"),
    "PAYOUT_SETTLEMENT_CURRENCY": ("INR", "currency every commission and payout settles in"),
    "REF_USER_RATE_PCT": ("20", "flat revenue share % for a user referrer, when no tier applies"),
    "CRM_SYNC_MAX_ATTEMPTS": ("5", "attempts per record before the CRM sync dead-letters it"),
    "FX_DEFER_ALERT_HOURS": ("24", "age at which an FX-deferred commission is alerted on"),
    "COMMISSION_RETRY_LIMIT": (
        "24", "retries before a deferred commission is listed for review; retried hourly"
    ),
    "CRYPTO_NEWS_ENABLED": ("true", "enable Crypto News discovery, clustering, and scoring"),
    "CRYPTO_NEWS_INGEST_INTERVAL_SECONDS": ("600", "seconds between crypto news feed ingestions"),
    "CRYPTO_NEWS_SCORING_INTERVAL_SECONDS": ("900", "seconds between trend and relevance scoring runs"),
    "CRYPTO_NEWS_SNAPSHOT_INTERVAL_SECONDS": ("1800", "seconds between historical trend snapshots"),
    "CRYPTO_NEWS_MAX_CONCURRENT_FETCHES": ("5", "max concurrent HTTP RSS/Atom fetches"),
    "CRYPTO_NEWS_HTTP_TIMEOUT_SECONDS": ("15", "per-feed HTTP connection/read timeout in seconds"),
    "CRYPTO_NEWS_MAX_RESPONSE_BYTES": ("2000000", "max feed response size in bytes"),
    "CRYPTO_NEWS_MAX_RETRIES": ("3", "max HTTP retry attempts for transient feed errors"),
    "CRYPTO_NEWS_MIN_TREND_SCORE": ("50", "minimum trend score (0-100) for autopilot eligibility"),
    "CRYPTO_NEWS_MIN_RELEVANCE_SCORE": ("60", "minimum VyomQuant relevance score (0-100) for autopilot"),
    "CRYPTO_NEWS_REQUIRE_REVIEW": ("true", "require editorial review/corroboration before publishing news"),
    "CRYPTO_NEWS_AI_ENRICHMENT_ENABLED": ("false", "enable optional AI enrichment for crypto news"),
    "CRYPTO_NEWS_AUTOPILOT_ENABLED": ("false", "allow autopilot to select approved crypto news stories"),
}

#: The AI Company. Defaults come from agents/config.py, so this file cannot drift from the code.
AGENTS: tuple[tuple[str, str, str], ...] = (
    *((name, str(value).lower(), why) for name, value, why in (
        (n, agents.FLAGS[n], w) for n, w in (
            ("AGENT_RUNTIME_ENABLED", "accept agent tasks"),
            ("AGENT_EXECUTION_ENABLED", "let agents run; while false, tasks wait"),
            ("AGENT_SCHEDULES_ENABLED", "start scheduled workflows and read the SaaS event feed"),
            ("AGENT_REQUIRE_APPROVAL_FOR_EXTERNAL_ACTIONS", "ask a person before any outside change"),
            ("AGENT_ALLOW_STAGING_DEPLOY", "reserved; no deploy tool exists"),
            ("AGENT_ALLOW_PRODUCTION_DEPLOY", "reserved; no deploy tool exists"),
            ("AGENT_ALLOW_FINANCIAL_MUTATIONS", "reserved; no tool can move money"),
            ("AGENT_ALLOW_TRADING_MUTATIONS", "reserved; no tool can trade"),
            ("AGENT_MOCK_PROVIDER", "answer with a scripted model; tests and local work only")))),
    *((name, str(default), f"{low} to {high}") for name, (default, low, high) in agents.INTS.items()),
    *((name, value, "US dollars") for name, value in agents.MONEY.items()),
    *((name, value, "data classes this provider may receive, after redaction")
      for name, value in agents.DATA_CLASSES.items()),
    ("ANTHROPIC_API_KEY", "", "Claude; server-side only"),
    *((name, value, "model for this tier") for name, value in agents.MODELS.items()),
    ("SAAS_API_BASE_URL", "", "https address of the SaaS API; read-only contract"),
    ("SAAS_API_READ_SECRET", "", "same value as GROWTH_API_READ_SECRET in the SaaS"),
    ("GITHUB_AGENT_TOKEN", "", "fine-grained token: contents, issues and pull requests only"),
    ("GITHUB_AGENT_REPOSITORIES", "", "comma-separated owner/name list agents may use"),
    ("RAZORPAY_READ_KEY_ID", "", "a Razorpay key used only for GET requests"),
    ("RAZORPAY_READ_KEY_SECRET", "", "its secret"),
    ("AGENT_WEB_ALLOWED_HOSTS", "", "comma-separated hosts agents may read"),
)


def block() -> str:
    lines = [
        MARKER,
        "# These URLs point at already-deployed services. Setting them does not install anything.",
        "# Keep every credential in AWS SSM Parameter Store for production, as SecureString.",
        "# Never commit a real value. Regenerate with: python scripts/sync_env_example.py",
        "",
    ]
    for entry in registry.PROBEABLE:
        lines.append("# " + entry.label + " (" + entry.tier_text + ", pinned " + entry.version + ")")
        if entry.base_env:
            lines.append(entry.base_env + "=")
        if entry.probe_path_env:
            lines.append(
                entry.probe_path_env + "=" + "    # default: " + entry.default_probe_path
            )
        for name in entry.probe_secret_envs:
            lines.append(name + "=")
        for name in entry.action_secret_envs:
            if name not in entry.probe_secret_envs:
                lines.append(name + "=")
        lines.append("")
    lines.append("# Read by the application but not modelled as registry credentials.")
    lines.append("# Each value below is a safe default or empty; never put a real one here.")
    for name, (value, why) in sorted(EXTRAS.items()):
        lines.append(name + "=" + value + "    # " + why)
    lines.append("")
    lines.append("# AI Company agents. Off by default. See docs/ai-company-os/PROVIDER_CONFIGURATION.md.")
    lines.extend(f"{name}={value}    # {why}" for name, value, why in AGENTS)
    lines.append("")
    declared = sorted(registry.declared_env_names())
    lines.append("# " + str(len(declared)) + " variables declared by the registry.")
    return "\n".join(lines) + "\n"


def main() -> int:
    path = ROOT / ".env.example"
    text = path.read_text(encoding="utf-8")
    legacy = "# ---- VyomQuant Growth OS: seven external OSS connectors ----"
    cut = text.find(MARKER)
    if cut < 0:
        cut = text.find(legacy)
    head = text[:cut].rstrip() + "\n\n" if cut >= 0 else text.rstrip() + "\n\n"
    updated = head + block()
    if "--check" in sys.argv:
        same = updated == text
        print("in sync" if same else "OUT OF SYNC: run python scripts/sync_env_example.py")
        return 0 if same else 1
    path.write_text(updated, encoding="utf-8")
    names = sorted(registry.declared_env_names())
    missing = [n for n in names if n + "=" not in updated]
    print("wrote .env.example with", len(names), "declared variables")
    if missing:
        print("MISSING:", missing)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
