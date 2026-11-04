# tasks

## Overview
Component package containing __init__.py, router.py, schemas.py, service.py.

## Interface
- __init__.py:__getattr__
- router.py:create_task
- router.py:get_task
- router.py:create_task [router.post('/task', response_model=Job, status_code=status.HTTP_201_CREATED, de]
- router.py:get_task [router.get('/task/{task_id}', response_model=TaskStatus, dependencies=_TASK_PERM]
- schemas.py:Job
- schemas.py:TaskCreate
- schemas.py:TaskStatus
- service.py:QueueUnavailableError
- service.py:TaskService

## Invariants
- __init__.py: raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
- router.py:_TASK_PERMISSION = [Depends(requires_permission(Permission.TASKS_MANAGE))]
- router.py: raise ModelNotFoundError("Task", task_id)
- schemas.py:MAX_TASK_MESSAGE_LENGTH = 4096
- service.py: raise DomainValidationError("Task message cannot be empty")
- service.py: raise QueueUnavailableError("Queue is not available")

## Side Effects
- service.py: imports arq - ARQ job queue publish/enqueue
- router.py: imports fastapi - FastAPI routing/middleware/response handling
- router.py: uses enqueue - enqueues background jobs

## Verification
- Run: `uv run pytest`
