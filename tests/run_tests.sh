#!/bin/sh
# Run the offline test suite (no network needed).
#
#   sh tests/run_tests.sh
#
# The live check against ikwilhuren.nu is separate:
#   python3 huurtracker.py --selftest

cd "$(dirname "$0")/.." || exit 1

echo "== unit + integration tests =="
python3 -m unittest discover -s tests -t tests -v || exit 1

echo
echo "== live check against ikwilhuren.nu (needs internet) =="
python3 huurtracker.py --selftest || exit 1
