#!/usr/bin/env bash
# Run an execution-result suite in isolated, disposable containers.
#   bash scripts/run-execution-eval.sh [--suite execution-workshops|tool-workshops] [case_id ...]
# Both suites use the synthetic data in evals/execution-workshops/init.sql.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SUITE="execution-workshops"
case_ids=()
while [[ $# -gt 0 ]]; do
  if [[ "$1" == "--suite" ]]; then
    SUITE="${2:?--suite needs a suite name}"
    shift 2
  else
    case_ids+=("$1")
    shift
  fi
done
case "$SUITE" in
  execution-workshops|tool-workshops) ;;
  *) echo "Unknown execution suite: $SUITE" >&2; exit 2 ;;
esac
PROJECT="sidewit-execution-eval-$$"
REPORT_NAME="$SUITE-$(date -u +%Y%m%dT%H%M%SZ)-$$.json"

cleanup() {
  docker compose -f "$ROOT_DIR/docker-compose.yml" -p "$PROJECT" --profile eval down -v \
    --rmi local --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

arguments=(run "/evals/$SUITE" --api-url http://eval-api:8000 \
  --execution-url postgresql+asyncpg://sidewit_eval:sidewit_eval@eval-db:5432/sidewit_eval \
  --out "/results/$REPORT_NAME")
for case_id in "${case_ids[@]+"${case_ids[@]}"}"; do
  arguments+=(--case "$case_id")
done

docker compose -f "$ROOT_DIR/docker-compose.yml" -p "$PROJECT" --profile eval \
  run --rm --build eval "${arguments[@]}"
