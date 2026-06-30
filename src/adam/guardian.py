from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.request import Request, urlopen

from adam.safety import (
    get_safety_current_limit_a,
    get_safety_guardian_poll_sec,
    get_safety_guardian_trigger_count,
    get_safety_trip_state,
    safety_guardian_alarm_enabled,
    trip_safety,
)
from adam.sensors.service import (
    ElectrolysisSensorSuite,
    SensorSnapshot,
    get_sensor_suite,
    reset_sensor_suite,
)

logger = logging.getLogger(__name__)


def _default_host() -> str:
    return (os.getenv("CAPTURE_HOST") or "http://localhost:8076").rstrip("/")


def _alarm_description() -> str:
    raw = (os.getenv("SAFETY_GUARDIAN_ALARM_DESCRIPTION") or "").strip()
    return raw or "Safety trip: overcurrent detected"


def _queue_overcurrent_alarm(
    *,
    snapshot: SensorSnapshot,
    current_limit_a: float,
    trigger_count: int,
) -> bool:
    try:
        from adam.tasks.alarms import raise_alarm

        raise_alarm.delay(
            _alarm_description(),
            alarm_at=snapshot.timestamp,
            metadata={
                "reason": "overcurrent",
                "source": "sensor-guardian",
                "current_a": snapshot.current,
                "voltage_v": snapshot.voltage,
                "power_w": snapshot.power,
                "trip_limit_a": current_limit_a,
                "trigger_count": trigger_count,
                "ads_address": None if snapshot.ads_address is None else hex(snapshot.ads_address),
            },
            project="adam",
        )
        return True
    except Exception:
        logger.exception("No se pudo encolar la alarma de safety trip.")
        return False


def _post_motor_stop(host: str, *, timeout: float = 5.0) -> None:
    url = f"{host.rstrip('/')}/api/motor/stop"
    request = Request(url, method="POST")
    with urlopen(request, timeout=timeout) as response:
        response.read()


@dataclass(frozen=True)
class GuardianCheckResult:
    status: str
    snapshot: SensorSnapshot
    current_limit_a: float
    trigger_count: int
    consecutive_over: int
    over_limit: bool
    safety_active: bool
    trip_activated: bool
    stop_requested: bool
    alarm_enqueued: bool
    trip_reason: str | None

    def to_dict(self) -> dict[str, Any]:
        payload = self.snapshot.to_dict()
        payload.update(
            {
                "status": self.status,
                "current_limit_a": self.current_limit_a,
                "trigger_count": self.trigger_count,
                "consecutive_over": self.consecutive_over,
                "over_limit": self.over_limit,
                "safety_active": self.safety_active,
                "trip_activated": self.trip_activated,
                "stop_requested": self.stop_requested,
                "alarm_enqueued": self.alarm_enqueued,
                "trip_reason": self.trip_reason,
            }
        )
        return payload


class SensorGuardian:
    def __init__(
        self,
        *,
        suite_factory: Callable[..., ElectrolysisSensorSuite] = get_sensor_suite,
        host: str | None = None,
        current_limit_a: float | None = None,
        poll_sec: float | None = None,
        trigger_count: int | None = None,
        alarm_enabled: bool | None = None,
        stop_timeout_sec: float = 5.0,
    ) -> None:
        self._suite_factory = suite_factory
        self._suite: ElectrolysisSensorSuite | None = None
        self._host = (host or _default_host()).rstrip("/")
        self._current_limit_a = current_limit_a
        self._poll_sec = poll_sec
        self._trigger_count = trigger_count
        self._alarm_enabled = alarm_enabled
        self._stop_timeout_sec = max(0.1, float(stop_timeout_sec))
        self._consecutive_over = 0

    def _get_suite(self, *, refresh: bool = False) -> ElectrolysisSensorSuite:
        if self._suite is None or refresh:
            self._suite = self._suite_factory(refresh=refresh)
        return self._suite

    def _read_snapshot(self) -> SensorSnapshot:
        suite = self._get_suite()
        if not suite.connected:
            suite = self._get_suite(refresh=True)
        return suite.read_snapshot()

    def _resolved_current_limit_a(self) -> float:
        if self._current_limit_a is not None:
            return float(self._current_limit_a)
        return get_safety_current_limit_a()

    def _resolved_poll_sec(self) -> float:
        if self._poll_sec is not None:
            return max(0.05, float(self._poll_sec))
        return max(0.05, float(get_safety_guardian_poll_sec()))

    def resolved_poll_sec(self) -> float:
        return self._resolved_poll_sec()

    def _resolved_trigger_count(self) -> int:
        if self._trigger_count is not None:
            return max(1, int(self._trigger_count))
        return max(1, int(get_safety_guardian_trigger_count()))

    def _resolved_alarm_enabled(self) -> bool:
        if self._alarm_enabled is not None:
            return bool(self._alarm_enabled)
        return safety_guardian_alarm_enabled()

    def check_once(self) -> GuardianCheckResult:
        snapshot = self._read_snapshot()
        current_limit_a = self._resolved_current_limit_a()
        trigger_count = self._resolved_trigger_count()
        state = get_safety_trip_state()

        over_limit = False
        if snapshot.current is not None:
            over_limit = abs(float(snapshot.current)) > current_limit_a

        if snapshot.ads_connected and snapshot.current is not None and over_limit and not state.active:
            self._consecutive_over += 1
        elif not over_limit:
            self._consecutive_over = 0

        if state.active:
            self._consecutive_over = 0
            return GuardianCheckResult(
                status="trip_active",
                snapshot=snapshot,
                current_limit_a=current_limit_a,
                trigger_count=trigger_count,
                consecutive_over=0,
                over_limit=over_limit,
                safety_active=True,
                trip_activated=False,
                stop_requested=False,
                alarm_enqueued=False,
                trip_reason=state.reason,
            )

        if not snapshot.ads_connected or snapshot.current is None:
            self._consecutive_over = 0
            return GuardianCheckResult(
                status="sensor_unavailable",
                snapshot=snapshot,
                current_limit_a=current_limit_a,
                trigger_count=trigger_count,
                consecutive_over=0,
                over_limit=False,
                safety_active=False,
                trip_activated=False,
                stop_requested=False,
                alarm_enqueued=False,
                trip_reason=None,
            )

        if not over_limit:
            return GuardianCheckResult(
                status="ok",
                snapshot=snapshot,
                current_limit_a=current_limit_a,
                trigger_count=trigger_count,
                consecutive_over=0,
                over_limit=False,
                safety_active=False,
                trip_activated=False,
                stop_requested=False,
                alarm_enqueued=False,
                trip_reason=None,
            )

        if self._consecutive_over < trigger_count:
            return GuardianCheckResult(
                status="over_limit",
                snapshot=snapshot,
                current_limit_a=current_limit_a,
                trigger_count=trigger_count,
                consecutive_over=self._consecutive_over,
                over_limit=True,
                safety_active=False,
                trip_activated=False,
                stop_requested=False,
                alarm_enqueued=False,
                trip_reason=None,
            )

        trip_reason = (
            f"overcurrent detected: {snapshot.current:.3f}A exceeds {current_limit_a:.3f}A"
        )
        trip_activated, tripped_state = trip_safety(
            reason=trip_reason,
            source="sensor-guardian",
        )

        stop_requested = False
        try:
            _post_motor_stop(self._host, timeout=self._stop_timeout_sec)
            stop_requested = True
        except Exception:
            logger.exception("No se pudo llamar /api/motor/stop tras safety trip.")

        alarm_enqueued = False
        if trip_activated and self._resolved_alarm_enabled():
            alarm_enqueued = _queue_overcurrent_alarm(
                snapshot=snapshot,
                current_limit_a=current_limit_a,
                trigger_count=trigger_count,
            )

        logger.warning(
            "Safety trip activado por sensor-guardian. current=%.3fA limit=%.3fA voltage=%sV power=%sW",
            snapshot.current,
            current_limit_a,
            snapshot.voltage,
            snapshot.power,
        )
        self._consecutive_over = 0
        return GuardianCheckResult(
            status="trip_triggered",
            snapshot=snapshot,
            current_limit_a=current_limit_a,
            trigger_count=trigger_count,
            consecutive_over=trigger_count,
            over_limit=True,
            safety_active=tripped_state.active,
            trip_activated=trip_activated,
            stop_requested=stop_requested,
            alarm_enqueued=alarm_enqueued,
            trip_reason=tripped_state.reason,
        )

    def run_forever(self, *, once: bool = False) -> None:
        while True:
            result = self.check_once()
            logger.info(json.dumps(result.to_dict(), ensure_ascii=False))
            if once:
                return
            time.sleep(self._resolved_poll_sec())

    def close(self) -> None:
        if self._suite is not None:
            try:
                if self._suite_factory is get_sensor_suite:
                    reset_sensor_suite()
                else:
                    self._suite.close()
            except Exception:
                logger.debug("Error cerrando suite de sensores", exc_info=True)
            self._suite = None
