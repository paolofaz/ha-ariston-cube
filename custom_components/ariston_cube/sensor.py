"""Original temperature sensors and the Cube S weekly programme."""

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription, SensorStateClass
from homeassistant.const import UnitOfTemperature, UnitOfPressure, UnitOfVolume

from .entity import AristonEntity
from .model import as_temperature
from .schedule_coordinator import get_or_create_weekly_coordinator
from .smc_coordinator import AristonSmcCoordinator
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers import entity_registry as er
from .weekly_program import daily_description

DESCRIPTIONS = (
    SensorEntityDescription(
        key="ZoneMeasuredTemp", translation_key="room_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="ZoneDesiredTemp", translation_key="heating_setpoint",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="DhwTemp", translation_key="dhw_setpoint",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),

    SensorEntityDescription(
        key="ChFlowTemp", translation_key="flow_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="ChFlowSetpointTemp", translation_key="flow_setpoint",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="OutsideTemp", translation_key="outside_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="HeatingCircuitPressure", translation_key="heating_pressure",
        native_unit_of_measurement=UnitOfPressure.BAR,
        device_class=SensorDeviceClass.PRESSURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
)


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = entry.runtime_data
    schedule = get_or_create_weekly_coordinator(hass, entry)
    entities = [AristonTemperature(coordinator, description) for description in DESCRIPTIONS]
    entities.append(AristonWeeklySchedule(schedule, entry.entry_id, coordinator))
    smc = AristonSmcCoordinator(hass, coordinator, entry_id=entry.entry_id)
    # Read-only pointer for the optional manual Energy-hour test. No new
    # sensor, state, unique ID, ledger offset or saved checkpoint is touched.
    coordinator.smc_coordinator = smc
    entities.extend([
        AristonCumulativeGas(smc, "total_heating_smc", "heating_gas_cumulative"),
        AristonCumulativeGas(smc, "total_dhw_smc", "dhw_gas_cumulative"),
    ])
    # Remove only obsolete Ariston Cube registry entries belonging to this
    # config entry. The two raw two-hour entities are no longer exposed;
    # gas_ledger continues to ingest the same two-hour cloud buckets.
    # This never purges Recorder/statistics or touches legacy integration IDs.
    registry = er.async_get(hass)
    for suffix in (
        "smc_midnight_debug",
        "web_smc_heating_smc_today",
        "web_smc_dhw_smc_today",
        "web_smc_heating_smc_2h",
        "web_smc_dhw_smc_2h",
    ):
        unique_id = f"{coordinator.plant_id}_{suffix}"
        old_entity_id = registry.async_get_entity_id(
            "sensor", "ariston_cube", unique_id
        )
        if old_entity_id:
            old_entry = registry.async_get(old_entity_id)
            if old_entry and old_entry.config_entry_id == entry.entry_id:
                registry.async_remove(old_entity_id)

    async_add_entities(entities)

    # Physical Smc report rolls over at midnight. PreviousDay retains
    # the complete final 22:00–00:00 slot, including after 02:00.
    # Read at :10 and :40 after every even hour for timely updates.
    async def _refresh_smc(_now):
        await smc.async_refresh()

    unsubscribe = async_track_time_change(
        hass, _refresh_smc,
        hour=tuple(range(0, 24, 2)),
        minute=(10, 40),
        second=0,
    )
    entry.async_on_unload(unsubscribe)
    entry.async_create_background_task(
        hass, smc.async_refresh(), "Ariston Cube Smc initial read"
    )


class AristonTemperature(AristonEntity, SensorEntity):
    """Temperature read from Ariston dataItems."""

    def __init__(self, coordinator, description):
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self):
        if self.entity_description.key == "HeatingCircuitPressure":
            record = self.record
            if record is None or record.get("unit") not in ("bar", "Bar", "BAR"):
                return None
            result = as_temperature(record)
            return result if result is not None and 0 <= result <= 10 else None
        if self.entity_description.key == "OutsideTemp":
            # Cloud often returns a sentinel equal to its max when no physical
            # outside probe is present; do not present that as real weather.
            record = self.record
            value = as_temperature(record)
            if value is None or value < -60 or value > 70:
                return None
            max_value = record.get("max") if record else None
            if max_value is not None:
                try:
                    if value == float(max_value):
                        return None
                except (ValueError, TypeError, OverflowError):
                    return None
            return value
        if self.entity_description.key in ("ChFlowTemp", "ChFlowSetpointTemp"):
            value = as_temperature(self.record)
            return value if value is not None and 0 <= value <= 120 else None
        return as_temperature(self.record)

    @property
    def available(self):
        return super().available and self.native_value is not None



class AristonWeeklySchedule(AristonEntity, SensorEntity):
    """Read-only day-by-day view of the schedule stored on the Cube S."""

    _attr_name = "Programma settimanale Cube S"
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, schedule_coordinator, entry_id: str, main_coordinator) -> None:
        super().__init__(schedule_coordinator, "weekly_program")
        self._entry_id = entry_id
        self._main_coordinator = main_coordinator

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self._main_coordinator.async_add_listener(self.async_write_ha_state)
        )

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.data:
            return None
        return "Disponibile"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        attributes = {
            "entry_id": self._entry_id,
            "deroga": self._main_coordinator.heating_override,
        }
        if not data:
            return attributes
        return {
            **attributes,
            "gruppi_programma": data["plan_count"],
            **{
                day: daily_description(slices)
                for day, slices in data["days"].items()
            },
        }

    @property
    def available(self) -> bool:
        return super().available and self.native_value is not None





class AristonCumulativeGas(AristonEntity, SensorEntity):
    """Persistent gas amount in m³ at standard conditions (Smc)."""

    _attr_device_class = SensorDeviceClass.GAS
    _attr_native_unit_of_measurement = UnitOfVolume.CUBIC_METERS
    _attr_state_class = SensorStateClass.TOTAL
    _attr_icon = "mdi:meter-gas"

    def __init__(self, coordinator, source_key: str, translation_key: str):
        # NEW unique ID, not the short-lived 0.8.5/0.8.6 experimental
        # Energy statistic that may already exist in some Recorder databases.
        super().__init__(coordinator, "gas_meter_v1_" + source_key)
        self._source_key = source_key
        self._attr_translation_key = translation_key

    @property
    def native_value(self) -> float | None:
        data = self.coordinator.data
        return data.get(self._source_key) if data else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data or {}
        return {
            "volume_reference": "standard conditions (Smc)",
            "histogram_previous_day_verified": data.get("history_complete", False),
            "histogram_periods": data.get("observed_periods", []),
        }

    @property
    def available(self) -> bool:
        return super().available and self.native_value is not None


