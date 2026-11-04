# admin

## Overview
Component package containing __init__.py, circuit_breakers.py, jobs.py.

## Interface
- circuit_breakers.py:get_health_summary
- circuit_breakers.py:get_circuit_breaker
- circuit_breakers.py:reset_circuit_breaker
- circuit_breakers.py:reset_all_circuit_breakers
- circuit_breakers.py:get_health_summary [router.get('/', response_model=dict[str, Any])]
- circuit_breakers.py:get_circuit_breaker [router.get('/{name}', response_model=dict[str, Any])]
- circuit_breakers.py:reset_circuit_breaker [router.post('/{name}/reset', response_model=CircuitBreakerResetResponse)]
- circuit_breakers.py:reset_all_circuit_breakers [router.post('/reset-all', response_model=CircuitBreakerResetAllResponse)]
- jobs.py:get_jobs_summary
- jobs.py:get_jobs_metrics
- jobs.py:get_job_status
- jobs.py:get_dlq_items
- jobs.py:clear_dlq
- jobs.py:get_jobs_summary [router.get('/summary', response_model=JobSummaryResponse)]
- jobs.py:get_jobs_metrics [router.get('/metrics', response_model=JobMetricsResponse)]
- jobs.py:get_job_status [router.get('/status/{job_id}', response_model=JobStatusResponse)]
- jobs.py:get_dlq_items [router.get('/dlq', response_model=list[DLQItemResponse])]
- jobs.py:clear_dlq [router.delete('/dlq', status_code=status.HTTP_204_NO_CONTENT)]

## Invariants
- circuit_breakers.py: raise HTTPException(
- jobs.py: raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Job {job_id} not found")
- jobs.py: raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=job_data["error"])
- jobs.py: raise HTTPException(

## Side Effects
- circuit_breakers.py: imports fastapi - FastAPI routing/middleware/response handling

## Verification
- Run: `uv run pytest`
