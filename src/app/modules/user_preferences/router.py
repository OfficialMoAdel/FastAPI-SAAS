"""Router for user preferences endpoints.

Task: T091 [US9] Create router with GET/PATCH /user/me/preferences
Task: T097 [US10] Add PATCH /user/me/image endpoint
Task: T098 [US10] Add DELETE /user/me/image endpoint
"""

from fastapi import APIRouter, Depends, File, Response, UploadFile, status

from src.app.api.deps import RequestContextDep
from src.app.modules.user_preferences.schemas import (
    ImageUploadResponse,
    UserPreferencesResponse,
    UserPreferencesUpdate,
)
from src.app.modules.user_preferences.service import PreferencesService, get_preferences_service

router = APIRouter(prefix="/user/me", tags=["user"])
avatar_router = APIRouter(prefix="/users", tags=["user"])

_AVATAR_HEADERS = {
    "Content-Disposition": "inline",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "private, max-age=3600",
}


@router.get("/preferences", response_model=UserPreferencesResponse)
async def get_preferences(
    ctx: RequestContextDep,
    service: PreferencesService = Depends(get_preferences_service),
) -> UserPreferencesResponse:
    """Get current user's preferences.

    Returns stored user preferences or read-only defaults when no record exists yet
    (no database row is created on GET).
    """
    result = await service.get_preferences(
        db=ctx.db,
        user_id=ctx.user_id,
    )
    return UserPreferencesResponse(**result)


@router.patch("/preferences", response_model=UserPreferencesResponse)
async def update_preferences(
    updates: UserPreferencesUpdate,
    ctx: RequestContextDep,
    service: PreferencesService = Depends(get_preferences_service),
) -> UserPreferencesResponse:
    """Update current user's preferences.

    Only provided fields are updated; others remain unchanged.
    """
    result = await service.update_preferences(
        db=ctx.db,
        user_id=ctx.user_id,
        updates=updates,
    )
    return UserPreferencesResponse(**result)


@router.patch("/image", response_model=ImageUploadResponse, form_limits={"max_files": 1})
async def upload_profile_image(
    ctx: RequestContextDep,
    file: UploadFile = File(...),
    service: PreferencesService = Depends(get_preferences_service),
):
    """Upload profile image.

    Uploads image to storage and updates user profile URL.
    Returns the new image URL.
    """
    result = await service.upload_profile_image(
        db=ctx.db,
        user_id=ctx.user_id,
        file=file,
    )
    return ImageUploadResponse(**result)


@router.get("/image", response_class=Response)
async def get_my_profile_image(
    ctx: RequestContextDep,
    service: PreferencesService = Depends(get_preferences_service),
) -> Response:
    """Stream the authenticated user's profile image inline with verified raster MIME type (P0-C 27.1)."""
    # Wave 2 P2-17 (R2-31): Enforce the same 403 no-tenant contract as get_user_avatar.
    ctx.require_tenant()
    data, mime_type = await service.get_profile_image(db=ctx.db, user_id=ctx.user_id)
    return Response(content=data, media_type=mime_type, headers=_AVATAR_HEADERS)


@avatar_router.get("/{user_id}/avatar", response_class=Response)
async def get_user_avatar(
    user_id: int,
    ctx: RequestContextDep,
    service: PreferencesService = Depends(get_preferences_service),
) -> Response:
    """Serve a co-tenant user's avatar inline with verified raster MIME type (P0-C 27.1 / P1-2).

    Co-tenant avatar visibility is intentional for workspace member UIs; callers
    must hold an active tenant context and targets outside the caller's tenant
    receive 404 (no cross-tenant existence oracle).
    """
    ctx.require_tenant()
    data, mime_type = await service.get_profile_image(db=ctx.db, user_id=user_id)
    return Response(content=data, media_type=mime_type, headers=_AVATAR_HEADERS)


@router.delete("/image", status_code=status.HTTP_204_NO_CONTENT)
async def delete_profile_image(
    ctx: RequestContextDep,
    service: PreferencesService = Depends(get_preferences_service),
):
    """Delete profile image.

    Removes image from storage and clears user profile URL.
    """
    await service.delete_profile_image(
        db=ctx.db,
        user_id=ctx.user_id,
    )
