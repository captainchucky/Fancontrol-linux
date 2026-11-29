"""Bounded PWM convergence tracking independent of hardware and wall time."""

from __future__ import annotations

import math
from dataclasses import dataclass, fields


@dataclass(frozen=True)
class SettlingPolicy:
    rise_percent_per_second: float = 1.0
    fall_percent_per_second: float = 1.0
    tolerance_raw: int = 1
    minimum_seconds: float = 4.0
    maximum_seconds: float = 60.0
    no_progress_seconds: float = 12.0
    safety_no_progress_seconds: float = 5.0
    feedback_timeout_seconds: float = 3.0
    retry_limit: int = 2
    retry_interval_seconds: float = 5.0

    @classmethod
    def from_dict(cls, values: dict) -> SettlingPolicy:
        if not isinstance(values, dict) or values.keys() - {f.name for f in fields(cls)}:
            raise ValueError("settling settings must be an object with recognized keys")
        policy = cls(**values)
        for name in ("rise_percent_per_second", "fall_percent_per_second", "minimum_seconds",
                     "maximum_seconds", "no_progress_seconds", "safety_no_progress_seconds",
                     "feedback_timeout_seconds", "retry_interval_seconds"):
            value = getattr(policy, name)
            if type(value) not in (int, float) or not math.isfinite(value) or not 0.1 <= value <= 300:
                raise ValueError(f"settling {name} must be between 0.1 and 300")
        if policy.minimum_seconds > policy.maximum_seconds:
            raise ValueError("settling minimum_seconds exceeds maximum_seconds")
        if type(policy.tolerance_raw) is not int or not 0 <= policy.tolerance_raw <= 12:
            raise ValueError("settling tolerance_raw must be an integer from 0 to 12")
        if type(policy.retry_limit) is not int or not 0 <= policy.retry_limit <= 5:
            raise ValueError("settling retry_limit must be an integer from 0 to 5")
        return policy

    @property
    def progress_raw(self) -> int:
        return max(2, 2 * self.tolerance_raw + 1)

    def compatibility_warnings(self, interval: float) -> list[str]:
        if type(interval) not in (float, int) or not math.isfinite(interval) or interval <= 0:
            return ["Settling needs a finite positive control interval."]
        sampling = max(0.2, interval)
        warnings = []
        if self.feedback_timeout_seconds <= sampling:
            warnings.append("PWM feedback timeout should exceed the control interval.")
        if self.maximum_seconds <= sampling:
            warnings.append("Maximum PWM settling time should exceed the control interval.")
        for direction, rate in (("rise", self.rise_percent_per_second),
                                ("fall", self.fall_percent_per_second)):
            observed_progress = self.progress_raw * 100 / 255 / rate + sampling
            for key, timeout in (("no_progress_seconds", self.no_progress_seconds),
                                 ("safety_no_progress_seconds", self.safety_no_progress_seconds)):
                if observed_progress >= timeout:
                    warnings.append(
                        f"PWM {direction} needs about {observed_progress:.1f}s to observe "
                        f"{self.progress_raw} raw counts at the configured rate and interval; "
                        f"{key}={timeout:g}s may fault before then. Review the rate, "
                        "tolerance, sampling interval or no-progress window."
                    )
        return warnings


@dataclass
class SettlingTracker:
    policy: SettlingPolicy
    exact: bool = False
    target: int | None = None
    commanded_at: float | None = None
    feedback: int | None = None
    feedback_at: float | None = None
    sampled_at: float | None = None
    observation_started: float | None = None
    episode_started: float | None = None
    deadline: float | None = None
    progress_at: float | None = None
    reference: int | None = None
    matched_at: float | None = None
    matched_target: int | None = None
    diverging: bool = False
    retargeted: bool = False
    retargeted_at: float | None = None
    target_direction: int = 0
    tracking_at: float | None = None
    retries: int = 0
    retry_at: float | None = None
    fault: str = ""
    safety: bool = False

    def accept(self, target: int, now: float, *, safety: bool = False) -> None:
        previous = self.target
        self.target, self.commanded_at, self.safety = target, now, safety
        if previous is None:
            self.observation_started = now
        if target != previous:
            self.matched_at = self.matched_target = None
            if self.episode_started is not None:
                self.retargeted = True
                self.retargeted_at = now
                self.target_direction = 1 if target > previous else -1
                self._extend_deadline(now)

    def _extend_deadline(self, now: float) -> None:
        if self.feedback is None:
            duration = self.policy.maximum_seconds
        else:
            delta = self.target - self.feedback
            rate = (self.policy.rise_percent_per_second if delta >= 0
                    else self.policy.fall_percent_per_second)
            duration = self.policy.minimum_seconds + abs(delta) * 100 / 255 / rate
        self.deadline = min(self.episode_started + self.policy.maximum_seconds,
                            max(self.deadline or now, now + duration))

    def observe(self, raw: int | None, now: float) -> None:
        if (self.target is None or now < self.observation_started
                or (self.sampled_at is not None and now < self.sampled_at)):
            return
        if raw is not None and not 0 <= raw <= 255:
            raw = None
        first_sample = self.sampled_at is None
        self.sampled_at = now
        if raw is not None:
            self.feedback_at = now
        self.feedback = raw
        tolerance = 0 if self.exact else self.policy.tolerance_raw
        movement = 2 if self.exact else self.policy.progress_raw
        if raw is not None and abs(raw - self.target) <= tolerance:
            if self.episode_started is None:
                return
            # A changing target crossing a stuck reading must not clear a
            # fault. Real measured movement or a stable match can confirm it.
            moved = self.reference is not None and abs(raw - self.reference) >= movement
            confirmation = self.progress_limit if self.retargeted else 1
            if moved or (self.matched_target == self.target
                         and self.matched_at is not None and now - self.matched_at >= confirmation):
                self.episode_started = self.deadline = self.progress_at = None
                self.matched_at = self.matched_target = None
                self.reference = None
                self.diverging = self.retargeted = False
                self.retargeted_at = self.tracking_at = None
                self.target_direction = 0
                self.retries = 0
                self.retry_at = None
                self.fault = ""
            else:
                if self.matched_target != self.target:
                    self.matched_target, self.matched_at = self.target, now
                self._assess(now)
            return
        self.matched_at = self.matched_target = None
        if self.episode_started is None:
            self.episode_started = self.progress_at = self.observation_started if first_sample else now
            self.reference = raw
            self._extend_deadline(now)
        if raw is not None:
            if self.reference is None:
                self.reference = raw
            elif abs(raw - self.reference) >= movement:
                movement_direction = raw - self.reference
                change = abs(self.reference - self.target) - abs(raw - self.target)
                self.reference = raw
                if (not self.exact and self.retargeted and change > 0
                        and movement_direction * self.target_direction > 0
                        and abs(raw - self.target) <= self.tracking_band):
                    self.tracking_at = now
                if change > 0:
                    self.progress_at = now
                self.diverging = change < 0 and not self._tracking(now)
        self._assess(now)

    @property
    def tracking_band(self) -> int:
        return max(4, 3 * self.policy.tolerance_raw + 1)

    def _tracking(self, now: float) -> bool:
        return (self.tracking_at is not None and self.retargeted_at is not None
                and self.feedback is not None and abs(self.feedback - self.target) <= self.tracking_band
                and now - min(self.tracking_at, self.retargeted_at) < self.progress_limit)

    def _feedback_expired(self, now: float) -> bool:
        last = self.feedback_at if self.feedback_at is not None else self.observation_started
        return last is not None and now - last >= self.policy.feedback_timeout_seconds

    def _fault_reason(self, now: float) -> str:
        if self._feedback_expired(now):
            return "PWM feedback stale or unavailable beyond the allowed gap"
        if self.episode_started is not None:
            if self.diverging:
                return "PWM feedback moved away from the command"
            if now >= self.deadline and not self._tracking(now):
                return "PWM transition exceeded its settling deadline"
            if now - self.progress_at >= self.progress_limit:
                return "PWM feedback stopped progressing toward the command"
        return ""

    def _assess(self, now: float) -> None:
        if not self.fault:
            self.fault = self._fault_reason(now)

    @property
    def progress_limit(self) -> float:
        return (self.policy.safety_no_progress_seconds if self.safety
                else self.policy.no_progress_seconds)

    def can_retry(self, now: float) -> bool:
        return bool(self.fault and self.retries < self.policy.retry_limit
                    and (self.retry_at is None or now >= self.retry_at))

    def record_retry(self) -> None:
        self.retries += 1
        self.retry_at = None

    def retry_accepted(self, now: float) -> None:
        self.retry_at = now + self.policy.retry_interval_seconds

    def status(self, now: float) -> dict:
        reason = self.fault or self._fault_reason(now)
        available = self.feedback is not None and not self._feedback_expired(now)
        if self.target is None:
            state = "unmanaged"
        elif not available:
            state = "unavailable"
        elif reason:
            state = "mismatch"
        elif self._tracking(now):
            state = "tracking"
        elif self.episode_started is None:
            state = "settled"
        elif self.progress_at != self.episode_started:
            state = "progressing"
        else:
            state = "pending"
        return {
            "state": state,
            "faulted": bool(reason),
            "reason": reason or ("waiting for PWM feedback" if self.target is not None and not available else ""),
            "healthy": self.target is not None and not reason and self.feedback_at is not None,
            "commanded_percent": self.target * 100 / 255 if self.target is not None else None,
            "commanded_at_monotonic": self.commanded_at,
            "sampled_at_monotonic": self.sampled_at,
            "feedback_at_monotonic": self.feedback_at,
            "progress_at_monotonic": self.progress_at,
            "deadline_monotonic": self.deadline,
            "feedback_age_seconds": now - self.feedback_at if self.feedback_at is not None else None,
            "feedback_percent": self.feedback * 100 / 255 if available else None,
            "transition_seconds": now - self.episode_started if self.episode_started is not None else 0,
            "mismatch_percent": abs(self.target - self.feedback) * 100 / 255
            if self.target is not None and available else None,
            "retries": self.retries,
            "retry_limit": self.policy.retry_limit,
            "retry_at_monotonic": self.retry_at,
        }
