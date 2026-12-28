"""Email template validation, SandboxedEnvironment rendering, and tenant override CRUD (P4.2.1)."""

from __future__ import annotations

import asyncio
import hashlib
import sys
from pathlib import Path
from typing import Any
from uuid import UUID

from jinja2 import FileSystemLoader, Template, TemplateError, TemplateNotFound, TemplateSyntaxError, meta
from jinja2.sandbox import SandboxedEnvironment
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.app.core.db.scoped import execute_scoped
from src.app.core.pagination import validate_offset_limit
from src.app.core.tenancy.scope import ExplicitTenant
from src.app.modules.notifications.models import EmailTemplateOverride
from src.app.modules.notifications.template_cache import (
    get_cached_template,
    invalidate_template_cache,
    store_cached_template,
)
from src.app.shared.exceptions import ValidationError

logger = get_logger(__name__)

AUTH_CRITICAL_TEMPLATES: frozenset[str] = frozenset(
    {
        "email_verification",
        "invitation",
        "magic_link",
        "password_reset",
    }
)

# P1-B (28.4): Mandatory placeholders for auth-critical email overrides so a
# tenant override cannot silently drop verification/reset/invite links.
CRITICAL_TEMPLATE_REQUIRED_PLACEHOLDERS: dict[str, tuple[str, ...]] = {
    "email_verification": ("verification_link",),
    "invitation": ("invite_url",),
    "magic_link": ("magic_link_url",),
    "password_reset": ("reset_link",),
}

_NUMERIC_TEMPLATE_SAMPLE_VARS: frozenset[str] = frozenset(
    {
        "expires_hours",
        "valid_minutes",
        "expiry_minutes",
        "count",
        "days",
        "hours",
        "minutes",
        "amount",
        "attempts",
        "max_attempts",
    }
)

# Validated at boot so missing or syntax-broken built-in templates fail fast.
REQUIRED_EMAIL_TEMPLATES: frozenset[str] = AUTH_CRITICAL_TEMPLATES | frozenset(
    {
        "welcome",
        "email_changed",
        "password_changed",
        "two_factor_code",
        "webhook_failed",
        "invitation",
    }
)

TEMPLATE_DIR = Path(__file__).parent.parent.parent / "templates" / "email"
# SandboxedEnvironment prevents SSTI from tenant-supplied template overrides.
jinja_env = SandboxedEnvironment(loader=FileSystemLoader(str(TEMPLATE_DIR)), autoescape=True)

# Content-hash-keyed compiled-template cache (FIFO bounded).
_MAX_CACHED_TEMPLATES = 256
_COMPILED_TEMPLATE_CACHE: dict[str, Template] = {}


def _svc_attr(name: str, default: Any) -> Any:
    """Resolve seam via notifications.service when loaded so test patches remain transparent."""
    mod = sys.modules.get("src.app.modules.notifications.service")
    return getattr(mod, name, default) if mod is not None else default


def validate_required_email_templates() -> list[str]:
    """Verify every built-in email template exists and compiles in ``jinja_env``."""
    env = _svc_attr("jinja_env", jinja_env)
    validated: list[str] = []
    missing_or_broken: list[str] = []
    for name in sorted(REQUIRED_EMAIL_TEMPLATES):
        filename = f"{name}.html.jinja2"
        try:
            env.get_template(filename)
            validated.append(filename)
        except (TemplateNotFound, TemplateError, OSError) as exc:
            missing_or_broken.append(f"{filename}: {exc}")
    if missing_or_broken:
        raise ValueError("Required email templates missing or invalid: " + "; ".join(missing_or_broken))
    return validated


def validate_subject_override(subject_override: str | None) -> None:
    """Reject CR/LF header injection in email subject overrides (P1-B 28.4)."""
    if subject_override is not None and ("\r" in subject_override or "\n" in subject_override):
        raise ValidationError("subject_override must not contain CR or LF characters")


def validate_override_content(template_name: str, content: str) -> None:
    """Compile-check a tenant template override in the sandboxed environment before persistence."""
    env = _svc_attr("jinja_env", jinja_env)
    log = _svc_attr("logger", logger)
    try:
        parsed_ast = env.parse(content)
        compiled = env.from_string(content)
    except TemplateSyntaxError as exc:
        log.warning(
            "template_override_syntax_error",
            template_name=template_name,
            line=exc.lineno,
            error=str(exc),
        )
        raise ValidationError(
            f"Template override for '{template_name}' is not valid Jinja2: {exc.message} (line {exc.lineno})"
        ) from exc
    except Exception as exc:
        log.warning("template_override_compile_error", template_name=template_name, error=str(exc))
        raise ValidationError(
            f"Template override for '{template_name}' could not be compiled: {exc}"
        ) from exc

    required_vars = CRITICAL_TEMPLATE_REQUIRED_PLACEHOLDERS.get(template_name)
    if required_vars:
        undeclared = meta.find_undeclared_variables(parsed_ast)
        missing = [var for var in required_vars if var not in undeclared]
        if missing:
            raise ValidationError(
                f"Template override for auth-critical template '{template_name}' is missing required "
                f"placeholder(s): {', '.join(missing)}"
            )
        # Smoke-render inside sandbox to catch runtime/security errors before persisting (P1-10).
        # Supply type-appropriate sample values for known numeric placeholders so valid
        # arithmetic/comparisons (e.g. `expires_hours > 24`, `valid_minutes // 60`) pass,
        # and catch ArithmeticError/LookupError/RuntimeError so expressions like `{{ 1 // 0 }}`
        # return 422 ValidationError instead of escaping as 500.
        sample_ctx: dict[str, Any] = {
            var: (
                24
                if var in _NUMERIC_TEMPLATE_SAMPLE_VARS or var.endswith(("_hours", "_minutes", "_days", "_count"))
                else f"https://example.invalid/{var}"
            )
            for var in undeclared
        }
        try:
            compiled.render(**sample_ctx)
        except (
            TemplateError,
            ArithmeticError,
            TypeError,
            ValueError,
            AttributeError,
            LookupError,
            RuntimeError,
        ) as exc:
            log.warning("template_override_render_error", template_name=template_name, error=str(exc))
            raise ValidationError(
                f"Template override for '{template_name}' failed sandbox render check: {exc}"
            ) from exc


async def get_template_content(
    db: AsyncSession,
    tenant_id: UUID | None,
    template_name: str,
) -> tuple[str, str]:
    """Resolve ``(subject, raw_jinja_source)`` from cache, tenant override, or built-in template."""
    get_cached = _svc_attr("get_cached_template", get_cached_template)
    store_cached = _svc_attr("store_cached_template", store_cached_template)
    env = _svc_attr("jinja_env", jinja_env)
    log = _svc_attr("logger", logger)

    cached_content = await get_cached(tenant_id, template_name)
    if cached_content is not None:
        subject_cached, body_cached = cached_content
        return str(subject_cached), str(body_cached)

    override = None
    if tenant_id:
        query = select(EmailTemplateOverride).where(EmailTemplateOverride.template_name == template_name)
        result = await execute_scoped(
            query,
            db=db,
            model=EmailTemplateOverride,
            scope=ExplicitTenant(tenant_id, reason="legacy-criterion:EmailTemplateOverride"),
        )
        override = result.scalar_one_or_none()

    if override:
        log.info("using_template_override", tenant_id=str(tenant_id), template_name=template_name)
        data = (override.subject_override or template_name, override.content)
    else:
        try:
            to_thread = _svc_attr("asyncio", asyncio).to_thread
            template_file = f"{template_name}.html.jinja2"
            try:
                await to_thread(env.get_template, template_file)
            except TemplateNotFound:
                # Fall back to .html only when .html.jinja2 is genuinely absent.
                template_file = f"{template_name}.html"
                await to_thread(env.get_template, template_file)
            except Exception as e:  # noqa: BLE001 - re-raised as a domain ValueError
                raise ValueError(f"Template '{template_name}.html.jinja2' exists but failed to load: {e}") from e

            subject = template_name.replace("_", " ").title()
            assert env.loader is not None
            raw_source, _, _ = await to_thread(env.loader.get_source, env, template_file)
            data = (subject, raw_source)
        except ValueError:
            raise
        except Exception as e:
            log.error("template_load_failed", template_name=template_name, error=str(e))
            raise ValueError(f"Template '{template_name}' not found") from e

    await store_cached(tenant_id, template_name, data)
    return data


def render_template_source(template_content: str, context: dict[str, Any]) -> str:
    """Compile (via content-hash cache) and render a Jinja2 template in the sandbox.

    P1-E (42.3): Injects sensible base defaults (``app_name``, ``current_year``,
    ``subject``, ``tenant_name``) without overriding explicit caller-supplied values.
    """
    from datetime import UTC, datetime

    from src.app.core.config import settings

    env = _svc_attr("jinja_env", jinja_env)
    compiled_cache: dict[str, Template] = _svc_attr("_COMPILED_TEMPLATE_CACHE", _COMPILED_TEMPLATE_CACHE)
    max_cached: int = _svc_attr("_MAX_CACHED_TEMPLATES", _MAX_CACHED_TEMPLATES)

    app_name = settings.app.APP_NAME or "Application"
    defaults: dict[str, Any] = {
        "app_name": app_name,
        "tenant_name": app_name,
        "current_year": datetime.now(UTC).year,
        "subject": app_name,
    }
    merged_context = {**defaults, **context}

    cache_key = hashlib.sha256(template_content.encode("utf-8")).hexdigest()
    template = compiled_cache.get(cache_key)
    if template is None:
        template = env.from_string(template_content)
        if len(compiled_cache) >= max_cached:
            compiled_cache.pop(next(iter(compiled_cache)))
        compiled_cache[cache_key] = template
    return template.render(**merged_context)


async def list_template_overrides(
    db: AsyncSession, tenant_id: UUID, limit: int = 100, offset: int = 0
) -> list[EmailTemplateOverride]:
    """List all email template overrides for a tenant."""
    validate_offset_limit(offset, limit)
    query = (
        select(EmailTemplateOverride)
        .order_by(EmailTemplateOverride.created_at.desc(), EmailTemplateOverride.id.desc())
        .limit(limit)
        .offset(offset)
    )
    result = await execute_scoped(
        query,
        db=db,
        model=EmailTemplateOverride,
        scope=ExplicitTenant(tenant_id, reason="legacy-criterion:EmailTemplateOverride"),
    )
    return list(result.scalars().all())


async def upsert_template_override(
    db: AsyncSession,
    tenant_id: UUID,
    template_name: str,
    subject_override: str | None,
    content: str,
) -> EmailTemplateOverride:
    """Compile-validate and create or update a tenant email template override."""
    invalidate_cache = _svc_attr("invalidate_template_cache", invalidate_template_cache)
    validate_subject_override(subject_override)
    validate_override_content(template_name, content)

    query = select(EmailTemplateOverride).where(EmailTemplateOverride.template_name == template_name)
    result = await execute_scoped(
        query,
        db=db,
        model=EmailTemplateOverride,
        scope=ExplicitTenant(tenant_id, reason="legacy-criterion:EmailTemplateOverride"),
    )
    existing: EmailTemplateOverride | None = result.scalar_one_or_none()

    if existing:
        existing.subject_override = subject_override
        existing.content = content
        await db.commit()
        await db.refresh(existing)
        await invalidate_cache(tenant_id, template_name)
        return existing

    override = EmailTemplateOverride(
        tenant_id=tenant_id,
        template_name=template_name,
        subject_override=subject_override,
        content=content,
    )
    db.add(override)
    try:
        await db.commit()
    except IntegrityError:
        # P1-B (28.4): Concurrent insert race on (tenant_id, template_name) —
        # rollback and update the winning row instead of returning 500.
        await db.rollback()
        retry_res = await execute_scoped(
            query,
            db=db,
            model=EmailTemplateOverride,
            scope=ExplicitTenant(tenant_id, reason="legacy-criterion:EmailTemplateOverride"),
        )
        existing_after_race: EmailTemplateOverride | None = retry_res.scalar_one_or_none()
        if existing_after_race is None:
            raise
        existing_after_race.subject_override = subject_override
        existing_after_race.content = content
        await db.commit()
        await db.refresh(existing_after_race)
        await invalidate_cache(tenant_id, template_name)
        return existing_after_race
    await db.refresh(override)
    await invalidate_cache(tenant_id, template_name)
    return override


async def delete_template_override(db: AsyncSession, tenant_id: UUID, template_name: str) -> bool:
    """Delete a tenant email template override; returns True if removed."""
    invalidate_cache = _svc_attr("invalidate_template_cache", invalidate_template_cache)
    query = select(EmailTemplateOverride).where(EmailTemplateOverride.template_name == template_name)
    result = await execute_scoped(
        query,
        db=db,
        model=EmailTemplateOverride,
        scope=ExplicitTenant(tenant_id, reason="legacy-criterion:EmailTemplateOverride"),
    )
    override = result.scalar_one_or_none()
    if not override:
        return False

    await db.delete(override)
    await db.commit()
    await invalidate_cache(tenant_id, template_name)
    return True


__all__ = [
    "AUTH_CRITICAL_TEMPLATES",
    "REQUIRED_EMAIL_TEMPLATES",
    "TEMPLATE_DIR",
    "_COMPILED_TEMPLATE_CACHE",
    "_MAX_CACHED_TEMPLATES",
    "delete_template_override",
    "get_template_content",
    "jinja_env",
    "list_template_overrides",
    "render_template_source",
    "upsert_template_override",
    "validate_override_content",
    "validate_required_email_templates",
    "validate_subject_override",
]
