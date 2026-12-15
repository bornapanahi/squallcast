#!/bin/sh
# Starts the web server. Runs as root only long enough to make sure the
# data folder (a disk on hosts that have one) belongs to the app user, then drops to that user.
set -e
mkdir -p /data
chown -R tremor:tremor /data
# One worker on purpose: sign-in rate limits and the publish lock live in memory.
exec su tremor -s /bin/sh -c "exec python -m uvicorn tremor.webapp.server:app --host 0.0.0.0 --port ${PORT:-8080} --workers 1 --no-server-header"
