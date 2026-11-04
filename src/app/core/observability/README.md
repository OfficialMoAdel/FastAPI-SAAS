# observability

## Overview
Component package containing __init__.py, log_sampling.py, log_sanitizer.py, tracing.py.

## Interface
- log_sampling.py:SamplingProcessor
- log_sampling.py:make_sampling_processor
- log_sanitizer.py:SanitizationRule
- log_sanitizer.py:LogSanitizer
- log_sanitizer.py:SanitizingProcessor
- log_sanitizer.py:SecureFormatter
- log_sanitizer.py:sanitize_log_data
- log_sanitizer.py:sanitize_dict
- log_sanitizer.py:sanitize_sensitive_data
- log_sanitizer.py:get_log_sanitizer
- tracing.py:_sdk_is_installed
- tracing.py:trace_span

## Invariants
- log_sampling.py:_NEVER_SAMPLE = frozenset({'warning', 'error', 'critical', 'exception'})
- log_sampling.py: raise DropEvent
- tracing.py:_SDK_INSTALLED

## Side Effects
- None

## Verification
- Run: `uv run pytest`
