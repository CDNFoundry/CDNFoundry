#!/usr/bin/env bash
# Runs the Playwright suite against a disposable sqlite stack with generated credentials.
# Never targets production and never touches the persistent development database or volumes.
# CDNF_BROWSER_PARALLEL=true runs the four projects at the same time, each against a stack of its own (about 8 GB of free memory).
set -euo pipefail
browser_repo_root="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$browser_repo_root"

export CDNF_BROWSER_ADMIN_PASSWORD="$(head -c 18 /dev/urandom | base64 | tr -d '/+=')"
export CDNF_BROWSER_USER_PASSWORD="$(head -c 18 /dev/urandom | base64 | tr -d '/+=')"
export CDNF_BROWSER_BASE_URL="${CDNF_BROWSER_BASE_URL:-http://127.0.0.1:18080}"
case "$CDNF_BROWSER_BASE_URL" in
  http://127.0.0.1:*|http://localhost:*) ;;
  *) echo "refusing to run the browser suite against $CDNF_BROWSER_BASE_URL" >&2; exit 2 ;;
esac

compose=(docker compose -f "$browser_repo_root/compose.dev.yml" -f "$browser_repo_root/compose.browser.yml")
cleanup() {
  local browser_result=$?
  if ! (cd "$browser_repo_root" && "${compose[@]}" rm -sf browser-app >/dev/null); then
    echo 'Failed to remove the disposable browser-app container.' >&2
    if [[ "$browser_result" -eq 0 ]]; then browser_result=1; fi
  fi
  exit "$browser_result"
}
trap cleanup EXIT

make dev-assets

start_stack() {
  (cd "$browser_repo_root" && "${compose[@]}" rm -sf browser-app >/dev/null)
  "${compose[@]}" up -d --no-deps --build browser-app
  for _ in $(seq 1 60); do
    curl -fsS -o /dev/null "$CDNF_BROWSER_BASE_URL/admin/login" && break
    sleep 2
  done
  curl -fsS -o /dev/null "$CDNF_BROWSER_BASE_URL/admin/login"
}

cd tests/browser
[ -d node_modules ] || npm ci --no-audit --no-fund
npx playwright install chromium

# Without --project, every project runs against its own freshly seeded stack, because the specs change the seeded
# domains and a later project must not inherit what an earlier one left behind.
case " $* " in
  *" --project"*)
    (cd "$browser_repo_root" && start_stack)
    npx playwright test "$@"
    ;;
  *)
    status=0
    if [ "${CDNF_BROWSER_PARALLEL:-false}" = true ]; then
      port=18081 runs=()
      for project in light-desktop light-phone dark-desktop dark-phone; do
        (
          export CDNF_BROWSER_CONTAINER="cdnfoundry-browser-$project" CDNF_BROWSER_PORT="$port" CDNF_BROWSER_BASE_URL="http://127.0.0.1:$port"
          compose=(docker compose -p "cdnfoundry-browser-$project" -f "$browser_repo_root/compose.dev.yml" -f "$browser_repo_root/compose.browser.yml")
          trap '"${compose[@]}" down --timeout 5 >/dev/null 2>&1' EXIT
          (cd "$browser_repo_root" && start_stack)
          npx playwright test --project="$project" --output="test-results/$project" "$@"
        ) >"/tmp/cdnfoundry-browser-$project.log" 2>&1 &
        runs+=("$!")
        port=$((port + 1))
      done
      for run in "${runs[@]}"; do wait "$run" || status=1; done
      for project in light-desktop light-phone dark-desktop dark-phone; do
        echo "== $project (/tmp/cdnfoundry-browser-$project.log)"
        grep -E '^ +[0-9]+ (passed|failed|skipped|flaky|did not run)|^    \[' "/tmp/cdnfoundry-browser-$project.log" || tail -n 5 "/tmp/cdnfoundry-browser-$project.log"
      done
      exit "$status"
    fi
    for project in light-desktop light-phone dark-desktop dark-phone; do
      (cd "$browser_repo_root" && start_stack)
      npx playwright test --project="$project" "$@" || status=1
    done
    exit "$status"
    ;;
esac
