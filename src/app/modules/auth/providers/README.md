# providers

## Overview
Component package containing __init__.py, apple.py, base.py, github.py, google.py, microsoft.py.

## Interface
- apple.py:AppleUserInfo
- apple.py:AppleProvider
- base.py:BaseOAuthProvider
- github.py:GitHubProvider
- google.py:GoogleProvider
- microsoft.py:_normalise_tenant_id
- microsoft.py:MicrosoftProvider

## Invariants
- apple.py:_JWKS_URL = 'https://appleid.apple.com/auth/keys'
- apple.py:_JWKS_CACHE_SECONDS = 300
- apple.py: raise ValueError(f"Invalid id_token: {e}")
- microsoft.py:_JWKS_CACHE_SECONDS = 300
- microsoft.py:_MULTI_TENANT_ISSUER_RE = re.compile('^https://login\\.microsoftonline\\.com/[0-9a-fA-
- microsoft.py:_RESERVED_AUTHORITIES = frozenset({'common', 'organizations', 'consumers'})
- microsoft.py: raise ValueError(
- microsoft.py: raise ValueError("Microsoft UserInfo response is missing the 'sub' claim")
- microsoft.py: raise ValueError(f"Unexpected id_token issuer: {issuer}")

## Side Effects
- None

## Verification
- Run: `uv run pytest`
