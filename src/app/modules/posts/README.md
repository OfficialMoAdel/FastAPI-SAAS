# posts

## Overview
Component package containing __init__.py, models.py, router.py, schemas.py, service.py.

## Interface
- __init__.py:__getattr__
- models.py:Post
- router.py:_require_post_owner
- router.py:get_post_service
- router.py:write_post
- router.py:read_posts
- router.py:read_post
- router.py:patch_post
- router.py:erase_post
- router.py:erase_db_post
- router.py:write_post [router.post('/by-user/{username}', response_model=PostRead, status_code=status.H]
- router.py:read_posts [router.get('/by-user/{username}', response_model=PaginatedListResponse[PostRead]]
- router.py:read_post [router.get('/by-user/{username}/{id}', response_model=PostRead)]
- router.py:patch_post [router.patch('/by-user/{username}/{id}', response_model=MessageResponse)]
- router.py:erase_post [router.delete('/by-user/{username}/{id}', status_code=status.HTTP_204_NO_CONTENT]
- router.py:erase_db_post [router.delete('/by-user/{username}/db/{id}', status_code=status.HTTP_204_NO_CONT]
- schemas.py:PostBase
- schemas.py:Post
- schemas.py:PostRead
- schemas.py:PostCreate
- schemas.py:PostCreateInternal
- schemas.py:PostUpdate
- schemas.py:PostUpdateInternal
- schemas.py:PostDelete
- service.py:PostService

## Invariants
- __init__.py: raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
- router.py: raise ForbiddenException()
- service.py: raise ForbiddenError("You do not have permission to modify this post.")
- service.py: raise ForbiddenError("You do not have permission to modify this post.") from None
- service.py: raise ModelNotFoundError("Post", "new")
- service.py: raise ModelNotFoundError("Post", post_id)
- service.py: raise ``ForbiddenError`` for a non-owner, so a same-tenant peer could tell

## Side Effects
- router.py: imports fastapi - FastAPI routing/middleware/response handling
- models.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session

## Verification
- Run: `uv run pytest`
