#!/usr/bin/env bash
set -euo pipefail
root_dir=$(cd "$(dirname "$0")/../.." && pwd)
test_python=${PYTHON:-python3}
if [[ "$test_python" == ./* ]]; then test_python="$PWD/${test_python#./}"; fi
container_name="repokiln-app-test-$$"
trap 'docker rm -f "$container_name" >/dev/null 2>&1 || true' EXIT
# Trust authentication is isolated to this disposable localhost-only test DB.
docker run -d --rm --name "$container_name" \
  -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_DB=repokiln_test \
  -p 127.0.0.1::5432 postgres:18-bookworm >/dev/null
for attempt in {1..30}; do
  if docker exec "$container_name" pg_isready -U postgres >/dev/null 2>&1; then break; fi
  sleep 1
done
db_address=$(docker port "$container_name" 5432/tcp)
export TEST_DATABASE_URL="postgresql+psycopg://postgres@${db_address}/repokiln_test"
export PYTHONPATH="$root_dir/webapp"
cd "$root_dir"
"$test_python" -m pytest webapp/tests -q
