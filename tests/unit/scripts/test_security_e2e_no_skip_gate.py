"""Pin the security e2e suite against skip-on-missing-control.

A `pytest.skip` inside a security e2e test converts "the control did not fire"
into a green build. Four such skips existed; this gate fails if any of them, or
any sibling, returns.

Textual on purpose, matching `tests/core/test_broad_except_ratchet.py` and
`tests/unit/scripts/test_mutation_response_model_gate.py`: the property being
pinned IS the source text, and a scanner is the only way to observe it.
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]

PINNED_FILES = (
    "tests/e2e/core/security/test_security_middleware_e2e.py",
    "tests/e2e/core/security/test_webhook_apikey_security_e2e.py",
)


class TestNoSkipOnMissingControl:
    """Neither security e2e module may skip a security assertion."""

    def test_neither_file_calls_pytest_skip(self) -> None:
        for relpath in PINNED_FILES:
            source = (REPO_ROOT / relpath).read_text(encoding="utf-8")
            assert "pytest.skip(" not in source, (
                f"{relpath} calls pytest.skip(); a skipped security assertion is a "
                "green build over a control that did not fire. Assert instead, or "
                "delete the test."
            )

    def test_the_files_still_exist(self) -> None:
        """A rename must not silently empty the gate."""
        for relpath in PINNED_FILES:
            assert (REPO_ROOT / relpath).is_file(), f"missing {relpath}"
