#!/usr/bin/env bash
# Return disk space freed by deleted GridFS files to the OS.
# WiredTiger keeps the space of deleted documents for reuse, so the files in
# mongo-data never shrink by themselves even when cleanup deletes data.
set -euo pipefail

COMPOSE="docker compose --project-directory /root/daas --file /root/daas/docker-compose.yml"

echo "[$(date -Is)] compact start"
$COMPOSE exec -T mongo mongosh --quiet daas_files --eval '
  const before = db.stats().storageSize;
  for (const coll of ["fs.chunks", "fs.files"]) {
    printjson({coll, result: db.runCommand({compact: coll})});
  }
  const after = db.stats().storageSize;
  print(`storageSize: ${(before/2**30).toFixed(1)} GB -> ${(after/2**30).toFixed(1)} GB`);
'
echo "[$(date -Is)] compact done"
