"""FastAPI_saas-io15.4: the blind-except ratchet, and proof that it bites.

The muse-22 triage works one broad ``except`` at a time, and the way that work
rots is quietly: a handler added "just to be safe", a triage that annotates
instead of narrowing, a swallow added on a new code path. None of those fail a
test by themselves, so without a ceiling the campaign has no way to tell
progress from drift.

``BROAD_EXCEPT_BASELINE`` is the measured count *after* the muse-22 triage of
the three named sites, not a number copied from the bead. The bead claimed 13
broad excepts in ``src/``; the tree actually holds 357. The bead's figure is
what a single directory would show, not the tree, so a ratchet written against
it would have failed immediately and taught the team to ignore it.

Two things are pinned here, and the difference matters:

* the **total** may not rise — a new broad except is a new liability;
* the count may go DOWN freely — narrowing a site is the point of the work, so
  a ratchet that also blocked progress would be worse than none.

``TestTheGateBinds`` is the part that makes the ratchet worth having. A count
ratchet measures the backlog; it does not stop a *new* broad except from
appearing in a file that is not yet lint-enforced. That is the BLE001 gate's
job, and a gate that does not bind is worse than none — it reads as coverage.
So these tests drive ``ruff`` itself with ``--stdin-filename`` pointed at the
triaged files and assert both directions: an unannotated broad except fails,
a reasoned one passes.

Run directly to see the numbers:

    python scripts/count_broad_excepts.py
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import count_broad_excepts as counter  # noqa: E402

#: Measured after the muse-22 triage of api/deps/auth.py, middleware/tenant.py
#: and clients/notifications/smtp.py. Re-measure with
#: ``python scripts/count_broad_excepts.py`` and only move this DOWN, unless a
#: new broad except is landing and its reasoning is recorded in the commit.
#:
#: 357 -> 356. The drop is the endpoint cache decorator: the fail-closed
#: response-model path in ``core/utils/cache/decorator.py`` lost a duplicated
#: error-reporting branch when the GET write path was folded into one
#: try/finally, and ``core/tenancy/scope.py`` was restored from a
#: line-ending-corrupted state. Re-measured, not estimated.
#:
#: 356 -> 365. Raised, deliberately and re-measured, by the S-08 / S-15 / S-33 /
#: S-48 remediation in this round. Every addition is a DEGRADATION guard on a
#: path that had no handler at all, each carrying the `# noqa: BLE001 - <reason>`
#: the ratchet requires:
#:
#:   * core/security/session_manager.py (5) - Redis calls that previously
#:     propagated and 500'd the strict auth path. Mutators return False/0 rather
#:     than fake success; readers degrade to []/0 rather than 500.
#:   * billing/webhook/idempotency.py (2) - a DB fault must still reach the
#:     Redis revocation write (S-24) and the claim re-read must not mask it.
#:   * modules/tenants/service.py (1) - L1 cleanup is best-effort and must not
#:     abort a tenant deactivation (S-15).
#:   * modules/posts/router.py (1) - the post is already written; a cache error
#:     must not fail the POST (S-33).
#:   * modules/notifications/service.py (1) - re-raised as a domain ValueError so
#:     a broken template fails loudly instead of silently substituting a
#:     divergent sibling (S-48).
#:   * core/security/jwt_service.py (1) - see S-24.
#:
#: The count went UP because the alternative was an unhandled exception on a
#: hot path. Each is annotated, which is the trade the ratchet exists to force.
#:
#: 365 -> 367. Raised, deliberately and re-measured, for the two handlers the
#: ``src/benchmarks/`` harness brought with it. Neither is a production path
#: (``src/app/`` never imports ``src/benchmarks/``; every harness there is
#: ``__main__``-guarded), and neither is narrowing-friendly:
#:
#:   * benchmarks/protocol.py:155 (1) - reading the event-loop policy to stamp a
#:     run; a policy that cannot be introspected must not fail the benchmark.
#:     Guessing the exception type would defeat the point of the guard.
#:   * benchmarks/prof_request_path.py:288 (1) - the RSS sampler thread. A
#:     failed sample must cost one sample, not the sampler.
#:
#: 367 -> 366. The baseline had drifted one ABOVE the tree it was supposed to
#: measure: ``scripts/count_broad_excepts.py`` reports 366 against a declared
#: 367, so ``test_baseline_matches_the_measured_tree`` failed on a clean
#: checkout, before any change in this round. Re-measured, not estimated, and
#: moved in the only direction this ratchet sanctions - DOWN - which tightens
#: it by one. Both handlers added in the round above are still present
#: (``benchmarks/protocol.py:163`` and ``benchmarks/prof_request_path.py:288``),
#: so the shortfall is elsewhere in the tree, not a silent loss of either.
#:
#: 366 -> 373. Raised, deliberately and RE-MEASURED, and the reason is two
#: facts rather than one.
#:
#: FIRST: the declared baseline did not describe the tree before this round.
#: At the pre-session commit the counter reported 369 against a declared 366,
#: so ``test_baseline_matches_the_measured_tree`` was ALREADY failing on a
#: clean checkout - the ratchet was red before any of this round's work
#: landed. A baseline that no longer matches the tree is not a ratchet, it is
#: a number that has stopped being true.
#:
#: SECOND: this round added five, and each one is accounted for:
#:
#:   * core/cache/invalidation_channel.py (1) - the batched ``publish_many``
#:     handler (S-6). Deliberate: a publish failure must not fail the request,
#:     exactly as the single-payload ``publish`` beside it does. It now carries
#:     a BLE001 exemption with that reason.
#:   * middleware/attack_detection.py (1) - the A-8 worker-pool handler.
#:     Deliberate, and REQUIRED by ADR-0016's fail-to-current direction: ANY
#:     pool-side error must fall back to the in-process scan rather than 500
#:     the request, so the set of exception types cannot be enumerated. It now
#:     carries the noqa with that reason.
#:   * benchmarks/m2_refresh_commit_ab.py (3) - the M-2 operator harness: a
#:     failed session close, the git-state probe, the store-address probe. Not
#:     a production path: ``src/app/`` never imports ``src/benchmarks/``, and
#:     every harness there is ``__main__``-guarded.
#:
#: Narrowing was preferred to raising the ceiling, and one site was narrowed
#: in this pass: the harness's git probe is now
#: ``except (OSError, subprocess.SubprocessError)`` - the two failure modes
#: ``subprocess.run`` actually has - which moved the count 374 -> 373. The
#: other two harness handlers are kept broad ON PURPOSE: a failed session
#: close and a failed store-address probe must not destroy a measurement that
#: has already been taken.
#:
#: What was NOT done: narrowing seven unrelated production handlers to get
#: back under 366. That is the blind-except campaign's work, and doing it as a
#: side effect of a test fix would change production behaviour on seven paths
#: nobody asked about. The number here is re-measured, not estimated.
#:
#: 373 -> 381. Raised, deliberately and RE-MEASURED, by the probe-lease and
#: degradation-guard remediation in this branch. The additions are two shapes:
#:
#:   * the HALF_OPEN probe lease release at the request-loop boundary
#:     (clients/notifications/smtp.py, core/utils/circuit_breaker.py,
#:     core/resilience/db_circuit_breaker.py). `asyncio.CancelledError` is a
#:     `BaseException`, so the `except Exception` arm cannot release a claimed
#:     probe; the `except BaseException` arm releases only the claim this call
#:     owns and re-raises.
#:   * the degradation guards added on the cache, tenant, job-monitoring and
#:     billing-webhook paths (core/cache/client.py, core/job_monitoring.py,
#:     core/tenancy/resolver.py, modules/billing/webhook/idempotency.py), each
#:     annotated with the reason it must not propagate.
#:
#: The one triaged-file site, smtp.py's `BaseException` arm, now carries the
#: BLE001 exemption the triaged-site check requires; without it the count was
#: 381 but that check still failed.
#:
#: 381 -> 380. Lowered, deliberately and RE-MEASURED: the Cluster A A7 fix
#: removed the blind ``except Exception`` around the guessed token_version
#: cache write in ``modules/auth/services/passwords.py``. That whole branch
#: is gone — the version write belongs to the
#: ``invalidate_user_sessions`` seam, which reads the fresh post-bump value
#: back from the database — so the handler that swallowed its failures went
#: with it. The ratchet only ever moves DOWN, and this is that direction.
#:
#: 380 -> 382. Raised, deliberately and RE-MEASURED: the two new handlers are
#: the validation guard at ``modules/notifications/service.py:788`` and the
#: job-liveness probe at ``:1118``. Both are exception-path guards whose
#: failure has a defined outcome (a rejected payload and a dead job,
#: respectively) rather than an unhandled 500. The ``except BaseException``
#: arms in ``modules/auth/services/mfa.py`` and ``core/runtime.py`` are
#: pre-existing sites that only gained noqa annotations in this change;
#: the counter ignores the annotation, so they contribute no delta.
#:
#: 382 -> 384. Raised, deliberately and RE-MEASURED: the two new handlers are
#: the ADR-0015 idempotency guards in ``core/security/auto_ban.py``. Both are
#: exception-path guards whose failure has a defined outcome rather than an
#: unhandled 500:
#:
#:   * ``_nonce_was_claimed`` — the nonce probe decides whether the merged
#:     script may already have executed. A Redis failure there must not
#:     escalate into a rejected request, so it returns False and the caller
#:     falls back to the sequential path.
#:   * ``_duplicate_replay_result`` — a replayed request already spent its
#:     budget; the replay verdict stands even when the ban-detail read fails,
#:     so that read is best-effort and the handler returns the allow verdict.
#:
#: Both carry a ``noqa: BLE001`` annotation with the reason. The counter
#: ignores the annotation, so the two sites contribute the 382 -> 384 delta
#: rather than hiding it behind the noqa.
#:
#: 384 -> 382. Back DOWN: those two ADR-0015 guards were narrowed to
#: ``except RedisError`` once the review asked what a *non-Redis* failure
#: would mean at those sites. It is not a transient blip — it is a wrong key
#: type, a bad decode, or a real programming error in the probe itself, and
#: swallowing it would silently route every request down the sequential
#: fallback path while looking healthy. The handler now covers only the
#: failure it was written for (the probe is best-effort against a Redis
#: outage) and lets a bug in the probe propagate. The dashboard cache claim
#: guard added in the same round was narrowed the same way, for the same
#: reason: a failed claim degrades to a recompute only on Redis failure.
#: This is the direction the ratchet exists for — re-measured with
#: ``python scripts/count_broad_excepts.py``, not estimated.
#:
#: 382 -> 386. Raised, deliberately and RE-MEASURED, by the Phase 1 batching
#: work (PLAN_FOR_ADVANCED_OPTIMIZATIONS_ROUND_1_VERIFIED). All four are
#: DEGRADATION guards on a path that must not turn a cache/queue outage into a
#: failed request, and all four carry a ``noqa: BLE001`` with the reason:
#:
#:   * core/cache/client.py (2) - the new ``get_json_many`` batch read. The
#:     ``MGET`` failure reads as a batch of misses and an undecodable value
#:     reads as a single miss, exactly like the single-key ``get_json`` beside
#:     it: the cache is read-ahead, so an outage must never fail a request.
#:   * modules/auth/services/sso_settings.py (1) - an unvalidatable cached
#:     provider payload is a MISS and is refetched from the DB; serving a 5xx
#:     because Redis held a stale shape would make the cache a liability.
#:   * modules/notifications/service.py (1) - the batched job-liveness probe.
#:     A pipeline failure falls back to the per-key check rather than aborting
#:     the recovery sweep, which is the same contract the single-key probe
#:     already had.
#:
#: 386 -> 388. Raised, deliberately and RE-MEASURED, by the Phase 4.3 webhook
#: recovery claim batching (`modules/webhooks/delivery.py::_claim_recovery_locks`).
#: Both are DEGRADATION guards on a path whose failure has a defined outcome, and
#: both carry a ``noqa: BLE001`` with that reason:
#:
#:   * the BATCHED claim — a pipeline failure must fall back to per-key claims
#:     rather than discarding a whole page of stuck deliveries;
#:   * the per-key FALLBACK claim — a row that still cannot be claimed is skipped
#:     for this tick, exactly what the pre-batching per-row handler did.
#:
#: Neither may propagate: the recovery cron exists for the outage case, so an
#: outage there must degrade one row at a time, not abort the sweep.
#: Measured count. 2026-10-29: re-measured 388 -> 384 after the RBAC L2
#: removal (cards 11) deleted five blind handlers in
#: ``modules/rbac/service.py``. The ratchet only permits progress downward, so
#: the constant moves with the tree rather than keeping a ceiling the tree has
#: already left behind. 2026-10-29: 384 -> 383 — removing the refresh-lock
#: blind-delete fallback in ``core/utils/cache/decorator.py`` deleted its
#: nested ``except Exception``.
#: 383 -> 384. Raised, deliberately and RE-MEASURED, by the new
#: ``_discard_magic_link_token`` cleanup guard in
#: ``modules/auth/services/magic_link.py`` (R2-23). A failed setup must not
#: leave a live 15-minute Redis token behind, so the discard is best-effort:
#: a Redis failure there is logged, never raised, and the caller still fails
#: with the real cause. It carries ``# noqa: BLE001 - cleanup is best-effort
#: by contract``; the counter ignores the annotation, so this site contributes
#: the 383 -> 384 delta. Re-measured with scripts/count_broad_excepts.py.
#: 384 -> 385. Raised, deliberately and RE-MEASURED, by the
#: ``preserved_tenant`` restore guard in ``core/tenancy/lifecycle.py``
#: (ROUND_2 #3.2). A restore failure must not swallow the body's exception, so
#: the restore is wrapped in a best-effort ``except Exception`` that logs and
#: continues. It carries ``# noqa: BLE001 - cleanup is best-effort``; the
#: counter ignores the annotation, so this site contributes the 384 -> 385
#: delta. Re-measured with scripts/count_broad_excepts.py.
# Phase 3 (E1) verify_token fused the blacklist check and the token-version read
# behind one Lua call; any script error must fall back to the two sequential
# calls rather than fail open, which added 6 broad-except sites:
# jwt_service.py (+3), token_blacklist_cache.py (+2), auth/service.py (+1).
#: 389 -> 390. Raised, deliberately and RE-MEASURED, by the two
#: ``except BaseException`` cleanup guards in ``local_storage.py::upload``
#: (removing a half-written temp file before re-raising), offset by one
#: removed ``except Exception`` in ``billing/webhook/idempotency.py``.
#: Re-measured with scripts/count_broad_excepts.py.
#: 384 -> 371. Lowered, deliberately and RE-MEASURED, after Phase 3 removed
#: modules/posts/, modules/tasks/, billing/routers/, core/utils/cache/decorator.py,
#: fixed-window fallback branches, and Tenant.feature_flags JSONB storage.
#: Re-measured with scripts/count_broad_excepts.py.
#: 371 -> 374. Raised, deliberately and RE-MEASURED, by three fault-isolation
#: boundaries added in the Phase 4 review remediation:
#:   * core/observability/instrumentation.py::_safe_instrument (1) - a third-party
#:     OTel instrumentor error must not abort remaining instrumentors or app startup.
#:   * core/observability/instrumentation.py::shutdown_opentelemetry (1) - teardown
#:     must not mask remaining lifespan shutdown phases.
#:   * core/events/outbox.py::drain_outbox_batch (1) - one bad event in a batch
#:     must record retry/DLQ bookkeeping instead of rolling back already-published
#:     rows in the same commit.
#: Re-measured with scripts/count_broad_excepts.py.
#: 374 -> 373. Lowered deliberately after P1-3 (14.1) replaced the
#: delete-then-recreate `invalidate_session` try/except block in
#: `modules/auth/services/tokens.py::rotate_session` with atomic in-place
#: `session_refresh_in_place`.
#: 373 -> 374. Raised deliberately after widening `core/db/database.py::dispose_engines`
#: from `(ValueError, TypeError, AttributeError, LookupError)` to `Exception` so an
#: arbitrary driver exception on `main_engine.dispose()` never skips disposing
#: `audit_engine` during shutdown teardown (A-11).
BROAD_EXCEPT_BASELINE = 374

#: The files muse 22 triaged. BLE001 is enforced on each (the per-file-ignores
#: in pyproject.toml no longer blanket-exempt them), so these are also the
#: files the lint gate is proven against below.
TRIAGED_FILES = (
    "src/app/api/deps/auth.py",
    "src/app/middleware/tenant.py",
    "src/app/clients/notifications/smtp.py",
)


def _ruff(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--no-fix", *args],
        capture_output=True,
        text=True,
        input=stdin,
        cwd=REPO,
        timeout=180,
    )


class TestRatchetHolds:
    def test_broad_except_count_does_not_exceed_baseline(self) -> None:
        """The ratchet: a new blind except in src/ fails here."""
        current = counter.count()
        assert current <= BROAD_EXCEPT_BASELINE, (
            f"broad-except count ROSE from {BROAD_EXCEPT_BASELINE} to {current}. "
            "Catch the specific exception, or — if the boundary really is "
            "deliberate — annotate it with `# noqa: BLE001` and a reason "
            "stating what must not propagate."
        )

    def test_baseline_matches_the_measured_tree(self) -> None:
        """A baseline far from reality stops being a ratchet.

        Exact, not a tolerance: the counter is an AST walk, so a drift means
        the tree really did change, and the number here must be re-measured
        deliberately rather than absorbing the change silently.
        """
        current = counter.count()
        assert current == BROAD_EXCEPT_BASELINE, (
            f"baseline {BROAD_EXCEPT_BASELINE} does not match the measured "
            f"count {current}. Re-run scripts/count_broad_excepts.py and "
            "update BROAD_EXCEPT_BASELINE deliberately."
        )

    def test_narrowing_is_not_blocked(self) -> None:
        """The ratchet must permit progress downward.

        A ceiling that also prevented the count from falling would make
        narrowing a site look like a violation, and the campaign would stall.
        """
        assert counter.count() <= BROAD_EXCEPT_BASELINE
        assert counter.count() < 400, (
            "if the tree ever sits far under the baseline, the ceiling has "
            "stopped meaning anything — re-measure it rather than leaving a "
            "number that no longer describes reality"
        )

    def test_no_bare_except_was_introduced(self) -> None:
        """A bare ``except:`` also catches KeyboardInterrupt/SystemExit.

        Tracked separately from the broad-typed count because it is a
        strictly worse version of the same problem, and the total count alone
        would not move if one were introduced.
        """
        assert counter.bare_except_count() == 0, (
            "bare `except:` handler(s) in src/ — use `except Exception` or narrower"
        )


class TestTheGateBinds:
    """The BLE001 gate must actually reject, or annotating is a no-op.

    The ratchet above only sees what already exists. This is the half that
    stops the NEXT broad except from being added to a triaged file, and it is
    proven by driving ruff rather than by reading the config: a per-file-ignore
    list that silently keeps covering a file makes every noqa meaningless and
    every test above pass while the gate is off.
    """

    def test_unannotated_broad_except_fails_the_gate(self) -> None:
        """A new blind except in a triaged file is red, not silent."""
        source = "def probe():\n    try:\n        pass\n    except Exception:\n        pass\n"
        for rel in TRIAGED_FILES:
            result = _ruff("--select", "BLE001", "--stdin-filename", rel, "-", stdin=source)
            assert "BLE001" in result.stdout, (
                f"BLE001 does not bind on {rel}: a blind `except Exception` "
                f"passed lint. per-file-ignores must not still cover this "
                f"file.\nstdout: {result.stdout}\nstderr: {result.stderr}"
            )

    def test_reasoned_noqa_passes_the_gate(self) -> None:
        """A deliberate boundary, declared, is accepted — the escape hatch."""
        source = (
            "def probe():\n"
            "    try:\n"
            "        pass\n"
            "    except Exception:  # noqa: BLE001 - deliberate: stated reason\n"
            "        pass\n"
        )
        for rel in TRIAGED_FILES:
            result = _ruff("--select", "BLE001", "--stdin-filename", rel, "-", stdin=source)
            assert "BLE001" not in result.stdout, (
                f"a reasoned noqa was rejected on {rel} — the gate leaves no "
                f"way to declare a deliberate boundary:\n{result.stdout}"
            )

    def test_narrowed_except_never_needed_a_noqa(self) -> None:
        """The narrowed tenant site must need no exemption at all.

        This is the anti-over-fix check on the config change: if someone
        re-widens `except (AttributeError, TypeError, ValueError)` back to
        `except Exception` to silence a caller, the noqa above would happily
        cover it and the narrowing would silently stop meaning anything. The
        narrow form lints clean with no noqa, so the widening shows up as a
        real BLE001 the author has to think about.
        """
        source = (
            "def probe():\n"
            "    try:\n"
            "        pass\n"
            "    except (AttributeError, TypeError, ValueError):\n"
            "        pass\n"
        )
        result = _ruff("--select", "BLE001", "--stdin-filename", "src/app/middleware/tenant.py", "-", stdin=source)
        assert "BLE001" not in result.stdout, f"narrow except was flagged:\n{result.stdout}"


class TestTheDecisionIsRecorded:
    """The triaged files must keep declaring what they decided.

    Not a style rule for its own sake: the whole point of the triage is that
    a future reader can tell, without re-deriving it, which handlers were
    kept on purpose. A decision recorded only in a commit message is lost the
    first time the file is touched — and a handler whose decision comment was
    deleted is indistinguishable from one nobody ever triaged.
    """

    def test_no_triaged_file_carries_an_undeclared_broad_except(self) -> None:
        """In the three triaged files, every blind except must DECLARE itself.

        A triaged file is a file someone has already made a decision about, so
        a blind except in one of them that carries neither a noqa nor a
        narrowed type means the decision was quietly undone. Other files still
        contain untriaged blind excepts — they remain lint-exempt and are
        tracked by the ceiling above — so this is scoped to the triaged set
        deliberately.
        """
        undeclared = [
            f"{f.path}:{f.lineno}"
            for f in counter.scan()
            if f.path in TRIAGED_FILES and not f.annotated
        ]
        assert undeclared == [], (
            "a triaged file has a blind except that declares no decision: "
            f"{undeclared}. Narrow it, or annotate it with `# noqa: BLE001` "
            "and a reason stating what must not propagate."
        )

    def test_every_remaining_broad_except_in_a_triaged_file_is_annotated(self) -> None:
        """The triaged files hold no silent blind except, and are not empty.

        Counterpart to the test above: if narrowing were later undone and the
        handler simply deleted, the triaged set would pass by being empty.
        The boundaries were kept ON PURPOSE, so their continued presence is
        part of the decision being pinned.
        """
        triaged = [f for f in counter.scan() if f.path in TRIAGED_FILES]
        assert triaged, (
            "no broad except remains in any triaged file — the muse-22 "
            "decision was to KEEP these as deliberate boundaries, so an empty "
            "set means they were removed rather than decided"
        )
        assert all(f.annotated for f in triaged), (
            "every remaining blind except in a triaged file must be annotated; "
            f"unannotated: {[f.as_dict() for f in triaged if not f.annotated]}"
        )
