#!/bin/sh
# Boot the huurtracker loop. Restarts it if it dies.
#
# On Termux use:  sh ~/huurtracker/run.sh
# (or install the termux-exec package so /bin/sh exists)
#
# Set HUURTRACKER_NO_RESTART=1 to run it exactly once.

cd "$(dirname "$0")" || exit 1

if command -v python3 >/dev/null 2>&1; then
    PY=python3
else
    PY=python
fi

while true; do
    "$PY" huurtracker.py run
    status=$?
    if [ "$HUURTRACKER_NO_RESTART" = "1" ]; then
        exit $status
    fi
    echo "[run.sh] huurtracker exited with status $status - restarting in 10s"
    sleep 10
done
