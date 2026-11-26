"""Pin the files touched by the assert-True cleanup.

A repo-wide ban on `assert True` would fail today: nine other sites exist in
files with their own context (billing, feature flags, middleware). This gate
covers exactly the files that were converted, so a placeholder cannot quietly
return to a test that is supposed to measure something.

Textual on purpose, matching `tests/core/test_broad_except_ratchet.py`.
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]

PINNED_FILES = (
    "tests/unit/core/events/test_optimization_verification.py",
    "tests/performance/test_optimizations_r4/test_redis_pool.py",
    "tests/performance/test_optimizations_r4/test_cache_bytes.py",
    "tests/performance/test_optimizations_r4/test_ai_streaming_json.py",
)


class TestNoAssertTrue:
    """None of the pinned files may contain a literal-success assert."""

    def test_pinned_files_exist(self) -> None:
        for relpath in PINNED_FILES:
            assert (REPO_ROOT / relpath).is_file(), f"missing {relpath}"

    def test_no_assert_true(self) -> None:
        for relpath in PINNED_FILES:
            source = (REPO_ROOT / relpath).read_text(encoding="utf-8")
            assert "assert True" not in source, (
                f"{relpath} contains `assert True`; assert on the value the test "
                "claims to verify instead."
            )
