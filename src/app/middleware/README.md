# middleware

## Overview
Component package containing __init__.py, attack_detection.py, attack_scan_linear.py, body_limit.py, gzip_filter.py, gzip_threaded.py, ip_filter.py, query_profiler.py, rate_limit.py, request_id.py, security_headers.py, tenant.py.

## Interface
- attack_detection.py:AttackType
- attack_detection.py:_extract_named_group
- attack_detection.py:_build_cmd_inj_gate
- attack_detection.py:_cmd_inj_gate_hit
- attack_detection.py:_build_prefilter_automaton
- attack_detection.py:_attack_prefilter_hit
- attack_detection.py:_iter_scan_matches
- attack_detection.py:scan_content_for_attacks
- attack_detection.py:_scan_in_worker
- attack_detection.py:_BodyScanOffload
- attack_detection.py:AttackDetectionMiddleware
- attack_scan_linear.py:_token_pattern
- attack_scan_linear.py:ordering_candidates
- attack_scan_linear.py:_branch_split
- attack_scan_linear.py:split_branches
- attack_scan_linear.py:build_linear_pattern
- attack_scan_linear.py:build_priority_map
- attack_scan_linear.py:iter_combined_matches
- body_limit.py:BodySizeLimitExceeded
- body_limit.py:RequestBodyLimitMiddleware
- gzip_filter.py:_is_exempt_content_type
- gzip_filter.py:_content_type_of
- gzip_filter.py:GZipFilterMiddleware
- gzip_filter.py:_ExemptMarker
- gzip_threaded.py:ThreadedGZipResponder
- gzip_threaded.py:ThreadedGZipMiddleware
- ip_filter.py:_get_bad_bot_regex
- ip_filter.py:_reset_bad_bot_regex
- ip_filter.py:IPFilterMiddleware
- query_profiler.py:QueryStats
- query_profiler.py:_attach_global_listeners
- query_profiler.py:QueryProfilerMiddleware
- rate_limit.py:_reject_banned_ip
- rate_limit.py:RateLimitMiddleware
- request_id.py:resolve_request_id
- request_id.py:request_id_from_scope
- request_id.py:wrap_send_with_request_id
- request_id.py:RequestIDMiddleware
- security_headers.py:SecurityHeadersMiddleware
- tenant.py:_admin_mount_prefix

## Invariants
- attack_detection.py:EXEMPT_PATHS
- attack_detection.py:_GROUP_TO_ATTACK
- attack_detection.py:COMBINED_ATTACK_RE
- attack_detection.py:_LINEAR_ATTACK_RE
- attack_detection.py:_GROUP_PRIORITY
- attack_detection.py:_CMD_INJ_SEPARATORS
- attack_detection.py:_PREFILTER_LITERALS_BYTES
- attack_detection.py:_CMD_INJ_GATE
- attack_detection.py:_PREFILTER_SINGLE_LITERALS
- attack_detection.py:_PREFILTER_AUTOMATON
- attack_detection.py:_ZERO_WIDTH_RE = re.compile('[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\
- attack_detection.py:_HEADERS_TO_CHECK
- attack_detection.py:_HEADERS_TO_CHECK_BYTES
- attack_detection.py:_HEADER_LOCATIONS
- attack_detection.py:_BODY_METHODS
- attack_scan_linear.py:_ORDERING_BRANCHES
- attack_scan_linear.py:QUADRATIC_GROUPS
- attack_scan_linear.py:_TOKEN_RE
- attack_scan_linear.py:_BRANCH_NAME_RE
- attack_scan_linear.py: raise ValueError(f"unnamed attack-scan branch: {branch[:40]!r}")

## Side Effects
- attack_detection.py: imports fastapi - FastAPI routing/middleware/response handling
- ip_filter.py: imports redis - Redis access
- query_profiler.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- attack_detection.py: uses open( - file I/O via open()

## Verification
- Run: `uv run pytest`
