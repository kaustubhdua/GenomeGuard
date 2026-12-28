"""The verification gate is load-bearing, so it gets checked like everything else.

`scripts/verify.sh` is the one command that answers "does this project work". Nothing
verified the verifier: shell is outside ruff's reach, and these tests exist because
the gate shipped with a real bug that a human found by hand.

That bug: the script ran `ruff check backend` directly instead of calling `make lint`.
When the make target was widened to cover `scripts/`, the gate did not follow, and a
deliberate syntax error under `scripts/` produced `lint PASS` and exit 0. The same
shape -- one check spelled in two places, then drifted -- had already produced a
production bug in the PostgreSQL migration path. So the central test here is
structural: every stage must delegate to a make target rather than restate its
command.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
VERIFY = ROOT / "scripts" / "verify.sh"
MAKEFILE = ROOT / "Makefile"

# run_stage "<label>" <command...>
RUN_STAGE = re.compile(r'^\s*run_stage\s+"(?P<label>[^"]+)"\s+(?P<command>.+?)\s*$', re.MULTILINE)


def _stages() -> list[tuple[str, str]]:
    return [(m.group("label"), m.group("command")) for m in RUN_STAGE.finditer(VERIFY.read_text())]


def _make_targets() -> set[str]:
    return set(re.findall(r"^([a-zA-Z][a-zA-Z0-9_-]*):", MAKEFILE.read_text(), re.MULTILINE))


def test_the_gate_exists_and_is_executable():
    assert VERIFY.is_file(), f"{VERIFY} is missing"
    assert VERIFY.stat().st_mode & 0o111, f"{VERIFY} is not executable"


def test_the_gate_is_valid_shell():
    done = subprocess.run(["bash", "-n", str(VERIFY)], capture_output=True, text=True)
    assert done.returncode == 0, f"bash -n rejected the gate:\n{done.stderr}"


def test_every_stage_delegates_to_a_make_target():
    """No stage may restate a command the Makefile already defines.

    This is the regression test for the drift bug. A stage that spells out
    `ruff check backend` or `pytest backend/tests` keeps working right up until
    the make target changes underneath it, and then reports PASS over whatever
    the target would now have caught.
    """
    stages = _stages()
    assert stages, "no run_stage calls found -- has the gate been restructured?"
    offenders = [(label, cmd) for label, cmd in stages if not cmd.startswith("make ")]
    assert not offenders, (
        "these stages restate a command instead of calling a make target: "
        + "; ".join(f"{label!r} runs {cmd!r}" for label, cmd in offenders)
    )


def test_every_target_the_gate_names_actually_exists():
    """A typo'd target would otherwise surface only as a failure mid-run."""
    targets = _make_targets()
    missing = []
    for label, command in _stages():
        parts = command.split()
        # `make <target>`; anything else is caught by the delegation test above.
        if len(parts) >= 2 and parts[0] == "make":
            if parts[1] not in targets:
                missing.append((label, parts[1]))
    assert not missing, (
        "the gate calls make targets that the Makefile does not define: "
        + "; ".join(f"{label!r} -> {target!r}" for label, target in missing)
    )


def test_make_verify_runs_the_gate():
    """`make verify` must be the documented entry point, not a second gate."""
    text = MAKEFILE.read_text()
    assert re.search(r"^verify:", text, re.MULTILINE), "the Makefile has no verify target"
    recipe = text.split("verify:", 1)[1].split("\n\n", 1)[0]
    assert "scripts/verify.sh" in recipe, f"make verify does not run the gate script:\n{recipe}"


def test_the_gate_reports_what_it_did_not_check():
    """The script's whole point is refusing to go green over skipped coverage.

    Checked as text rather than by running it, because reproducing an absent
    prerequisite would mean uninstalling one. The behaviour itself is exercised
    by running `make verify` without GG_TEST_DATABASE_URL, which is what
    docs/verification.md records.
    """
    text = VERIFY.read_text()
    for expected in ("Not verified", "NOT tested", "Green, but see"):
        assert expected in text, f"the gate no longer says {expected!r} about skipped coverage"


def test_the_gate_fails_loudly_rather_than_silently():
    text = VERIFY.read_text()
    assert "FAILED" in text, "the gate has no failure summary"
    assert "exit 1" in text, "the gate never exits non-zero"


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck is not installed")
def test_every_shell_script_passes_shellcheck():
    """Shell sat outside every static check until this test.

    Three scripts, two of them load-bearing: the gate itself and the encrypted
    backup and restore verification.
    """
    scripts = sorted((ROOT / "scripts").glob("*.sh"))
    assert scripts, "no shell scripts found"
    done = subprocess.run(
        ["shellcheck", *[str(p) for p in scripts]], capture_output=True, text=True
    )
    assert done.returncode == 0, f"shellcheck findings:\n{done.stdout}{done.stderr}"
