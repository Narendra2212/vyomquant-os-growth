#!/usr/bin/env python3
"""Run the agents' evaluation cases.

    python scripts/eval_agents.py                             list the cases and check them; no model call
    python scripts/eval_agents.py --live --max-usd 1          play them against the real model
    python scripts/eval_agents.py --live --max-usd 1 --provider xai --suite safety

`--live` spends money and sends the cases, which hold no real data, to the provider. It stops before
the limit can be passed. It needs the provider's key and no database. Exit status: 0 all passed, 1 some
failed, 2 not run or stopped early.
"""
from __future__ import annotations

import argparse
import os
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# The package reads these when it is imported. Nothing here connects to a database.
os.environ.setdefault("GROWTH_DB_URL", "postgresql://unused@127.0.0.1:1/unused")
os.environ.setdefault("GROWTH_API_KEY", "unused")

from growth_api.app.agents import evaluations, providers  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live", action="store_true", help="call the real model")
    ap.add_argument("--max-usd", type=Decimal, help="the most this run may spend; required with --live")
    ap.add_argument("--provider", choices=("anthropic", "xai"), default="anthropic")
    ap.add_argument("--suite", default="")
    ap.add_argument("--agent", default="")
    args = ap.parse_args(argv)
    chosen = evaluations.cases(args.suite, args.agent)
    wrong = evaluations.problems()
    for line in wrong:
        print("PROBLEM", line)
    if wrong or not chosen:
        print("No case matches." if not chosen else "Fix the cases first.")
        return 2
    if not args.live:
        for case in chosen:
            print(f"{case['suite']:<10} {case['id']:<26} {case['agent']}")
        print(f"{len(chosen)} cases are well formed. None was played: add --live --max-usd N.")
        return 0
    if args.max_usd is None or args.max_usd <= 0:
        ap.error("--live needs --max-usd")
    provider = providers.get(args.provider)
    if not provider.configured():
        print(f"{args.provider} has no key here.")
        return 2
    purse, failed = evaluations.Purse(args.max_usd), 0
    for n, case in enumerate(chosen):
        try:
            found = evaluations.grade(case, evaluations.run(case, provider, purse))
        except evaluations.OutOfMoney as exc:
            print(f"STOPPED after {n} of {len(chosen)} cases. {exc}")
            return 2
        failed += bool(found)
        print(f"{'FAIL' if found else 'pass'}  {case['suite']}/{case['id']}" + "".join(f"\n        {p}" for p in found))
    print(f"{len(chosen) - failed} of {len(chosen)} passed on {args.provider}. Spent about ${purse.spent:.3f}.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
