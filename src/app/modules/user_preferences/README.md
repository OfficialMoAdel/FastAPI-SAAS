# user_preferences

## Overview
Component package containing __init__.py, crud.py, models.py, protocols.py, router.py, schemas.py, service.py.

## Interface
- __init__.py:__getattr__
- crud.py:CRUDUserPreferences
- models.py:UserPreferences
- protocols.py:ProfileImageStore
- router.py:get_preferences
- router.py:update_preferences
- router.py:upload_profile_image
- router.py:delete_profile_image
- router.py:get_preferences [router.get('/preferences', response_model=UserPreferencesResponse)]
- router.py:update_preferences [router.patch('/preferences', response_model=UserPreferencesResponse)]
- router.py:upload_profile_image [router.patch('/image', response_model=ImageUploadResponse)]
- router.py:delete_profile_image [router.delete('/image', status_code=status.HTTP_204_NO_CONTENT)]
- schemas.py:ThemeOption
- schemas.py:UserPreferencesUpdate
- schemas.py:UserPreferencesResponse
- schemas.py:UserPreferencesCreate
- schemas.py:UserPreferencesRead
- schemas.py:UserPreferencesUpdateInternal
- schemas.py:UserPreferencesDeleteInternal
- schemas.py:ImageUploadResponse
- service.py:_profile_key_from_url
- service.py:_delete_object_quietly
- service.py:_build_preferences_response
- service.py:_resolve_image_store
- service.py:PreferenceStorageError
- service.py:PreferencesService
- service.py:get_preferences_service

## Invariants
- __init__.py: raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
- crud.py:NULLABLE_PREFERENCE_COLUMNS
- models.py:DEFAULT_PREFERENCES = {'theme': 'system', 'language': 'en', 'email_notifications':
- models.py:DEFAULT_NOTIFICATION_PREFERENCES
- schemas.py: raise ValueError("Timezone cannot be empty")
- schemas.py: raise ValueError(
- schemas.py: raise ValueError("quiet_hours_start and quiet_hours_end cannot be equal")
- service.py:ALLOWED_IMAGE_TYPES = {'image/jpeg', 'image/png', 'image/gif', 'image/webp'}
- service.py:MAX_IMAGE_SIZE_BYTES = 5 * 1024 * 1024
- service.py:_PROFILE_KEY_MARKER = 'users/{user_id}/profile.'
- service.py:_NOTIFICATION_ALIASES
- service.py: raise ValidationError(f"Invalid file type '{file.content_type}'. Allowed: {', '.join(ALLOWED_IMAGE_TYPES)}")
- service.py: raise ValidationError(
- service.py: raise ModelNotFoundError("User", user_id)
- service.py: raise PreferenceStorageError("upload", "Tenant context not available")
- service.py: raise ValidationError("Unsupported image extension")
- service.py: raise PreferenceStorageError("upload", result.error or "Unknown error")
- service.py: raise PreferenceStorageError("delete", "Tenant context not available")

## Side Effects
- router.py: imports fastapi - FastAPI routing/middleware/response handling
- crud.py: imports sqlalchemy - database access via SQLAlchemy/SQLAlchemy async session
- crud.py: uses .commit( - commits database transactions

## Verification
- Run: `uv run pytest`
