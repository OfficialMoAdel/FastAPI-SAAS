"""Database-specific circuit breaker with fallback strategies."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.exc import (
    DisconnectionError,
    OperationalError,
)
from sqlalchemy.exc import (
    TimeoutError as SQLAlchemyTimeoutError,
)

from src.app.core.logger import get_logger
from src.app.core.resilience.registry import ServiceType, create_circuit_breaker
from src.app.core.utils.circuit_breaker import CircuitState
from src.app.shared.exceptions import ServiceUnavailableError

logger = get_logger(__name__)

# Infrastructure errors that indicate DB outage/unavailability.
# DBAPIError is intentionally excluded: it is the base for IntegrityError /
# DataError / ProgrammingError which are business-logic errors and must NOT
# trip the circuit breaker (otherwise duplicate-key / validation errors would
# open the circuit under load).
DB_INFRASTRUCTURE_ERRORS = (
    OperationalError,
    SQLAlchemyTimeoutError,
    DisconnectionError,
    asyncio.TimeoutError,
    ConnectionError,
    OSError,
)

# Create database circuit breaker with tuned thresholds for critical service stability
db_circuit = create_circuit_breaker(
    name="database",
    failure_threshold=5,  # Tuned for production stability against transient spikes
    recovery_timeout=30.0,  # Shorter timeout for DB recovery
    success_threshold=2,
    service_type=ServiceType.DATABASE,
    description="Database connection circuit breaker",
)


@asynccontextmanager
async def db_circuit_guard() -> AsyncIterator[None]:
    """Async context manager that protects database operations with the circuit breaker.

    Checks if the database circuit breaker is OPEN before executing the wrapped code.
    If OPEN, raises ServiceUnavailableError (which the central handler maps to
    HTTP 503) to fail fast without overloading the struggling database.

    P1-10: this used to raise ``fastapi.HTTPException`` directly. That is an
    HTTP response object escaping below the transport layer, and the ARQ
    worker reaches this guard with no request in scope — where
    ``create_error_response`` never runs, so DB degradation surfaced as a
    silent DLQ entry instead of a visible failure. The domain exception keeps
    the wire shape identical for HTTP callers while being a handled error for
    queue consumers.

    Only records failures for actual database infrastructure/connection errors
    (timeouts, operational errors, disconnections), ignoring business logic
    errors (IntegrityError, ModelNotFoundError, validation errors).

    Probe ownership: the HALF_OPEN admission goes through
    ``allow_single_flight_with_claim``, which returns the LEASE this call
    claimed (or ``None`` when it claimed nothing). Every exit path releases
    only that lease. The previous implementation cleared the probe flag
    unconditionally, so a call admitted while CLOSED that later raised a
    business error wiped the claim of the caller that actually owned the
    probe — and a second probe was then admitted against a recovering
    database.
    """
    # Fast path: CLOSED admits without the lock and owns no lease. This guard
    # wraps every DB operation, so the lock-free CLOSED read matters. Every
    # other state goes through the gate, which returns the lease.
    if db_circuit.state == CircuitState.CLOSED:
        allowed, probe_token = True, None
    else:
        allowed, probe_token = await db_circuit.allow_single_flight_with_claim()

    if not allowed:
        # Distinguish the two rejections for the operator: OPEN is "the
        # dependency is failing", HALF_OPEN-with-probe-taken is "a recovery
        # probe is already in flight". The state is re-read here only for the
        # message; admission was already decided above.
        if db_circuit.state == CircuitState.OPEN:
            logger.warning("Database circuit OPEN, blocking database operation")
            raise ServiceUnavailableError(
                "Database service temporarily degraded due to high failure rate. Please retry later."
            )
        raise ServiceUnavailableError("Database service temporarily degraded. Probing recovery.")

    if probe_token is not None:
        logger.debug("Database circuit HALF_OPEN — allowing test request")

    try:
        yield
        await db_circuit.record_success(probe_token)
    except DB_INFRASTRUCTURE_ERRORS as e:
        await db_circuit.record_failure(e, probe_token)
        logger.error(
            "Database infrastructure failure recorded on circuit breaker",
            error=str(e),
            error_type=type(e).__name__,
            circuit_state=db_circuit.state.value,
        )
        raise
    except Exception:
        # Business errors (IntegrityError, 404s, validation) do not trip
        # the DB circuit breaker, but MUST release the HALF_OPEN probe flag
        # so the next recovery window can actually probe (otherwise wedge).
        # Only a call that claimed the lease releases it.
        if probe_token is not None:
            # P2-2: Release probe synchronously without an await point so a
            # cancellation during error handling cannot leak the HALF_OPEN lease.
            db_circuit.release_probe(probe_token)
        raise
    except BaseException:
        # D6: a CANCELLED operation is a BaseException, so the arm above
        # never runs and the HALF_OPEN probe slot would stay claimed for the
        # life of the process. Every later HALF_OPEN caller would then be
        # rejected with ServiceUnavailableError — 503 for ALL database
        # traffic until the breaker is reset or the process restarts. A
        # client disconnect or a request timeout is enough to trigger it.
        if probe_token is not None:
            # P1-C (36.3): Release probe synchronously without an await point so
            # a second cancellation cannot wedge db_circuit in HALF_OPEN.
            db_circuit.release_probe(probe_token)
        raise
