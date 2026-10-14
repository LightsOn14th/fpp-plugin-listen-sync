#!/bin/bash

# Stop the Listen Sync daemon. Safe to run when it is not running.

: "${FPPDIR:=/opt/fpp}"
. "${FPPDIR}/scripts/common"

PID_FILE="${MEDIADIR}/plugindata/fpp-plugin-listen-sync/daemon.pid"

if [ -f "${PID_FILE}" ]; then
    PID=$(cat "${PID_FILE}")

    # Only signal the pid when it is still our runner; after a reboot the
    # number can belong to an unrelated process group.
    if [ -n "${PID}" ] && grep -qa "listen_sync_run.sh" "/proc/${PID}/cmdline" 2>/dev/null; then
        kill -TERM -- "-${PID}" 2>/dev/null || kill -TERM "${PID}" 2>/dev/null || true
    fi

    rm -f "${PID_FILE}"
fi

exit 0
