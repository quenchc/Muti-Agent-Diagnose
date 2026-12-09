#!/usr/bin/env bash
set -euo pipefail

maint_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
repo_dir=$(cd -- "$maint_dir/../.." && pwd)
scratch=$(mktemp -d "${TMPDIR:-/tmp}/cxo-diag-smoke.XXXXXXXXXX")
token=$(openssl rand -hex 16)
digest=$(printf '%s' "$token" | sha256sum | cut -d ' ' -f1)
project=cxo-smoke-$token
failed_upgrade=$project-failed-upgrade
export CXO_DATA_DIR=$scratch/data CXO_BACKUP_DIR=$scratch/backups
export CXO_TECH_LOG_DIR=$scratch/technical-logs
export CXO_API_PORT=0 CXO_BACKEND_IMAGE=$project:local
export POSTGRES_PASSWORD
POSTGRES_PASSWORD=$(openssl rand -hex 24)
mkdir -- "$CXO_DATA_DIR" "$CXO_BACKUP_DIR" "$CXO_TECH_LOG_DIR"

compose() { bash "$maint_dir/compose.sh" -p "$project" "$@"; }
cleanup() {
  local status=$?
  if (( status != 0 )); then
    compose ps -a || true
    compose logs --tail=30 || true
    if [[ -f $CXO_TECH_LOG_DIR/technical-logs.sqlite3 ]]; then
      compose run --no-deps --rm --entrypoint python api -c \
        'import os, sqlite3; from pathlib import Path; p = Path(os.environ["CXO_TECH_LOG_PATH"]); db = sqlite3.connect(p / "technical-logs.sqlite3"); print("\n".join(row[0] for row in db.execute("SELECT fields FROM events ORDER BY id DESC LIMIT 30")))' || true
    fi
  fi
  docker rm "$failed_upgrade" >/dev/null 2>&1 || true
  compose down --volumes || { if (( status == 0 )); then status=1; fi; }
  docker image rm "$CXO_BACKEND_IMAGE" >/dev/null 2>&1 || true
  rm -f -- "$CXO_TECH_LOG_DIR/technical-logs.sqlite3"{,-journal,-wal,-shm}
  rm -f -- "$CXO_DATA_DIR/probe.txt"
  if [[ -d $CXO_DATA_DIR/blobs ]]; then
    rm -f -- "$CXO_DATA_DIR/blobs/$digest"
    rmdir -- "$CXO_DATA_DIR/blobs"
  fi
  rmdir -- "$CXO_DATA_DIR" "$CXO_BACKUP_DIR" "$CXO_TECH_LOG_DIR" "$scratch"
  exit "$status"
}
trap cleanup EXIT

compose build api
compose up -d --wait --wait-timeout 60 postgres redis
compose exec -T postgres psql -X -v ON_ERROR_STOP=1 -U cxo_diag -d cxo_diag \
  < "$repo_dir/deploy/postgres/001-enable-vector.sql"
compose exec -T postgres psql -X -v ON_ERROR_STOP=1 -U cxo_diag -d cxo_diag \
  < "$repo_dir/deploy/postgres/002-model-ledger.sql"
compose exec -T postgres psql -X -v ON_ERROR_STOP=1 -U cxo_diag -d cxo_diag \
  -c 'DROP INDEX model_call_pending_idx'
if failure_log=$(compose run --name "$failed_upgrade" --no-deps api python -m app.modules.operations.db upgrade 2>&1); then
  echo 'Expected maintenance to reject the altered legacy schema' >&2
  exit 1
fi
[[ $failure_log == *'model_call_ledger indexes'* ]]
echo 'Maintenance failed with a terminal diagnostic'

compose exec -T redis redis-cli LPUSH celery "$token"
compose up -d --no-build api worker

compose exec -T api python - <<'PY'
import json
import time
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

deadline = time.monotonic() + 20
while True:
    try:
        urlopen("http://127.0.0.1:8000/health/live", timeout=3).close()
        break
    except URLError:
        if time.monotonic() >= deadline:
            raise
        time.sleep(0.25)

for path in ("health/ready", "openapi.json"):
    try:
        urlopen(f"http://127.0.0.1:8000/{path}", timeout=8).close()
    except HTTPError as error:
        with error:
            result = json.load(error)
        assert error.code == 503 and result["schema"]["current"] == "m01-ledger", result
        assert "db upgrade" in result["schema"]["maintenance"], result
    else:
        raise AssertionError(f"{path} must be blocked before maintenance")
print("API is live and blocks business on the legacy schema")
PY

worker_id=$(compose ps -a -q worker)
for _ in {1..40}; do
  worker_state=$(docker inspect --format '{{.State.Status}}:{{.State.ExitCode}}' "$worker_id")
  [[ $worker_state == exited:* ]] && break
  sleep 0.25
done
[[ $worker_state == exited:78 ]]
[[ $(compose exec -T redis redis-cli LLEN celery) == 1 ]]
[[ $(compose exec -T postgres psql -XAt -U cxo_diag -d cxo_diag \
    -c "SELECT to_regclass('alembic_version') IS NULL") == t ]]
[[ $(compose exec -T redis redis-cli RPOP celery) == "$token" ]]
echo 'Startup after failed maintenance kept the worker queue and schema unchanged'

compose stop api worker
compose exec -T postgres psql -X -v ON_ERROR_STOP=1 -U cxo_diag -d cxo_diag \
  -c "CREATE INDEX model_call_pending_idx ON model_call_ledger (dispatch_intended_at)
      WHERE status IN ('in_flight', 'awaiting_receipt')"
compose run --rm --no-deps api python -m app.modules.operations.db upgrade
compose run --rm --no-deps api python -m app.modules.operations.db status
compose up --no-build --wait --wait-timeout 120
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

from app.database import database_connection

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
from io import BytesIO
from pathlib import Path

from app.database import session_scope
from app.modules.identity import admin
from app.modules.resources.service import create_document
from app.modules.resources.storage import configured_store

path = Path(os.environ["CXO_DATA_PATH"]) / "probe.txt"
path.write_text(sys.argv[1], encoding="utf-8")
with session_scope() as session:
    admin.create_project(session, None, "smoke", "Persistence", "isolated test")
    account = admin.create_account(
        session, "smoke_owner", sys.argv[1], actor=None, action="account.fixture",
        reason="isolated test",
    )
    account.must_change_password = False
    admin.set_grant(session, None, account.id, "project", "smoke", True, "contribute", "isolated test")
    create_document(
        session, account.id, "smoke", "persistence.txt", BytesIO(sys.argv[1].encode()),
        configured_store(),
    )
PY

compose down
compose up --no-build --wait --wait-timeout 120

compose exec -T api python - "$token" <<'PY'
import hashlib
import json
import os
import sys
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.request import HTTPCookieProcessor, Request, build_opener

from app.database import database_connection

expected = sys.argv[1]
with database_connection() as connection:
    assert connection.execute("SELECT marker FROM bootstrap_smoke").fetchone() == (expected,)
path = Path(os.environ["CXO_DATA_PATH"]) / "probe.txt"
assert path.read_text(encoding="utf-8") == expected
print("Database row and worker-written file survived container removal and recreation")

http = build_opener(HTTPCookieProcessor(CookieJar()))
base = "http://127.0.0.1:8000/api/v1"
login = Request(
    base + "/auth/login",
    data=json.dumps({"username": "smoke_owner", "password": expected}).encode(),
    headers={"Content-Type": "application/json"},
)
with http.open(login, timeout=10) as response:
    assert json.load(response)["username"] == "smoke_owner"
with http.open(base + "/documents?q=persistence.txt", timeout=10) as response:
    (version,) = json.load(response)
assert version["sha256"] == hashlib.sha256(expected.encode()).hexdigest()
assert version["byte_size"] == len(expected)
with http.open(
    base + f"/documents/{version['document_id']}/versions/{version['version_no']}/download",
    timeout=10,
) as response:
    assert response.read() == expected.encode()
print("Protected document download preserved worker-written SHA-256 bytes across recreation")
PY
