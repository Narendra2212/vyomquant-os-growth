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

MARKER = "# ---- product connectors (generated from growth_api/app/registry.py) ----"

#: Variables integrations.py reads that the registry does not model as credentials. Listed so an
#: operator is not left guessing: dropping them from .env.example once lost real configuration.
EXTRAS: dict[str, str] = {
    "MAUTIC_AUTH_MODE": "basic or bearer; selects which Mautic credential set is used",
    "POSTHOG_INGEST_BASE_URL": "optional separate ingestion origin for event capture",
}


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
    lines.append("# Optional, read by integrations.py but not modelled as registry credentials:")
    for name, why in sorted(EXTRAS.items()):
        lines.append(name + "=    # " + why)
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
