"""Unit tests for HTTP Idempotency-Key validation, canonical hashing, and external key derivation."""

from __future__ import annotations

from uuid import uuid4

import pytest

from src.app.core.idempotency.hashing import (
    canonical_request_hash,
    derive_external_idempotency_key,
    normalize_route_path,
    validate_idempotency_key,
)
from src.app.shared.exceptions import IdempotencyKeyInvalidError


class TestValidateIdempotencyKey:
    @pytest.mark.parametrize(
        "valid_key",
        [
            "0194b7f8-1234-7000-8000-abcdef012345",
            "chk_01J8Z9Y7X6W5V4U3T2S1R0Q9P8",
            "tenant:order:2026.12.27-1",
            "a",
            "k" * 255,
        ],
    )
    def test_accepts_valid_keys(self, valid_key: str) -> None:
        assert validate_idempotency_key(valid_key) == valid_key

    @pytest.mark.parametrize(
        "invalid_key",
        [
            "",
            " ",
            " leading",
            "trailing ",
            "has space",
            "line\nbreak",
            "null\x00byte",
            "slash/not/allowed",
            "k" * 256,
        ],
    )
    def test_rejects_invalid_keys(self, invalid_key: str) -> None:
        with pytest.raises(IdempotencyKeyInvalidError) as exc_info:
            validate_idempotency_key(invalid_key)
        assert exc_info.value.resolve_http_status() == 400
        assert exc_info.value.http_details() is None


class TestCanonicalRequestHash:
    def test_json_key_order_invariance(self) -> None:
        h1 = canonical_request_hash(
            method="POST",
            path="/api/v1/billing/plans",
            body=b'{"a":1,"nested":{"y":2,"x":3},"b":2}',
        )
        h2 = canonical_request_hash(
            method="post",
            path="/api/v1/billing/plans/",
            body=b'{"b": 2, "nested": {"x": 3, "y": 2}, "a": 1}',
        )
        assert h1 == h2
        assert len(h1) == 64

    def test_exclude_body_fields_matches_header_vs_body_checkout(self) -> None:
        h_body = canonical_request_hash(
            method="POST",
            path="/api/v1/billing/checkout",
            body=b'{"plan_id":1,"billing_interval":"monthly","idempotency_key":"k-123"}',
            exclude_body_fields=("idempotency_key",),
        )
        h_header = canonical_request_hash(
            method="POST",
            path="/api/v1/billing/checkout",
            body=b'{"billing_interval":"monthly","plan_id":1}',
            exclude_body_fields=("idempotency_key",),
        )
        assert h_body == h_header

    def test_query_param_sorting(self) -> None:
        h1 = canonical_request_hash(
            method="POST",
            path="/api/v1/billing/products",
            query_items=[("b", "2"), ("a", "1"), ("a", "0")],
            body=b'{"name":"pro"}',
        )
        h2 = canonical_request_hash(
            method="POST",
            path="/api/v1/billing/products",
            query_items=[("a", "0"), ("b", "2"), ("a", "1")],
            body=b'{"name":"pro"}',
        )
        assert h1 == h2

    def test_path_param_differentiation(self) -> None:
        h1 = canonical_request_hash(
            method="POST",
            path="/api/v1/billing/products/42/pricing",
            body=b'{"amount_cents":1000}',
        )
        h2 = canonical_request_hash(
            method="POST",
            path="/api/v1/billing/products/43/pricing",
            body=b'{"amount_cents":1000}',
        )
        assert h1 != h2

    def test_non_json_fallback(self) -> None:
        h1 = canonical_request_hash(method="POST", path="/x", body=b"raw-bytes-1")
        h2 = canonical_request_hash(method="POST", path="/x", body=b"raw-bytes-2")
        assert h1 != h2
        assert normalize_route_path("/") == "/"


class TestDeriveExternalIdempotencyKey:
    def test_deterministic_and_isolated_by_tenant_user_route_and_key(self) -> None:
        t1, t2 = uuid4(), uuid4()
        k1 = derive_external_idempotency_key(
            prefix="co",
            tenant_id=t1,
            user_id=10,
            http_method="POST",
            route_path="/api/v1/billing/checkout",
            key="order-1",
        )
        k1_again = derive_external_idempotency_key(
            prefix="co",
            tenant_id=t1,
            user_id=10,
            http_method="post",
            route_path="/api/v1/billing/checkout/",
            key="order-1",
        )
        k_other_user = derive_external_idempotency_key(
            prefix="co",
            tenant_id=t1,
            user_id=11,
            http_method="POST",
            route_path="/api/v1/billing/checkout",
            key="order-1",
        )
        k_other_tenant = derive_external_idempotency_key(
            prefix="co",
            tenant_id=t2,
            user_id=10,
            http_method="POST",
            route_path="/api/v1/billing/checkout",
            key="order-1",
        )
        assert k1 == k1_again
        assert k1.startswith("co_")
        assert len(k1) == 51
        assert k1 != k_other_user
        assert k1 != k_other_tenant
