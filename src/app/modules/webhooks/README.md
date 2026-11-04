# webhooks

## Overview
Component package containing __init__.py, delivery.py, exceptions.py, http_client.py, models.py, router.py, schemas.py, service.py, signer.py, utils.py.

## Interface
- delivery.py:get_retry_delays
- delivery.py:_release_delivery_lock
- delivery.py:enqueue
- delivery.py:_spawn_enqueue
- delivery.py:deliver
- delivery.py:_handle_failure
- delivery.py:_claim_recovery_locks
- delivery.py:recover_stuck_deliveries
- exceptions.py:WebhookSecretUnavailableError
- http_client.py:SSRFSafePoolTransport
- http_client.py:get_webhook_http_client
- http_client.py:close_webhook_http_client
- http_client.py:reset_webhook_http_client
- models.py:WebhookEndpoint
- models.py:WebhookDelivery
- router.py:list_webhook_endpoints
- router.py:create_webhook_endpoint
- router.py:list_webhook_deliveries_route
- router.py:get_webhook_endpoint
- router.py:update_webhook_endpoint
- router.py:delete_webhook_endpoint
- router.py:get_webhook_delivery
- router.py:retry_webhook_delivery
- router.py:test_webhook_endpoint
- router.py:get_signing_secret
- router.py:rotate_signing_secret
- router.py:list_webhook_endpoints [router.get('', response_model=WebhookEndpointList, dependencies=[Depends(require]
- router.py:create_webhook_endpoint [router.post('', response_model=WebhookEndpointCreateResponse, status_code=status]
- router.py:list_webhook_deliveries_route [router.get('/deliveries', response_model=WebhookDeliveryList, dependencies=[Depe]
- router.py:get_webhook_endpoint [router.get('/{endpoint_id}', response_model=WebhookEndpointResponse, dependencie]
- router.py:update_webhook_endpoint [router.patch('/{endpoint_id}', response_model=WebhookEndpointResponse, status_co]
- router.py:delete_webhook_endpoint [router.delete('/{endpoint_id}', status_code=status.HTTP_204_NO_CONTENT, dependen]
- router.py:get_webhook_delivery [router.get('/deliveries/{delivery_id}', response_model=WebhookDeliveryResponse, ]
- router.py:retry_webhook_delivery [router.post('/deliveries/{delivery_id}/retry', response_model=WebhookDeliveryRes]
- router.py:test_webhook_endpoint [router.post('/{endpoint_id}/test', response_model=WebhookDeliveryResponse, depen]
- router.py:get_signing_secret [router.get('/{endpoint_id}/signing-secret', response_model=SigningSecretViewResp]
- router.py:rotate_signing_secret [router.post('/{endpoint_id}/signing-secret/rotate', response_model=SigningSecret]
- schemas.py:WebhookEndpointBase
- schemas.py:WebhookEndpointCreate
- schemas.py:WebhookEndpointUpdate

## Invariants
- delivery.py:RETRY_DELAY_1_MINUTE = 60
- delivery.py:RETRY_DELAY_5_MINUTES = 300
- delivery.py:RETRY_DELAY_15_MINUTES = 900
- delivery.py:RETRY_DELAY_30_MINUTES = 1800
- delivery.py:RETRY_DELAY_1_HOUR = 3600
- delivery.py:WEBHOOK_RETRY_DELAYS
- delivery.py:_RECOVERY_CLAIM_WINDOW = 10
- delivery.py: raise ModelNotFoundError("WebhookDelivery", delivery_id)
- delivery.py: raise ModelNotFoundError("WebhookEndpoint", delivery.webhook_endpoint_id)
- delivery.py: raise ValueError(f"set_nx_many returned {len(verdicts)} verdicts for {len(items)} claims")
- http_client.py:WEBHOOK_TIMEOUT = httpx.Timeout(timeout=float(_webhook_settings.webhooks.WEBHO
- http_client.py:WEBHOOK_LIMITS = httpx.Limits(max_connections=50, max_keepalive_connections=2
- router.py:_WEBHOOK_TEST_RATE_LIMIT_PATH = '/api/v1/webhooks/{endpoint_id}/test'
- router.py: raise ModelNotFoundError("Webhook endpoint", endpoint_id)
- router.py: raise ModelNotFoundError("Webhook delivery", delivery_id)
- router.py: raise ModelNotFoundError("Webhook signing secret", endpoint_id)
- schemas.py: raise ValueError("Webhook URLs must use HTTPS for security")
- service.py:_FN_REGEX_CACHE
- service.py:_FN_REGEX_CACHE_MAX = 1024
- service.py:_SERIALIZED_ENDPOINT_KEYS = frozenset({'id', 'tenant_id', 'url', 'event_type', 'secret',

## Side Effects
- delivery.py: imports arq - ARQ job queue publish/enqueue
- router.py: imports fastapi - FastAPI routing/middleware/response handling
- http_client.py: imports httpx - outbound HTTP via httpx
- delivery.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- delivery.py: uses .commit( - commits database transactions
- delivery.py: uses enqueue - enqueues background jobs

## Verification
- Run: `uv run pytest`
