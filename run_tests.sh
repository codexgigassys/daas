#!/usr/bin/env bash
# Run the DaaS test suites inside the docker compose containers, mirroring
# what .circleci/config.yml runs.
#
# Usage:
#   ./run_tests.sh                 # meta, decompilers, api, api-reverse, lint
#   ./run_tests.sh meta api        # only the named suites
#   ./run_tests.sh all             # everything, including the stress tests
#
# Suites:
#   meta         meta_extractor pytest suite        (~2s)
#   decompilers  decompilers pytest suite           (~2s)
#   api          Django unit tests                  (~400s)
#   api-reverse  Django unit tests in reverse order (~400s)
#   stress       decompilation ratio tests          (up to 60 min; CI runs it on PRs only)
#   lint         black --check (does not need the stack)
#
# The stack must already be up (see README / .circleci/config.yml), e.g.:
#   docker compose up -d syslog db mongo redis
#   docker compose up -d api meta-extractor-worker pe-worker flash-worker java-worker apk-worker
#   docker compose exec api python /daas/manage.py migrate
#
# Every requested suite runs even if an earlier one fails; the script exits
# non-zero if any of them failed.

set -uo pipefail

cd "$(dirname "$0")"

DEFAULT_SUITES=(meta decompilers api api-reverse lint)
ALL_SUITES=(meta decompilers api api-reverse stress lint)

PYTEST_PKGS="pytest==8.3.5 pytest-cov==6.1.1"

usage() {
    sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'
}

# ---------------------------------------------------------------- helpers

compose_exec() {
    # -T: no TTY, so the script also works when output is piped / in CI.
    docker compose exec -T "$@"
}

require_running() {
    local svc
    local running
    if [[ ! -f .env ]]; then
        echo "ERROR: .env not found. Create it from .env-template first." >&2
        return 1
    fi
    running=$(docker compose ps --status running --services 2>/dev/null)
    for svc in "$@"; do
        if ! grep -qx "$svc" <<<"$running"; then
            echo "ERROR: service '$svc' is not running. Start the stack first (see ./run_tests.sh --help)." >&2
            return 1
        fi
    done
}

ensure_pytest() {
    # Worker images copy requirements_test.txt but do not install it.
    local svc=$1
    if ! compose_exec "$svc" python -c "import pytest, coverage" >/dev/null 2>&1; then
        echo "Installing test requirements in $svc..."
        compose_exec "$svc" sh -c "pip --retries 10 install -q -r /tmp/requirements_test.txt $PYTEST_PKGS"
    fi
}

# ---------------------------------------------------------------- suites

suite_meta() {
    require_running meta-extractor-worker || return 1
    ensure_pytest meta-extractor-worker || return 1
    compose_exec meta-extractor-worker sh -c "python -m pytest /daas/tests/"
}

suite_decompilers() {
    require_running pe-worker || return 1
    ensure_pytest pe-worker || return 1
    compose_exec pe-worker sh -c "python -m pytest /daas/tests/"
}

suite_api() {
    require_running api || return 1
    compose_exec api sh -c "python /daas/manage.py test daas_app.tests.unit_tests -v 1 --force-color --exclude stress_test_csharp --noinput"
}

suite_api_reverse() {
    require_running api || return 1
    compose_exec api sh -c "python /daas/manage.py test daas_app.tests.unit_tests --reverse -v 1 --force-color --exclude stress_test_csharp --noinput"
}

suite_stress() {
    require_running api || return 1
    compose_exec api sh -c "timeout 3600 python /daas/manage.py test daas_app.tests.decompilation_ratio_tests -v 1 --force-color --noinput"
}

suite_lint() {
    # Same check as the CI "lint" job: black, pinned in requirements_test.txt and
    # configured in pyproject.toml. Runs in a throwaway container so it does not need
    # the stack (or black on the host). Run `black .` to fix the reported files.
    docker run --rm -v "$PWD":/src:ro -w /src python:3.13-slim \
        sh -c "pip install -q --root-user-action=ignore -r requirements_test.txt && black --check --diff ."
}

# ---------------------------------------------------------------- main

suites=()
for arg in "$@"; do
    case "$arg" in
        -h|--help) usage; exit 0 ;;
        all) suites+=("${ALL_SUITES[@]}") ;;
        meta|decompilers|api|api-reverse|stress|lint) suites+=("$arg") ;;
        *) echo "Unknown suite: $arg" >&2; usage >&2; exit 2 ;;
    esac
done
[[ ${#suites[@]} -eq 0 ]] && suites=("${DEFAULT_SUITES[@]}")

declare -A results
declare -A durations
failed=0

for suite in "${suites[@]}"; do
    echo
    echo "==================== $suite ===================="
    start=$(date +%s)
    if "suite_${suite//-/_}"; then
        results[$suite]=PASS
    else
        results[$suite]=FAIL
        failed=1
    fi
    durations[$suite]=$(( $(date +%s) - start ))
done

echo
echo "==================== summary ===================="
for suite in "${suites[@]}"; do
    printf '%-12s %s  (%ss)\n' "$suite" "${results[$suite]}" "${durations[$suite]}"
done

exit $failed
