#!/usr/bin/env bash
set -euo pipefail

maint_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
scratch=$(mktemp -d /tmp/cxo-diag-smoke.XXXXXXXXXX)
token=$(openssl rand -hex 16)
project=cxo-smoke-$token
export CXO_DATA_DIR=$scratch/data CXO_BACKUP_DIR=$scratch/backups
export CXO_API_PORT=0 CXO_BACKEND_IMAGE=$project:local
export POSTGRES_PASSWORD
POSTGRES_PASSWORD=$(openssl rand -hex 24)
mkdir -- "$CXO_DATA_DIR" "$CXO_BACKUP_DIR"

compose() { bash "$maint_dir/compose.sh" -p "$project" "$@"; }
cleanup() {
  local status=$?
  if (( status != 0 )); then
    compose ps -a || true
    compose logs --tail=30 || true
  fi
  compose down --volumes || { if (( status == 0 )); then status=1; fi; }
  docker image rm "$CXO_BACKEND_IMAGE" >/dev/null 2>&1 || true
  rm -f -- "$CXO_DATA_DIR/probe.txt"
  rmdir -- "$CXO_DATA_DIR" "$CXO_BACKUP_DIR" "$scratch"
  exit "$status"
}
trap cleanup EXIT

compose up --build --wait --wait-timeout 120
compose ps
compose exec -T api python --version
compose exec -T redis redis-server --version
compose exec -T model-svc python - "${CXO_GPU:-1}" <<'PY'
import json
import sys
from urllib.request import urlopen

with urlopen("http://127.0.0.1:8001/health/ready", timeout=8) as response:
    health = json.load(response)
if sys.argv[1] == "1":
    assert health["accelerator"] == "cuda" and health["cuda_devices"] > 0, health
    print(f"CUDA passthrough verified: {health['cuda_devices']} device(s)")
else:
    assert health["accelerator"] == "cpu", health
    print("CPU model-service readiness verified; CUDA check skipped (CXO_GPU=0)")
PY

compose exec -T api python - "$token" <<'PY'
import sys

from app.modules.operations.health import database_connection

with database_connection() as connection:
    ledger_ready, = connection.execute(
        "SELECT to_regclass('model_call_ledger') IS NOT NULL "
        "AND to_regclass('model_price') IS NOT NULL"
    ).fetchone()
    assert ledger_ready, "M01-B2 model ledger migration was not applied"
    version, extension = connection.execute(
        "SELECT current_setting('server_version'), extversion FROM pg_extension WHERE extname = 'vector'"
    ).fetchone()
    distance, = connection.execute("SELECT '[1,2]'::vector <-> '[4,6]'::vector").fetchone()
    assert distance == 5, distance
    connection.execute("CREATE TABLE bootstrap_smoke (marker text PRIMARY KEY)")
    connection.execute("INSERT INTO bootstrap_smoke VALUES (%s)", (sys.argv[1],))
print(f"PostgreSQL {version}, pgvector {extension}: distance {distance} and write verified")
PY

compose exec -T worker python - "$token" <<'PY'
import os
import sys
from pathlib import Path

path = Path(os.environ["CXO_DATA_PATH"]) / "probe.txt"
path.write_text(sys.argv[1], encoding="utf-8")
PY

compose down
compose up --no-build --wait --wait-timeout 120

compose exec -T api python - "$token" <<'PY'
import os
import sys
from pathlib import Path

from app.modules.operations.health import database_connection

expected = sys.argv[1]
with database_connection() as connection:
    assert connection.execute("SELECT marker FROM bootstrap_smoke").fetchone() == (expected,)
path = Path(os.environ["CXO_DATA_PATH"]) / "probe.txt"
assert path.read_text(encoding="utf-8") == expected
print("Database row and worker-written file survived container removal and recreation")
PY
