# security

## Overview
Component package containing __init__.py, router.py, schemas.py, service.py.

## Interface
- router.py:list_passkeys
- router.py:delete_passkey
- router.py:add_ip_to_whitelist
- router.py:remove_ip_from_whitelist
- router.py:add_ip_to_blacklist
- router.py:remove_ip_from_blacklist
- router.py:get_ip_lists
- router.py:get_ip_filter_config
- router.py:update_ip_filter_config
- router.py:get_auto_ban_config
- router.py:update_auto_ban_config
- router.py:list_banned_ips
- router.py:manually_ban_ip
- router.py:unban_ip_address
- router.py:get_violation_statistics
- router.py:get_ip_violation_stats
- router.py:list_passkeys [router.get('/passkeys', response_model=PasskeyCredentialList)]
- router.py:delete_passkey [router.delete('/passkeys/{passkey_id}', response_model=PasskeyDeleteResponse)]
- router.py:add_ip_to_whitelist [router.post('/admin/ip/whitelist', response_model=IPListUpdateResponse, status_c]
- router.py:remove_ip_from_whitelist [router.delete('/admin/ip/whitelist', response_model=IPListUpdateResponse, depend]
- router.py:add_ip_to_blacklist [router.post('/admin/ip/blacklist', response_model=IPListUpdateResponse, status_c]
- router.py:remove_ip_from_blacklist [router.delete('/admin/ip/blacklist', response_model=IPListUpdateResponse, depend]
- router.py:get_ip_lists [router.get('/admin/ip/lists', response_model=IPListsResponse, dependencies=[Depe]
- router.py:get_ip_filter_config [router.get('/admin/config', response_model=IPFilterConfig, dependencies=[Depends]
- router.py:update_ip_filter_config [router.patch('/admin/config', response_model=IPFilterConfig, dependencies=[Depen]
- router.py:get_auto_ban_config [router.get('/admin/auto-ban/config', response_model=AutoBanConfig, dependencies=]
- router.py:update_auto_ban_config [router.patch('/admin/auto-ban/config', response_model=AutoBanConfig, dependencie]
- router.py:list_banned_ips [router.get('/admin/auto-ban/banned', response_model=BannedIPsResponse, dependenc]
- router.py:manually_ban_ip [router.post('/admin/auto-ban/ban', response_model=BanActionResponse, status_code]
- router.py:unban_ip_address [router.delete('/admin/auto-ban/ban', response_model=BanActionResponse, dependenc]
- router.py:get_violation_statistics [router.get('/admin/auto-ban/stats', response_model=ViolationStats, dependencies=]
- router.py:get_ip_violation_stats [router.get('/admin/auto-ban/stats/{ip_address}', response_model=IPViolationStats]
- schemas.py:IPAddressRequest
- schemas.py:IPAddressRemoveRequest
- schemas.py:IPListEntry
- schemas.py:IPListsResponse
- schemas.py:IPListUpdateResponse
- schemas.py:IPFilterConfig
- schemas.py:IPFilterConfigUpdate
- schemas.py:AutoBanConfig

## Invariants
- schemas.py: raise ValueError(f"Invalid IP address format: {v}")

## Side Effects
- router.py: imports fastapi - FastAPI routing/middleware/response handling
- service.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session

## Verification
- Run: `uv run pytest`
