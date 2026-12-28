#!/usr/bin/env bash
#
# One command that proves GenomeGuard works: lint, the whole test suite, every
# evaluation, and both end-to-end demonstrations.
#
# The repository has two dozen make targets. A reviewer should not have to guess
# which ones constitute "does this actually work", nor in which order. This runs
# that gate and prints one verdict.
#
# It is deliberately loud about what it did NOT check. Two parts of the suite
# skip silently when their prerequisites are absent -- the PostgreSQL tests
# without GG_TEST_DATABASE_URL, and three model tests without the `ml` extra --
# and a silent skip in the production persistence layer has already hidden real
# bugs in this repository (see docs/postgresql-operations.md). So this script
# names them up front and counts them at the end.
#
# Usage:
#   scripts/verify.sh              # the standard gate
#   scripts/verify.sh --quick      # lint and tests only
#
# Exit status is 0 only if every stage passed.

set -uo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 2

PY="${PY:-.venv/bin/python}"
LOGDIR="$(mktemp -d "${TMPDIR:-/tmp}/gg-verify-XXXXXX")"
QUICK=0
[ "${1:-}" = "--quick" ] && QUICK=1

if [ ! -x "$PY" ]; then
    echo "No interpreter at $PY. Run 'make setup' first." >&2
    exit 2
fi

bold() { printf '\033[1m%s\033[0m\n' "$1"; }
pass() { printf '\033[32mPASS\033[0m'; }
fail() { printf '\033[31mFAIL\033[0m'; }

bold "GenomeGuard verification"
echo  "========================"

printf '  %-18s %s\n' "python" "$("$PY" --version 2>&1 | cut -d' ' -f2)"

# Say up front which optional prerequisites are present, because their absence
# turns real coverage into silent skips rather than failures.
if [ -n "${GG_TEST_DATABASE_URL:-}" ]; then
    printf '  %-18s configured\n' "postgresql"
    PG_READY=1
else
    printf '  %-18s \033[33mnot configured\033[0m -- production persistence tests will SKIP\n' "postgresql"
    # The single quotes are deliberate: this prints the command for the reader to
    # type, so $( ) must survive verbatim rather than being expanded here.
    # shellcheck disable=SC2016
    echo  '                     get a disposable cluster: eval "$(scripts/pg_test_db.sh)"'
    PG_READY=0
fi

if "$PY" -c "import playwright" 2>/dev/null; then
    if [ -n "${CHROMIUM_PATH:-}" ] && [ ! -e "${CHROMIUM_PATH}" ]; then
        printf '  %-18s \033[33mCHROMIUM_PATH points nowhere\033[0m -- browser checks will SKIP\n' "browser"
        BROWSER_READY=0
    else
        printf '  %-18s installed\n' "browser"
        BROWSER_READY=1
    fi
else
    printf '  %-18s \033[33mabsent\033[0m -- browser checks will SKIP (pip install -e ".[browser]")\n' "browser"
    BROWSER_READY=0
fi

if command -v shellcheck >/dev/null 2>&1; then
    printf '  %-18s installed\n' "shellcheck"
    SHELLCHECK_READY=1
else
    printf '  %-18s \033[33mabsent\033[0m -- scripts/*.sh will NOT be checked, this one included\n' "shellcheck"
    SHELLCHECK_READY=0
fi

if "$PY" -c "import sklearn" 2>/dev/null; then
    printf '  %-18s installed\n' "ml extra"
    ML_READY=1
else
    printf '  %-18s \033[33mabsent\033[0m -- model tests will SKIP (pip install -e ".[ml]")\n' "ml extra"
    ML_READY=0
fi
echo

STAGES=()
RESULTS=()
FAILED=0

run_stage() {
    local name="$1"; shift
    local log="$LOGDIR/${name//\//_}.log"
    local start elapsed status
    start=$(date +%s)
    printf '  %-28s ' "$name"
    if "$@" >"$log" 2>&1; then
        status="pass"
        printf '%s' "$(pass)"
    else
        status="fail"
        printf '%s' "$(fail)"
        FAILED=$((FAILED + 1))
    fi
    elapsed=$(( $(date +%s) - start ))
    printf '  %4ss\n' "$elapsed"
    STAGES+=("$name")
    RESULTS+=("$status:$log")
}

bold "Static checks"
# Delegate to the make target rather than repeating its command here. An earlier
# version ran `ruff check backend` directly, so when `make lint` was widened to
# cover scripts/ the gate kept checking only backend/ and reported PASS over a
# syntax error. One definition, one place.
run_stage "lint" make lint

bold "Tests"
# `make test` rather than a second spelling of its pytest invocation: pyproject
# sets testpaths, so the two select the same tests today, but only one of them
# would follow a change to the target. The lint stage already learned this.
run_stage "tests" make test

# Pull the real counts out of the suite's own summary rather than asserting them.
SUITE_LOG="$LOGDIR/tests.log"
SUMMARY="$(grep -oE '[0-9]+ (passed|failed|skipped)(, )?' "$SUITE_LOG" 2>/dev/null | tr -d '\n' | sed 's/, $//')"
[ -n "$SUMMARY" ] && printf '  %-28s %s\n' "" "$SUMMARY"
SKIPPED="$(grep -oE '[0-9]+ skipped' "$SUITE_LOG" 2>/dev/null | grep -oE '[0-9]+' | head -1)"
SKIPPED="${SKIPPED:-0}"

if [ "$QUICK" -eq 0 ]; then
    bold "Evaluations"
    run_stage "eval: attack simulator"   make eval-smoke
    run_stage "eval: cumulative firewall" make eval-cumulative-smoke
    run_stage "eval: synthetic twin"     make eval-twin-smoke
    run_stage "eval: strategy arms"      make eval-arms-smoke

    bold "End-to-end"
    run_stage "demo"                     make demo
    run_stage "demo: relational"         make demo-relational
    if [ "$BROWSER_READY" -eq 1 ]; then
        run_stage "ui smoke"             make ui-smoke
    else
        printf '  %-28s \033[33mSKIP\033[0m  (no browser)\n' "ui smoke"
        BROWSER_SKIPPED=1
    fi
fi

echo
# Report the gaps before the verdict: a green gate over skipped coverage is the
# failure mode this script exists to prevent.
if [ "$SKIPPED" -gt 0 ] || [ "${BROWSER_SKIPPED:-0}" -eq 1 ] || [ "${SHELLCHECK_READY:-1}" -eq 0 ]; then
    bold "Not verified"
    [ "${BROWSER_SKIPPED:-0}" -eq 1 ] && \
        echo '  - No browser available: the user interface was NOT exercised.'
    [ "${SHELLCHECK_READY:-1}" -eq 0 ] && \
        echo '  - shellcheck absent: the shell scripts, this gate among them, were NOT checked.'
    [ "$SKIPPED" -gt 0 ] && echo  "  $SKIPPED test(s) skipped. Causes, in this environment:"
    [ "$PG_READY" -eq 0 ] && echo '    - PostgreSQL not configured: the production persistence layer was NOT tested.'
    [ "$ML_READY" -eq 0 ] && echo '    - ml extra absent: the detector model tests were NOT run.'
    if [ "$PG_READY" -eq 1 ] && [ "$ML_READY" -eq 1 ]; then
        echo "    - both optional prerequisites are present; see $SUITE_LOG for which remain."
    fi
    echo
fi

if [ "$QUICK" -eq 1 ]; then
    echo "Quick mode: evaluations and demonstrations were not run."
    echo
fi

if [ "$FAILED" -eq 0 ]; then
    bold "All ${#STAGES[@]} stage(s) passed."
    if [ "$SKIPPED" -gt 0 ] || [ "${BROWSER_SKIPPED:-0}" -eq 1 ] \
            || [ "${SHELLCHECK_READY:-1}" -eq 0 ]; then
        echo "Green, but see 'Not verified' above."
    fi
    echo "Logs: $LOGDIR"
    exit 0
fi

bold "$FAILED of ${#STAGES[@]} stage(s) FAILED:"
for i in "${!STAGES[@]}"; do
    case "${RESULTS[$i]}" in
        fail:*) echo "  ${STAGES[$i]}  ->  ${RESULTS[$i]#fail:}" ;;
    esac
done
echo "Logs: $LOGDIR"
exit 1
