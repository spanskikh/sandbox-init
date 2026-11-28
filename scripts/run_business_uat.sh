#!/usr/bin/env bash
set -uo pipefail

export PAGER=cat
export GIT_PAGER=cat
export GH_PAGER=cat

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROJECTS_DIR="$(cd "${ROOT_DIR}/.." && pwd)"
if [ -z "${PYTHON_BIN:-}" ]; then
  if [ -x "${ROOT_DIR}/.venv/bin/python" ]; then
    PYTHON_BIN="${ROOT_DIR}/.venv/bin/python"
  elif command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v python3)"
  else
    PYTHON_BIN="python"
  fi
fi

DRY_RUN=0
UAT_ARGS=()

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    *)
      UAT_ARGS+=("$1")
      shift
      ;;
  esac
done

if [ "${#UAT_ARGS[@]}" -eq 0 ]; then
  UAT_ARGS=("--scenario" "all" "--format" "summary")
fi

if [ "${DRY_RUN}" -eq 1 ]; then
  echo "=== DRY-RUN BUSINESS UAT SUITE (CR-031) ==="
  echo "PROJECTS_DIR=${PROJECTS_DIR}"
  echo "PYTHON_BIN=${PYTHON_BIN}"
  echo "CMD: ./scripts/run_logged.sh cr031_business_uat -- ${PYTHON_BIN} -m sandbox_init.business_uat ${UAT_ARGS[*]}"
  exit 0
fi

cd "${ROOT_DIR}" || exit 1
PYTHONPATH="${ROOT_DIR}/src" ./scripts/run_logged.sh cr031_business_uat -- \
  "${PYTHON_BIN}" -m sandbox_init.business_uat "${UAT_ARGS[@]}" 2>&1 | tail -n 15
exit "${PIPESTATUS[0]}"
