"""
Temperature and humidity readings of a Broadlink RM with a sensor cable (BL-12).

Adapted from upstream v1.4.0's measurements.py (same limits) for python-broadlink 0.19.0,
whose ``check_sensors()`` is a blocking call: the callers run it off the event loop.

:copyright: (c) 2026 by madalone.
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

import math
from typing import Any

# The readings a device can give, with the range a real one falls in (upstream's).
MEASUREMENT_LIMITS: dict[str, tuple[float, float]] = {
    "temperature": (-100.0, 200.0),
    "humidity": (0.0, 100.0),
}
# Some RM4 firmware answers exactly -7 °C at times; Home Assistant keeps the previous
# value then (its broadlink updater.py, issue #42100).
GLITCH_TEMPERATURE = -7.0


def valid_measurements(readings: Any) -> dict[str, float]:
    """Return the readings that are finite numbers within their limits."""
    if not isinstance(readings, dict):
        return {}
    valid = {}
    for name, (minimum, maximum) in MEASUREMENT_LIMITS.items():
        value = readings.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        value = float(value)
        if math.isfinite(value) and minimum <= value <= maximum:
            valid[name] = value
    return valid


def detect_measurements(readings: Any) -> list[str]:
    """Return the measurements a device has, from one reading at setup.

    An RM4 mini or RM4 pro without the sensor cable answers 0 for both values, without
    an error. As Home Assistant does (its broadlink sensor.py: "optional sensors that
    read 0 when absent"), a value of exactly 0 counts as no sensor.
    """
    return sorted(
        name for name, value in valid_measurements(readings).items() if value != 0
    )


def read_quickly(client: Any, timeout: float) -> Any:
    """Read the sensors with ``timeout`` (blocking; run it off the event loop).

    python-broadlink 0.19.0 has no per-call timeout: the device's ``timeout`` is set for
    this call and put back afterwards. The caller holds the device's I/O lock until this
    returns, so no other call runs on the client meanwhile.
    """
    saved = client.timeout
    client.timeout = timeout
    try:
        return client.check_sensors()
    finally:
        client.timeout = saved
