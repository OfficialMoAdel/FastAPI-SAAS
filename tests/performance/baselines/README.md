# Performance Baselines

This directory stores baseline performance metrics for comparison during optimization work.

## File Naming Convention

- `baseline_perf_r{N}.json` - Round N performance metrics (p50/p95/p99 latencies)
- `baseline_load_r{N}.json` - Round N load test results
- `baseline_flamegraph_r{N}.svg` - Round N CPU flame graph from py-spy

## Baseline Format

Each `baseline_perf_r{N}.json` contains:

```json
{
  "metadata": {
    "captured_at": "ISO timestamp",
    "git_commit": "short hash",
    "git_branch": "branch name",
    "python_version": "3.x.x",
    "machine": "CPU info"
  },
  "benchmarks": {
    "jwt_token_creation": {
      "mean_ms": 0.022,
      "median_ms": 0.017,
      "p50_ms": 0.017,
      "p95_ms": 0.025,
      "p99_ms": 0.035,
      "ops_per_sec": 45000
    }
  },
  "thresholds": {
    "users_me_ms": 15,
    "auth_refresh_ms": 10
  }
}
```

## Usage

1. **Capture new baseline**: `python scripts/capture_baseline.py --round 1`
   (`--output <path>` overrides the default
   `tests/performance/baselines/baseline_perf_r{N}.json`; `--skip-bcrypt`
   skips the slow bcrypt benchmarks.)
2. **R4 baselines (pytest-benchmark)**: generate with
   `pytest tests/performance/benchmarks_r4.py --benchmark-only --benchmark-json=tests/performance/baselines/baseline_r4.json`,
   then compare a later run with
   `pytest tests/performance/benchmarks_r4.py --benchmark-only --benchmark-compare=tests/performance/baselines/baseline_r4.json`.
   (There is no `scripts/compare_baseline.py`; comparison is pytest-benchmark's
   `--benchmark-compare`.)

## Tracking status (repository hygiene)

Per `PLAN_FOR_ADVANCED_OPTIMIZATIONS_ROUND_1.md` §4, the generated JSON
baselines in this directory (`baseline_perf_r1.json`, `baseline_r4.json`,
`baseline_r4_verified.json`, `benchmark_results_r4.json`,
`performance_baseline_r4.json` — ~185 MB) are **untracked and gitignored**
(`tests/performance/baselines/*.json` in `.gitignore`); only this README is
tracked. They are regenerated locally/CI with the commands above — a fresh
clone has no baseline JSON until the first capture, and no test reads them
(they are historical comparison artefacts, not fixtures). Share them via CI
artefact storage if a specific capture must be handed off, not via Git.

The same applies to `crudadmin_data/admin.db` (local CRUDAdmin SQLite,
gitignored via `crudadmin_data/`).

`perf-results/` is a deliberate deviation from §4: it stays tracked because
unit tests pin its artefacts as preserved evidence (e.g.
`tests/unit/benchmarks/test_s8_logger_call_counter.py` asserts its artefact
is present in version control, and `test_l12_l13_harnesses.py` /
`tests/unit/scripts/test_ab_users_me_interleaving.py` read recorded reports).
At 2.8 MB it is not the clone-size problem; untracking it would break those
tests on fresh clones.

Note: untracking does not shrink existing clones — the blobs remain in
history. A `git filter-repo` history rewrite is a separate, team-coordinated
decision and is out of scope here.

## Current Baselines (local, untracked)

| Round | Date | Commit | Purpose |
|-------|------|--------|---------|
| R1 | 2026-01-13 | eda0e09 | Pre-optimization baseline |
