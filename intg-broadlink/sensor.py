"""
Temperature and humidity sensor entities of a Broadlink RM with a sensor cable (BL-12).

Adapted from upstream v1.4.0's sensor.py (same entity ids, names, units and device
classes, so a later move to it keeps the entities). Different: a sensor keeps showing
its last reading across reconnects and a failed read, and shows unavailable only before
its first reading, after two failed reads in a row, and while the Broadlink does not
answer. (ucapi-framework also shows every entity of a disconnected device unavailable,
standby included; the reading comes back as soon as the Broadlink reconnects.)

:copyright: (c) 2026 by madalone.
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

from config_manager import BroadlinkConfig
from rm import Broadlink
from ucapi import EntityTypes, sensor
from ucapi_framework import create_entity_id
from ucapi_framework.entities import SensorEntity


class BroadlinkSensor(SensorEntity):
    """One temperature or humidity reading of a Broadlink."""

    def __init__(
        self, config_device: BroadlinkConfig, device: Broadlink, measurement: str
    ):
        """Create the entity: a stable id, the native unit."""
        self._device = device
        self._measurement = measurement
        temperature = measurement == "temperature"
        super().__init__(
            create_entity_id(EntityTypes.SENSOR, config_device.identifier, measurement),
            f"{config_device.name} {measurement.title()}",
            features=[],
            attributes={
                sensor.Attributes.STATE: sensor.States.UNKNOWN,
                sensor.Attributes.UNIT: "°C" if temperature else "%",
            },
            device_class=(
                sensor.DeviceClasses.TEMPERATURE
                if temperature
                else sensor.DeviceClasses.HUMIDITY
            ),
            options={sensor.Options.NATIVE_UNIT: "°C"} if temperature else None,
        )
        self.subscribe_to_device(device)

    async def sync_state(self) -> None:
        """Show the last reading, or unavailable (see the module's note)."""
        value = self._device.sensor_value(self._measurement)
        if value is None:
            self.update({sensor.Attributes.STATE: sensor.States.UNAVAILABLE})
            return
        self.update(
            {sensor.Attributes.STATE: sensor.States.ON, sensor.Attributes.VALUE: value}
        )


def create_sensor_entities(
    config_device: BroadlinkConfig, device: Broadlink
) -> list[BroadlinkSensor]:
    """Return one entity per measurement setup found on this Broadlink."""
    return [
        BroadlinkSensor(config_device, device, name)
        for name in device.supported_measurements
    ]
