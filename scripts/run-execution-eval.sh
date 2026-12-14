#!/usr/bin/env bash
# Kept for existing instructions; see scripts/run-eval.sh (defaults to execution-workshops).
#   bash scripts/run-execution-eval.sh [--suite NAME] [--repeat N] [case_id ...]
exec bash "$(dirname "$0")/run-eval.sh" "$@"
