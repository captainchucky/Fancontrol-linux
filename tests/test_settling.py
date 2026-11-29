"""Deterministic exercises of the control-feedback model."""

import pytest

from fancontrol.core.models import Config, Settings, validate
from fancontrol.core.settling import SettlingPolicy, SettlingTracker


def test_policy_overrides_are_validated_and_keep_defaults():
    settings = Settings(settling={"rise_percent_per_second": 2},
                        settling_overrides={"output": {"fall_percent_per_second": 0.8}})
    assert validate(Config(settings=settings)) == []
    specific = settings.settling_policy("output")
    assert specific.rise_percent_per_second == 2
    assert specific.fall_percent_per_second == 0.8
    assert settings.settling_policy("other").fall_percent_per_second == 1
    settings.settling_overrides["output"]["maximum_seconds"] = float("nan")
    assert validate(Config(settings=settings))


@pytest.mark.parametrize("start,target,seconds", [(64, 115, 10), (115, 64, 17), (64, 220, 31)])
def test_representative_jupiter_ramps_remain_healthy(start, target, seconds):
    tracker = SettlingTracker(SettlingPolicy(rise_percent_per_second=2,
                                             fall_percent_per_second=1.2))
    tracker.accept(target, 0)
    for tick in range(seconds + 1):
        raw = round(start + (target - start) * tick / seconds)
        tracker.observe(raw, tick)
        assert tracker.status(tick)["healthy"]
    assert tracker.status(seconds)["state"] == "settled"
    assert tracker.retries == 0


def test_immediate_and_quantized_feedback_in_tolerance():
    tracker = SettlingTracker(SettlingPolicy())
    tracker.accept(102, 0)
    for tick, raw in enumerate((102, 101, 103, 102, 101)):
        tracker.observe(raw, tick)
        assert tracker.status(tick)["state"] == "settled"
    assert tracker.status(4)["commanded_percent"] == 40
    assert tracker.status(4)["feedback_percent"] == pytest.approx(101 / 255 * 100)


@pytest.mark.parametrize("raw,end,expected", [(125, 12, "stopped progressing"),
                                              (102, 4, "moved away")])
def test_stalled_and_divergent_transitions_distinguish_feedback(raw, end, expected):
    tracker = SettlingTracker(SettlingPolicy())
    tracker.accept(160, 0)
    tracker.observe(120, 0)
    tracker.observe(raw, 2)
    tracker.observe(raw, end + 2)
    assert not tracker.status(end + 2)["healthy"]
    assert expected in tracker.fault


def test_noise_does_not_count_as_progress_and_small_transition_has_shorter_deadline():
    noise = SettlingTracker(SettlingPolicy(tolerance_raw=2))
    for tick, raw in enumerate((102, 98, 101, 100, 102)):
        noise.accept(200, tick)
        noise.observe(raw, tick)
    assert noise.progress_at == 0
    assert not noise.diverging
    small = SettlingTracker(SettlingPolicy(tolerance_raw=2))
    small.accept(108, 0)
    small.observe(100, 0)
    assert small.deadline < noise.deadline


def test_continuously_shifting_targets_cannot_clear_stuck_feedback():
    tracker = SettlingTracker(SettlingPolicy(no_progress_seconds=5))
    for tick in range(20):
        tracker.observe(100, tick)
        tracker.accept(160 if tick % 2 == 0 else 100, tick)
        tracker.observe(100, tick)
    assert not tracker.status(20)["healthy"]
    assert tracker.episode_started == 0
    assert "stopped progressing" in tracker.fault


def test_retargeting_cannot_push_out_hard_limit_even_with_progress():
    tracker = SettlingTracker(SettlingPolicy(maximum_seconds=20))
    for tick in range(21):
        tracker.accept(230 - tick, tick)
        tracker.observe(50 + 3 * tick, tick)
    assert tracker.deadline == 20
    assert "settling deadline" in tracker.fault


def test_interruption_retains_feedback_age_and_missing_feedback_fails():
    tracker = SettlingTracker(SettlingPolicy())
    tracker.accept(125, 0)
    tracker.observe(125, 0)
    tracker.observe(None, 1)
    status = tracker.status(1)
    assert status["healthy"] and status["state"] == "unavailable"
    assert status["feedback_age_seconds"] == 1
    tracker.observe(125, 2)
    tracker.observe(125, 3)
    assert tracker.status(3)["state"] == "settled"
    tracker.observe(None, 4)
    tracker.observe(None, 6)
    assert not tracker.status(6)["healthy"]
    assert "stale or unavailable" in tracker.fault


def test_status_enforces_feedback_age_without_a_new_sample():
    tracker = SettlingTracker(SettlingPolicy(feedback_timeout_seconds=3))
    tracker.accept(100, 40)
    tracker.observe(100, 40)
    assert tracker.status(42.9)["healthy"]
    expired = tracker.status(43)
    assert expired["state"] == "unavailable"
    assert expired["feedback_age_seconds"] == 3
    assert expired["feedback_percent"] is None
    assert not expired["healthy"]
    assert "stale" in expired["reason"]
    tracker.observe(100, 44)
    assert tracker.status(44)["healthy"]


def test_first_command_starts_own_allowance_and_ignores_earlier_samples():
    tracker = SettlingTracker(SettlingPolicy())
    tracker.observe(100, 1)
    tracker.observe(None, 10)
    assert tracker.status(20)["state"] == "unmanaged"
    assert tracker.feedback_at is None
    assert tracker.observation_started is None
    tracker.accept(150, 20)
    tracker.observe(150, 19)
    tracker.observe(None, 20)
    assert tracker.observation_started == 20
    assert not tracker.status(21)["healthy"]
    assert not tracker.fault
    tracker.accept(160, 22)
    tracker.observe(None, 23)
    assert "stale or unavailable" in tracker.fault


def test_first_mismatched_sample_does_not_restart_an_overdue_transition():
    tracker = SettlingTracker(SettlingPolicy(no_progress_seconds=4))
    tracker.accept(150, 10)
    tracker.observe(100, 15)
    assert tracker.episode_started == 10
    assert not tracker.status(15)["healthy"]


def test_compatible_sampling_warnings_cover_quantization_direction_and_feedback_age():
    policy = SettlingPolicy(rise_percent_per_second=3, fall_percent_per_second=0.1)
    warnings = policy.compatibility_warnings(3)
    assert any("feedback timeout" in warning for warning in warnings)
    assert any("PWM fall" in warning and "no_progress_seconds" in warning for warning in warnings)
    assert not any("PWM rise" in warning for warning in warnings)
    assert SettlingPolicy().compatibility_warnings(1) == []


def test_continuous_directional_tracking_outlives_episode_only_with_measured_motion():
    tracker = SettlingTracker(SettlingPolicy(maximum_seconds=8))
    start = 100
    for tick in range(25):
        target = start + 3 * tick
        tracker.accept(target, tick)
        tracker.observe(target - 3, tick)
        assert tracker.status(tick)["healthy"]
    assert tracker.deadline == 8
    assert tracker.status(24)["state"] == "tracking"

    for tick in range(25, 30):
        tracker.accept(100 + 3 * tick, tick)
        tracker.observe(169, tick)
    assert not tracker.status(29)["healthy"]
    assert "settling deadline" in tracker.fault
