"""Remove the crypto-news rows a module created, so later suites can delete its organisations.

Several suites delete organisations they did not create (`DELETE FROM organisations WHERE
id > 1`). The crypto-news tables reference `organisations`, so rows left behind by a news test
made those later suites fail on a foreign key -- an ordering bug that predates this helper.
"""
from __future__ import annotations

from growth_api.app.db import q


def purge(org_ids) -> None:
    ids = [int(i) for i in org_ids if i]
    if not ids:
        return
    tables = [r["table_name"] for r in q(
        """SELECT table_name FROM information_schema.columns
            WHERE column_name = 'org_id' AND table_schema = current_schema()
              AND (table_name LIKE 'crypto\\_news\\_%%' OR table_name LIKE 'content\\_run%%')""")]
    # Delete until nothing is left: a table referenced by another empties on a later pass.
    for _ in range(len(tables) + 1):
        remaining = []
        for table in tables:
            try:
                q(f"DELETE FROM {table} WHERE org_id = ANY(%s)", (ids,))
            except Exception:  # noqa: BLE001 - still referenced; try again next pass
                remaining.append(table)
        if not remaining:
            return
        tables = remaining
