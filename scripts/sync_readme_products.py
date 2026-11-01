#!/usr/bin/env python3
"""Regenerate the integrated-products section of README.md from the Product_Registry.

Serves R10.7, R10.8, R11.3 and R11.4. The table is generated so it cannot drift from
registry.py; a drifting table is worse than none, because somebody would clone the wrong
version of a tree that this repository cannot replace.

Usage: python scripts/sync_readme_products.py [--check]
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from growth_api.app import registry  # noqa: E402

START = "<!-- BEGIN GENERATED PRODUCTS -->"
END = "<!-- END GENERATED PRODUCTS -->"

#: Upstream pages whose stated minimum memory must be transcribed by hand (R11.4). Figures are
#: deliberately not hardcoded here: inventing a number is worse than pointing at the source.
HEAVY_DOCS = {
    "posthog": "https://posthog.com/docs/self-host",
    "sentry": "https://develop.sentry.dev/self-hosted/",
    "temporal": "https://docs.temporal.io/self-hosted-guide/deployment",
    "metabase": "https://www.metabase.com/docs/latest/installation-and-operation/running-metabase-on-docker",
    "windmill": "https://www.windmill.dev/docs/advanced/self_host",
}


def section() -> str:
    out = [START, "", "## Integrated products", ""]
    out.append(
        "This repository **configures and connects** products. It does not install them. Every"
    )
    out.append(
        "product below runs elsewhere and is reached over an origin supplied by an environment"
    )
    out.append(
        "variable, which is why `docker-compose.yml` has five services and the registry has"
    )
    out.append("nineteen entries.")
    out.append("")
    out.append("Integration depth, per product:")
    out.append("")
    out.append("- **Built in** - Growth OS renders the product data on its own page.")
    out.append("- **Opens in product** - Growth OS shows readiness and hands off to the product UI.")
    out.append("- **Planned** - recorded in the backlog. No probe, no route, no credential.")
    out.append("")
    out.append("| Product | Depth | Pinned version | Vendored directory | Upstream |")
    out.append("| --- | --- | --- | --- | --- |")
    for e in registry.REGISTRY:
        tree = "_external_" if e.vendored_dir == "external" else "`" + e.vendored_dir + "/`"
        link = "[source](" + e.upstream + ")" if e.upstream else "-"
        out.append(
            "| " + e.label + " | " + e.tier_text + " | `" + e.version + "` | " + tree
            + " | " + link + " |"
        )
    out.append("")
    out.append("### Re-obtaining a vendored tree")
    out.append("")
    out.append(
        "The vendored trees are excluded from version control. This table is the only record of"
    )
    out.append("which version each integration targets, so recover a tree with:")
    out.append("")
    out.append("```bash")
    out.append("git clone <upstream-url> <vendored-directory>")
    out.append("cd <vendored-directory>")
    out.append("git checkout <pinned-version>")
    out.append("```")
    out.append("")
    out.append(
        "Two entries are marked _external_ and have no tree to recover: Chatwoot was never"
    )
    out.append(
        "vendored, and the root `n8n/` directory holds first-party generated workflows rather"
    )
    out.append("than n8n source.")
    out.append("")
    out.append("One version is not a version. PostHog is pinned `untagged-selfhost` because")
    out.append("PostHog does not publish tagged releases for self-hosted deployments; pin a Docker")
    out.append("image digest instead if you need reproducibility there.")
    out.append("")
    out.append("### Heavy products")
    out.append("")
    out.append(
        "These five each need a separately sized host. Transcribe the minimum memory from the"
    )
    out.append(
        "cited page rather than trusting a number copied from here, since upstream changes it:"
    )
    out.append("")
    out.append("| Product | Minimum memory | Source |")
    out.append("| --- | --- | --- |")
    for key, url in sorted(HEAVY_DOCS.items()):
        entry = registry.get(key)
        label = entry.label if entry else key
        out.append("| " + label + " | _see source_ | <" + url + "> |")
    out.append("")
    out.append("Do not place any of these on the Growth OS instance without capacity testing.")
    out.append("")
    out.append("### Onboarding the next product")
    out.append("")
    out.append("1. Read its version out of the tree and record it, before touching the tree.")
    out.append("2. Add a `RegistryEntry` in `growth_api/app/registry.py`.")
    out.append("3. For a probe or actions, add the connector and catalog entries.")
    out.append("4. Run `python scripts/sync_env_example.py` and this script.")
    out.append("5. Add tests. Startup validation rejects an incomplete entry.")
    out.append("")
    out.append("The sidebar needs no edit: it is generated from the registry.")
    out.append("")
    out.append("### Secrets")
    out.append("")
    out.append(
        "Credentials come only from the process environment. `.env.example` lists every variable"
    )
    out.append(
        "the registry declares, with empty values. For production put each one in AWS SSM"
    )
    out.append("Parameter Store under `/<Project>/<KEY>` as a `SecureString`:")
    out.append("")
    out.append("```powershell")
    out.append('aws ssm put-parameter --name "/vyomquant-growth/<KEY>" --type SecureString `')
    out.append('  --value "<value>" --overwrite --region ap-south-1')
    out.append("```")
    out.append("")
    out.append(
        "Never read a SecureString value back into a terminal or a log. Growth OS renders"
    )
    out.append(
        "variable *names* when configuration is missing, never values, and never the configured"
    )
    out.append("base URLs.")
    out.append("")
    out.append(END)
    # No trailing newline after END: the splice below re-inserts the original tail, and an extra
    # newline here would grow the file by one line on every run.
    return "\n".join(out)


def main() -> int:
    path = ROOT / "README.md"
    text = path.read_text(encoding="utf-8")
    new = section()
    if START in text and END in text:
        head, rest = text.split(START, 1)
        _old, tail = rest.split(END, 1)
        updated = head + new + tail
    else:
        updated = text.rstrip() + "\n\n" + new + "\n"
    if "--check" in sys.argv:
        same = updated == text
        print("in sync" if same else "OUT OF SYNC: run python scripts/sync_readme_products.py")
        return 0 if same else 1
    path.write_text(updated, encoding="utf-8")
    print("wrote README.md products section:", len(registry.REGISTRY), "entries")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
