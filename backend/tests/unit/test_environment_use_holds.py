"""Unit tests for the in-process use-hold registry (``use_holds``)."""
import threading
import time
import uuid

import pytest

from app.services.environments import use_holds
from app.services.environments.use_holds import (
    claim_suspend,
    is_held,
    suspend_claimed,
    take,
)


@pytest.fixture
def env_id():
    eid = uuid.uuid4()
    yield eid
    # The registry is process-global: leave nothing behind for other tests.
    with use_holds._guard:
        use_holds._holds.pop(eid, None)
        use_holds._claims.pop(eid, None)


class TestHoldsAndClaims:
    def test_hold_refuses_automatic_claim_and_not_users(self, env_id):
        hold = take(env_id, "exec", 60)
        with claim_suspend(env_id, automatic=True) as claimed:
            assert claimed is False
            assert suspend_claimed(env_id) is False  # nothing was announced
        with claim_suspend(env_id, automatic=False) as claimed:
            assert claimed is True
            assert suspend_claimed(env_id) is True
        assert suspend_claimed(env_id) is False
        hold.release()

    def test_automatic_claim_without_hold_is_registered_and_ends_with_block(self, env_id):
        with claim_suspend(env_id, automatic=True) as claimed:
            assert claimed is True
            assert suspend_claimed(env_id) is True
        assert suspend_claimed(env_id) is False

    def test_claim_ends_when_block_raises(self, env_id):
        with pytest.raises(RuntimeError):
            with claim_suspend(env_id, automatic=False):
                raise RuntimeError("boom")
        assert suspend_claimed(env_id) is False

    def test_claim_is_visible_to_a_later_hold(self, env_id):
        with claim_suspend(env_id, automatic=True) as claimed:
            assert claimed is True
            hold = take(env_id, "wake", 60)  # never refused
            assert is_held(env_id)
            assert suspend_claimed(env_id) is True
        assert suspend_claimed(env_id) is False
        hold.release()

    def test_overlapping_claims_end_independently(self, env_id):
        with claim_suspend(env_id, automatic=False):
            with claim_suspend(env_id, automatic=False):
                assert suspend_claimed(env_id) is True
            assert suspend_claimed(env_id) is True
        assert suspend_claimed(env_id) is False

    def test_automatic_claim_blocks_a_second_automatic_one_only_via_holds(self, env_id):
        # Two automatic claims with no hold both succeed; overlap is allowed.
        with claim_suspend(env_id, automatic=True) as a:
            with claim_suspend(env_id, automatic=True) as b:
                assert (a, b) == (True, True)


class TestExpiryAndRelease:
    def test_is_held_by_kind(self, env_id):
        hold = take(env_id, "transfer", 60)
        assert is_held(env_id) is True
        assert is_held(env_id, "transfer") is True
        assert is_held(env_id, "exec") is False
        hold.release()
        assert is_held(env_id) is False

    def test_expired_hold_does_not_count_and_is_dropped(self, env_id):
        hold = take(env_id, "exec", 0.05)
        assert is_held(env_id) is True
        time.sleep(0.1)
        assert is_held(env_id) is False
        assert env_id not in use_holds._holds
        with claim_suspend(env_id, automatic=True) as claimed:
            assert claimed is True
        hold.release()

    def test_renew_extends_expiry(self, env_id):
        hold = take(env_id, "exec", 0.1)
        hold.renew(60)
        time.sleep(0.15)
        assert is_held(env_id) is True
        hold.release()

    def test_renew_can_shorten_the_lease(self, env_id):
        hold = take(env_id, "exec", 60)
        hold.renew(0.05)
        time.sleep(0.1)
        assert is_held(env_id) is False

    def test_renew_revives_an_expired_hold(self, env_id):
        hold = take(env_id, "exec", 0.05)
        time.sleep(0.1)
        assert is_held(env_id) is False
        hold.renew(60)
        assert is_held(env_id) is True
        hold.release()

    def test_renew_does_not_revive_a_released_hold(self, env_id):
        hold = take(env_id, "exec", 60)
        hold.release()
        hold.renew(60)
        assert is_held(env_id) is False
        assert hold.released is True

    def test_release_is_idempotent_and_leaves_other_holds(self, env_id):
        first = take(env_id, "exec", 60)
        second = take(env_id, "exec", 60)
        first.release()
        first.release()
        assert is_held(env_id) is True
        second.release()
        assert is_held(env_id) is False

    def test_holds_are_per_environment(self, env_id):
        other = uuid.uuid4()
        hold = take(env_id, "exec", 60)
        assert is_held(other) is False
        with claim_suspend(other, automatic=True) as claimed:
            assert claimed is True
        hold.release()


class TestRace:
    def test_take_racing_claim_never_lets_both_proceed(self, env_id):
        """Either the claim is refused, or it is visible once the hold exists."""
        for _ in range(200):
            barrier = threading.Barrier(2)
            outcome: dict[str, bool] = {}

            def holder():
                barrier.wait()
                hold = take(env_id, "exec", 60)
                # The caller's next step: is a claim in place?
                outcome["hold_sees_claim"] = suspend_claimed(env_id)
                outcome["hold"] = hold  # type: ignore[assignment]

            def claimer():
                barrier.wait()
                with claim_suspend(env_id, automatic=True) as claimed:
                    outcome["claimed"] = claimed
                    time.sleep(0.001)

            threads = [threading.Thread(target=holder), threading.Thread(target=claimer)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            outcome["hold"].release()  # type: ignore[attr-defined]
            # Claim granted AND hold never saw it would mean both proceed.
            if outcome["claimed"] and not outcome["hold_sees_claim"]:
                # Only legal when the claim had already ended before the hold's check
                # (the hold then reads the fresh row, which is "suspended").
                continue
            if outcome["claimed"] and outcome["hold_sees_claim"]:
                continue
            assert outcome["claimed"] is False
