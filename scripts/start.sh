#!/bin/sh
# Container entrypoint.
# LITESTREAM_BUCKET set (Cloud Run): restore the DB from gcs://$LITESTREAM_BUCKET/sop_demo.db if a
# replica exists, create/seed it if still missing, then run uvicorn under `litestream replicate`.
# LITESTREAM_REPLICA_URL may be set instead (e.g. file:///data/replica for a local test).
# Neither set: run uvicorn directly; the DB is lost when the container stops.
set -ef

APP="/app/.venv/bin/uvicorn main:app --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips=*"

if [ -z "${LITESTREAM_REPLICA_URL}" ] && [ -n "${LITESTREAM_BUCKET}" ]; then
  LITESTREAM_REPLICA_URL="gcs://${LITESTREAM_BUCKET}/sop_demo.db"
fi
if [ -z "${LITESTREAM_REPLICA_URL}" ]; then
  echo "start: LITESTREAM_BUCKET not set, DB is not persisted"
  exec $APP
fi
export LITESTREAM_REPLICA_URL

litestream restore -config /app/litestream.yml -if-db-not-exists -if-replica-exists "${SOP_DB_PATH}"
# Create schema + WAL mode before Litestream starts watching the file.
/app/.venv/bin/python -c "from core import db; db.init_db()"
exec litestream replicate -config /app/litestream.yml -exec "$APP"
