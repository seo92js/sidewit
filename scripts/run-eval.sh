#!/usr/bin/env bash
# Run a golden suite against a real provider in isolated, disposable containers.
#   bash scripts/run-eval.sh [--suite NAME] [--repeat N] [case_id ...]
# The provider comes from .env or the environment (SIDEWIT_LLM_PROVIDER, SIDEWIT_LLM_MODEL
# and its key). execution-workshops and tool-workshops also compare result rows in a
# synthetic PostgreSQL database; the other suites are scored structurally. Reports (JSON and
# Markdown) go to eval-results/. Exit code: 0 every run passed, 1 some run failed, 2 setup.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SUITE="execution-workshops"
REPEAT=1
case_ids=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --suite|--repeat)
      [[ $# -ge 2 ]] || { echo "$1 needs a value" >&2; exit 2; }
      if [[ "$1" == --suite ]]; then SUITE="$2"; else REPEAT="$2"; fi
      shift 2 ;;
    *) case_ids+=("$1"); shift ;;
  esac
done
if [[ ! "$SUITE" =~ ^[a-z0-9-]+$ || ! -f "$ROOT_DIR/evals/$SUITE/cases.yaml" ]]; then
  echo "Unknown suite: $SUITE (a directory under evals/ with cases.yaml)" >&2
  exit 2
fi
[[ "$REPEAT" =~ ^[0-9]+$ ]] || { echo "--repeat must be a number" >&2; exit 2; }

PROJECT="sidewit-eval-$$"
REPORT="$SUITE-$(date -u +%Y%m%dT%H%M%SZ)-$$"
mkdir -p "$ROOT_DIR/eval-results"

cleanup() {
  docker compose -f "$ROOT_DIR/docker-compose.yml" -p "$PROJECT" --profile eval down -v \
    --rmi local --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

arguments=(run "/evals/$SUITE" --api-url http://eval-api:8000 --repeat "$REPEAT"
  --out "/results/$REPORT.json" --markdown "/results/$REPORT.md")
case "$SUITE" in
  execution-workshops|tool-workshops)
    # Both use the synthetic data in evals/execution-workshops/init.sql.
    arguments+=(--execution-url
      postgresql+asyncpg://sidewit_eval:sidewit_eval@eval-db:5432/sidewit_eval) ;;
esac
for case_id in "${case_ids[@]+"${case_ids[@]}"}"; do
  arguments+=(--case "$case_id")
done

compose() { docker compose -f "$ROOT_DIR/docker-compose.yml" -p "$PROJECT" --profile eval "$@"; }
# Setup failures (build, unhealthy services) exit 2; the evaluation's own code passes through.
if ! compose build eval eval-api || ! compose up -d --wait eval-api eval-db; then
  echo "Evaluation containers failed to start." >&2
  exit 2
fi
compose run --rm --no-deps eval "${arguments[@]}"
