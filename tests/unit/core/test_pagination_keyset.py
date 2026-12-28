"""Unit tests for keyset (cursor) pagination helpers — core/pagination.py (P-M2).

Covers the cursor round-trip contract, malformed-cursor rejection, the
strict-keyset WHERE clause shape, and the keyset response envelope.
"""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from src.app.core.pagination import (
    MAX_CURSOR_LENGTH,
    CursorPaginationParams,
    build_keyset_response,
    cursor_pagination_dependency,
    decode_keyset_cursor,
    encode_keyset_cursor,
    get_cursor_pagination_params,
    keyset_pagination_clause,
    paginate_keyset,
)
from src.app.modules.users.models import User


def _ts(minutes: int) -> datetime:
    return datetime(2026, 9, 7, 12, minutes, 0, tzinfo=UTC)


class TestCursorRoundTrip:
    """Opaque cursor encode/decode contract."""

    def test_int_id_round_trip(self) -> None:
        cursor = encode_keyset_cursor(_ts(0), 42)
        created_at, row_id = decode_keyset_cursor(cursor)
        assert created_at == _ts(0)
        # numeric ids decode as ints so they bind against Integer columns
        assert row_id == 42
        assert isinstance(row_id, int)

    def test_str_id_round_trip(self) -> None:
        cursor = encode_keyset_cursor(_ts(30), "a1b2c3")
        created_at, row_id = decode_keyset_cursor(cursor)
        assert created_at == _ts(30)
        assert row_id == "a1b2c3"

    def test_cursor_is_opaque_base64(self) -> None:
        """The token must not leak a client-visible format contract."""
        cursor = encode_keyset_cursor(_ts(0), 7)
        assert "|" not in cursor
        assert " " not in cursor
        # URL-safe alphabet only
        import base64 as b64

        b64.urlsafe_b64decode(cursor.encode("ascii"))  # does not raise

    @pytest.mark.parametrize(
        "bad",
        [
            "!!!not-base64!!!",
            "",  # empty
            "bm90LXBpcGV8ZGVsaW1pdGVy",  # "not-pipe|delimited" in base64
            "YWJj!ZGVm",  # non-base64 character smuggled inside token
            "A" * (MAX_CURSOR_LENGTH + 1),  # exceeds MAX_CURSOR_LENGTH
        ],
    )
    def test_malformed_cursor_raises_value_error(self, bad: str) -> None:
        with pytest.raises(ValueError):
            decode_keyset_cursor(bad)


class TestKeysetClause:
    """The strict-keyset WHERE clause for (created_at DESC, id DESC) paging."""

    def test_clause_renders_rowrange_seek(self) -> None:
        from sqlalchemy.dialects import postgresql, sqlite

        cursor = (_ts(0), 10)
        clause = keyset_pagination_clause(User.created_at, User.id, cursor)
        pg_sql = str(select(User).where(clause).compile(dialect=postgresql.dialect()))
        sqlite_sql = str(select(User).where(clause).compile(dialect=sqlite.dialect()))
        assert "(users.created_at, users.id) < (" in pg_sql
        assert "(users.created_at, users.id) < (?, ?)" in sqlite_sql

    def test_clause_equality_tiebreak_on_id(self) -> None:
        """Row-value tuple comparison disambiguates equal timestamps via id."""
        from sqlalchemy.dialects import postgresql

        cursor = (_ts(0), 10)
        compiled = select(User).where(keyset_pagination_clause(User.created_at, User.id, cursor)).compile(
            dialect=postgresql.dialect()
        )
        assert "(users.created_at, users.id) <" in str(compiled)
        assert _ts(0) in compiled.params.values()
        assert 10 in compiled.params.values()

    def test_int64_overflow_cursor_id_raises_value_error(self) -> None:
        """Oversized integer cursor IDs fail as ValueError (422), never asyncpg DataError (500)."""
        with pytest.raises(ValueError, match="Malformed keyset cursor id"):
            keyset_pagination_clause(User.created_at, User.id, (_ts(0), 1 << 63))

    def test_sqlite_runtime_tuple_seek_walks_equal_timestamp_ties(self) -> None:
        """Verify SQLite executes the row-value tuple comparison accurately over ties."""
        from datetime import timedelta

        from sqlalchemy import DateTime, Integer, String, create_engine
        from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

        class _LocalBase(DeclarativeBase):
            pass

        class _Item(_LocalBase):
            __tablename__ = "keyset_items"
            id: Mapped[int] = mapped_column(Integer, primary_key=True)
            label: Mapped[str] = mapped_column(String(32), nullable=False)
            created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

        engine = create_engine("sqlite:///:memory:")
        _LocalBase.metadata.create_all(engine)
        with Session(engine) as session:
            for i in range(1, 5):
                session.add(_Item(id=i, label=f"tie-{i}", created_at=_ts(10)))
            session.add(_Item(id=99, label="older", created_at=_ts(10) - timedelta(seconds=1)))
            session.commit()

            seen: list[int] = []
            cursor: str | None = None
            hops = 0
            for _ in range(10):
                hops += 1
                stmt, _ = paginate_keyset(select(_Item), _Item.created_at, _Item.id, cursor, 2)
                rows = list(session.scalars(stmt).all())
                page = build_keyset_response(
                    rows, 2, get_created_at=lambda r: r.created_at, get_id=lambda r: r.id
                )
                seen.extend(r.id for r in page["items"])
                if not page["has_next"]:
                    break
                cursor = page["next_cursor"]

            assert seen == [4, 3, 2, 1, 99]
            assert hops == 3


class TestCursorPaginationDependency:
    """Cached cursor_pagination_dependency decodes and coerces cursors into 422 centrally."""

    def test_factory_is_cached_and_exposes_default_alias(self) -> None:
        from uuid import UUID

        assert cursor_pagination_dependency() is get_cursor_pagination_params
        assert cursor_pagination_dependency(id_type=UUID) is cursor_pagination_dependency(id_type=UUID)
        assert cursor_pagination_dependency(id_type=UUID) is not cursor_pagination_dependency(id_type=int)

    def test_valid_uuid_cursor_decodes_to_uuid(self) -> None:
        from uuid import UUID, uuid4

        dep = cursor_pagination_dependency(id_type=UUID)
        row_id = uuid4()
        token = encode_keyset_cursor(_ts(5), row_id)
        params = dep(cursor=token, limit=15)
        assert isinstance(params, CursorPaginationParams)
        assert params.cursor == token
        assert params.limit == 15
        assert params.decoded == (_ts(5), row_id)

    def test_malformed_or_wrong_type_cursor_raises_unprocessable(self) -> None:
        from uuid import UUID

        from src.app.shared.exceptions import UnprocessableRequestError

        uuid_dep = cursor_pagination_dependency(id_type=UUID)
        int_dep = cursor_pagination_dependency(id_type=int)

        with pytest.raises(UnprocessableRequestError):
            uuid_dep(cursor="!!!not-base64!!!", limit=10)
        with pytest.raises(UnprocessableRequestError):
            uuid_dep(cursor=encode_keyset_cursor(_ts(5), 42), limit=10)
        with pytest.raises(UnprocessableRequestError):
            int_dep(cursor=encode_keyset_cursor(_ts(5), 1 << 63), limit=10)


class TestPaginateKeyset:
    """Statement assembly: WHERE composition, ordering, limit."""

    def test_no_cursor_orders_desc_and_limits(self) -> None:
        stmt, decoded = paginate_keyset(select(User), User.created_at, User.id, None, 10)
        compiled = str(stmt)
        assert "ORDER BY" in compiled
        assert "DESC" in compiled
        assert "LIMIT 10" in compiled or "LIMIT :param" in compiled or "LIMIT" in compiled
        assert decoded is None

    def test_cursor_adds_where_clause(self) -> None:
        cursor = encode_keyset_cursor(_ts(0), 10)
        stmt, decoded = paginate_keyset(select(User), User.created_at, User.id, cursor, 5)
        assert decoded is not None
        assert decoded[1] == 10
        assert "WHERE" in str(stmt)

    def test_cursor_composes_onto_existing_filters(self) -> None:
        base = select(User).where(User.is_deleted.is_(False))
        cursor = encode_keyset_cursor(_ts(0), 10)
        stmt, _ = paginate_keyset(base, User.created_at, User.id, cursor, 5)
        assert "is_deleted" in str(stmt)


class TestBuildKeysetResponse:
    """The keyset envelope: lookahead limit+1 makes has_next exact (F-21)."""

    def test_lookahead_page_yields_next_cursor_and_slices_to_limit(self) -> None:
        items = [{"id": i, "created_at": _ts(0)} for i in range(11)]
        resp = build_keyset_response(
            items,
            10,
            get_created_at=lambda r: r["created_at"],
            get_id=lambda r: r["id"],
        )
        assert len(resp["items"]) == 10
        assert resp["has_next"] is True
        created_at, row_id = decode_keyset_cursor(resp["next_cursor"])
        assert (created_at, row_id) == (_ts(0), 9)

    def test_exact_limit_rows_without_lookahead_row_terminates_cleanly(self) -> None:
        """F-21 regression: exact-multiple final page reports has_next=False and next_cursor=None."""
        items = [{"id": i, "created_at": _ts(0)} for i in range(10)]
        resp = build_keyset_response(
            items,
            10,
            get_created_at=lambda r: r["created_at"],
            get_id=lambda r: r["id"],
        )
        assert len(resp["items"]) == 10
        assert resp["has_next"] is False
        assert resp["next_cursor"] is None

    def test_short_page_is_end_of_listing(self) -> None:
        items = [{"id": i, "created_at": _ts(0)} for i in range(3)]
        resp = build_keyset_response(
            items,
            10,
            get_created_at=lambda r: r["created_at"],
            get_id=lambda r: r["id"],
        )
        assert resp["has_next"] is False
        assert resp["next_cursor"] is None

    def test_envelope_has_no_total(self) -> None:
        """No total — counting the remaining set is the O(N) cost keyset avoids."""
        resp = build_keyset_response([], 10, get_created_at=lambda r: r, get_id=lambda r: r)
        assert "total" not in resp
        assert "page" not in resp


class TestUuidIdColumns:
    """A UUID primary key (audit_logs) must be bound as a UUID, not a string.

    The cursor is untyped by design, so ``decode_keyset_cursor`` hands back a
    string for a UUID id. ``PGUUID`` refuses to bind a ``str``, so the seek
    clause coerces the id to the COLUMN's own Python type.
    """

    def test_a_uuid_cursor_id_is_coerced_to_uuid(self) -> None:
        from uuid import uuid4

        from src.app.modules.audit_logs.models import AuditLog

        row_id = uuid4()
        cursor = encode_keyset_cursor(_ts(0), row_id)
        decoded = decode_keyset_cursor(cursor)
        assert decoded[1] == str(row_id), "the cursor itself stays an opaque string"

        clause = keyset_pagination_clause(AuditLog.created_at, AuditLog.id, decoded)
        assert clause is not None
        # The BOUND value is what matters: PGUUID's bind processor requires a
        # uuid.UUID, so a decoded string would raise at execute time.
        from uuid import UUID

        from sqlalchemy.dialects import postgresql

        compiled = select(AuditLog).where(clause).compile(dialect=postgresql.dialect())
        bound = [value for value in compiled.params.values() if isinstance(value, UUID)]
        assert bound == [row_id], "the seek bound a UUID, not the raw cursor string"

    def test_an_uncoercible_id_is_a_value_error(self) -> None:
        """A cursor minted against another table is malformed (422), not a 500."""
        from src.app.modules.audit_logs.models import AuditLog

        with pytest.raises(ValueError, match="Malformed keyset cursor id"):
            keyset_pagination_clause(AuditLog.created_at, AuditLog.id, (_ts(0), "not-a-uuid"))
