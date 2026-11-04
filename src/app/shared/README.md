# shared

## Overview
Component package containing __init__.py, error_codes.py, exceptions.py.

## Interface
- error_codes.py:ErrorCode
- error_codes.py:status_to_error_code
- exceptions.py:AppException
- exceptions.py:ModelNotFoundError
- exceptions.py:ValidationError
- exceptions.py:DuplicateError
- exceptions.py:ForbiddenError
- exceptions.py:UnauthorizedError
- exceptions.py:TenantContextError
- exceptions.py:RateLimitExceededError
- exceptions.py:ServiceUnavailableError
- exceptions.py:UnprocessableRequestError
- exceptions.py:StripeError

## Invariants
- error_codes.py:_STATUS_TO_ERROR_CODE

## Side Effects
- None

## Verification
- Run: `uv run pytest`
