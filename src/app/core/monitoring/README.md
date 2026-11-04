# monitoring

## Overview
Component package containing __init__.py, app_config_manifest.py, gc_pause.py, loop_lag.py, process_series.py, r1_unified_metrics.py, redis_commands.py, request_timer.py, telemetry.py, void_conditions.py.

## Interface
- app_config_manifest.py:ManifestIncomplete
- app_config_manifest.py:_read
- app_config_manifest.py:_address
- app_config_manifest.py:resolve_http_impl
- app_config_manifest.py:collect_app_config
- app_config_manifest.py:_cpu_count
- app_config_manifest.py:_event_loop_module
- app_config_manifest.py:_image_digest
- app_config_manifest.py:_resolved_loop
- app_config_manifest.py:_security_budgets
- app_config_manifest.py:_budget_pair
- app_config_manifest.py:_telemetry_flags
- app_config_manifest.py:_is_absent
- app_config_manifest.py:assert_manifest_complete
- app_config_manifest.py:assert_no_credentials
- app_config_manifest.py:assert_runtime_identity
- app_config_manifest.py:build_app_config_manifest
- app_config_manifest.py:write_app_config_manifest
- app_config_manifest.py:security_budgets_to_counter
- gc_pause.py:GCPauseObserver
- gc_pause.py:_bucket_for
- gc_pause.py:assert_observer_cost
- gc_pause.py:measure_observer_cost
- gc_pause.py:assert_series_are_disjoint
- gc_pause.py:assert_reported_pause_matches_truth
- loop_lag.py:LoopLagSampler
- loop_lag.py:_current_loop_module
- loop_lag.py:assert_validated_on_production_loop
- loop_lag.py:assert_sampler_cost
- loop_lag.py:measure_sampler_cost
- loop_lag.py:_noop
- process_series.py:_statm_is_readable
- process_series.py:_schedstat_is_readable
- process_series.py:_max_rss_bytes
- process_series.py:ProcessSeriesSampler
- process_series.py:assert_window_long_enough
- process_series.py:assert_host_recorded
- process_series.py:assert_tracemalloc_is_attribution_only
- process_series.py:assert_cost
- process_series.py:measure_sampler_cost

## Invariants
- app_config_manifest.py:MANIFEST_SCHEMA = 'app-config-manifest/1'
- app_config_manifest.py:REQUIRED_FIELDS
- app_config_manifest.py:CREDENTIAL_MARKERS
- app_config_manifest.py: raise ManifestIncomplete(
- gc_pause.py:HISTOGRAM_BOUNDS_MS
- gc_pause.py:OBSERVER_COST_CEILING_US = 10.0
- gc_pause.py:OBSERVER_COST_CEILING = Ceiling(OBSERVER_COST_CEILING_US, 'T-2 observer per-callback
- gc_pause.py:_PHASE_START = 'start'
- gc_pause.py:_PHASE_STOP = 'stop'
- gc_pause.py: raise AssertionError(
- loop_lag.py:SAMPLE_INTERVAL_SECONDS = 0.008
- loop_lag.py:MINIMUM_RATE_HZ = 100.0
- loop_lag.py:SAMPLER_COST_CEILING_US = 100.0
- loop_lag.py:SAMPLER_COST_CEILING = Ceiling(SAMPLER_COST_CEILING_US, 'T-1 sampler per-wake cost'
- loop_lag.py:PRODUCTION_LOOP_MODULE_PREFIX = 'uvloop'
- loop_lag.py:REPRESENTATIVE = 'representative'
- loop_lag.py:LABORATORY = 'laboratory-only'
- loop_lag.py: raise RuntimeError("sampler already started")
- loop_lag.py: raise AssertionError(
- process_series.py:MINIMUM_WINDOW_SECONDS = 30 * 60

## Side Effects
- app_config_manifest.py: uses os.environ - reads/writes process environment variables
- process_series.py: uses open( - file I/O via open()

## Verification
- Run: `uv run pytest`
