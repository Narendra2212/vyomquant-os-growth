#!/usr/bin/env bash
# Print a cumulative test count per file, so a percentage in a -q progress bar can be mapped
# back to the file it was in. Used to locate a failure band when a run dies before printing its
# summary.
cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1
export GROWTH_DB_URL="postgresql://growth:growth@127.0.0.1:5434/${VQ_TEST_DB:-vqchunk}"
/opt/vqtestenv/bin/python -m pytest --collect-only -q 2>/dev/null \
  | grep '::' \
  | cut -d: -f1 \
  | uniq -c \
  | python3 -c '
import sys
total = 0
for line in sys.stdin:
    count, name = line.split(None, 1)
    total += int(count)
    print(f"{total:5d}  {int(count):4d}  {name.strip()}")
'
