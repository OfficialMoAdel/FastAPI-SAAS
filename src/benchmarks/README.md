# benchmarks

## Overview

Operator-run performance-measurement harnesses. Per `__init__.py`, these
scripts boot the real ASGI app against real Postgres and Redis and drive
measured endpoints in-process; nothing under `src.app` imports them, and they
are not part of the request path. Run from the repository root, e.g.
`uv run python src/benchmarks/driver_count_io.py` and
`uv run python src/benchmarks/census.py` (`__init__.py`).

- `protocol.py`: the shared microbenchmark protocol — `measure`,
  `measure_async`, `measure_request_scale`, `verdict`, `stamp`, `render`,
  `command_count_verdict`; types `Ceiling`, `CommandCountCeiling`,
  `CommandCountResult`, `CommandCountVerdict`, `MicroResult`, `RequestResult`,
  `RunStamp`, `Verdict`; errors `ProtocolViolation` (raised on non-finite or
  non-positive ceilings and commands-count violations, `protocol.py:137,161`),
  `RelativeComparisonRejected` (raised by `verdict`/`command_count_verdict`
  against any relative `new < old` comparison, `protocol.py:554,621`).
- `percentiles.py`: `PERCENTILES`, `nearest_rank`, `unresolvable_quantiles`
  (`__all__`, `percentiles.py:53`).
- `command_count.py`: `measure_command_counts`, `_delta`; errors
  `CommandCountMeasurementError`, `CommandCountWindowDirty` (raised when the
  `INFO commandstats` window is not quiet, `command_count.py:51`).
- `census.py`: `hook`, `unhook`, `reset`, `commandstats_snapshot`,
  `verify_phase_against_server`, `parse_commandstats`, `commandstats_delta`,
  `verify_counts_against_server`, `measure_attribution_overhead`; error
  `CensusDisagreement` (raised on patched/server count disagreement,
  `census.py:357`).
- `route_command_count.py`: `measure_route`, `parse_expected`.
- `driver_count_io.py`: `install_counters`, `install_sql_counter`, `reset`.
- `protocol`-based probes: `gryp_transaction_unwind_cost.py`,
  `l12_pool_ratios.py`, `l13_body_offload.py`, `loop_occupancy.py`,
  `m2_refresh_commit_ab.py`, `s1_session_invalidate_roundtrips.py`,
  `x0or_s4_s5_numerators.py` — each exposing `main`/`_main_async` and
  writing artefacts to `perf-results/` (e.g. `DEFAULT_OUTPUT`,
  `gryp_transaction_unwind_cost.py:66`).
- `s8_logger_call_counter.py`: `count_arm`, `check_arms`, `build_artefact`.
- `status_gate.py`: `admit_phase`, `admit_phases`, `classify_status`,
  `assert_gate_a_success`, `percentiles_over_admitted`; error `PhaseVoided`.
- `run_manifest.py`: `MANIFEST_SCHEMA = "perf-run-manifest/1"`,
  `APP_HOST_REPORT_SCHEMA`, `PHASE_REPORT_SCHEMA`, `EXIT_*` codes
  (`EXIT_UNPINNED` … `EXIT_PHASE_UNPROVEN`, `run_manifest.py:315-323`),
  `IMAGE_DIGEST_PATTERN`.
- `security_state.py`: `clear_security_state`, `flush_security_state`; error
  `NotDedicatedInstance`.
- `perf_accounts.py`: `perf_username`, `collision_risk`.
- `linux_mechanism_probe.py`: `run_mechanism_probe`, `run_redis_probe`,
  `run_api_key_probe`, `assert_on_production_runtime`; error
  `NotTheProductionRuntime` (raised when not on the production runtime,
  `linux_mechanism_probe.py:109,130`).

No child subdirectories with code contracts exist under `benchmarks/`
(only `__pycache__/`), so there are no relative child-contract links.

## Interface

- `protocol.py`: `measure`, `measure_async`, `measure_request_scale`,
  `verdict`, `command_count_verdict`, `stamp`, `render`; `Ceiling`,
  `CommandCountCeiling`, `CommandCountResult`, `CommandCountVerdict`,
  `MicroResult`, `RequestResult`, `RunStamp`, `Verdict`;
  `MIN_WARMUP = 1` (zero warm-up is refused, `protocol.py:327`),
  `MIN_ITERATIONS = 1`, `MIN_REQUEST_REPETITIONS = 5`,
  `NOISE_FLOOR_RATIO = 2.0`; all timing uses `time.perf_counter()` scaled
  by `_US_PER_SECOND`, `protocol.py:353-355`.
- `percentiles.py`: `nearest_rank(samples, q)`, `unresolvable_quantiles(n, qs)`.
- `census.py`: `hook()`/`unhook()` monkeypatch Redis
  `AsyncRedis`/`AsyncPipeline` executors (`census.py:168,173`) and the SQL
  cursor; `commandstats_snapshot(client)` reads `INFO commandstats`;
  `verify_counts_against_server` enforces one-directional agreement.
- `command_count.py`: `measure_command_counts` subtracts the instrument's own
  `INFO` command (`INSTRUMENT_COMMAND = "info"`, `command_count.py:29`).
- `run_manifest.py`: `MANIFEST_SCHEMA`, `APP_HOST_REPORT_SCHEMA`,
  `EXPECTED_EVENT_LOOP = "uvloop"`, `EXPECTED_HTTP_IMPL = "httptools"`.
- `linux_mechanism_probe.py`: `install_production_loop`,
  `assert_absent_unless_injected`, `assert_on_production_runtime`.
- Rest as listed in Overview.

## Invariants

- `protocol.py`: `Ceiling.value_us` must be finite and positive, else
  `ProtocolViolation` (`protocol.py:137,139`); `measure` refuses
  `warmup` below `MIN_WARMUP` and non-positive `iterations`/`repetitions`
  (`protocol.py:327-334`); relative comparisons are inexpressible —
  `verdict` raises `RelativeComparisonRejected` (`protocol.py:554,621`).
- `command_count.py`: a delta is admissible only in a quiet window, else
  `CommandCountWindowDirty` (`command_count.py:51`).
- `census.py`: `verify_counts_against_server` raises `CensusDisagreement`
  on any mismatch (`census.py:357`).
- `linux_mechanism_probe.py`: probes must run on the production runtime
  (`uvloop`/`httptools`); otherwise `NotTheProductionRuntime`
  (`linux_mechanism_probe.py:109,130`).
- `run_manifest.py`: exit codes `EXIT_UNPINNED` (3) … `EXIT_PHASE_UNPROVEN`
  (11) gate manifest admissibility (`run_manifest.py:315-323`).
- Benchmarks are operator-run, not imported by the app (`__init__.py`).

## Side Effects

- Disk: probes write JSON artefacts via `DEFAULT_OUTPUT` under
  `perf-results/` and `OUT_DIR` under `reports/`
  (e.g. `prof_request_path.py` `OUT_DIR = ROOT / "reports"`,
  `l13_body_offload.py`, `loop_occupancy.py`, `run_manifest.py`).
- Network/service: boot the real ASGI app against real Postgres and Redis
  (`__init__.py`); Redis `INFO commandstats` reads and, in `census.py`,
  installed monkeypatches on `AsyncRedis`/`AsyncPipeline` command executors.
- Clock/monotonic: `time.perf_counter()` / `time.monotonic()` sampling
  (`protocol.py`, `linux_mechanism_probe.py:155`).
- `security_state.py`: `clear_security_state` / `flush_security_state` clear
  Redis security state (requires a dedicated instance, else
  `NotDedicatedInstance`).

## Verification

- Run: `uv run pytest`
