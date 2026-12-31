"""Portal readings and consumption summaries."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import PERCENTAGE, UnitOfTime, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .billing import FIELDS
from .coordinator import WaterConfigEntry, WaterCoordinator
from .entity import WaterEntity
from .history import PARIS, summarize
from .intervals import average_24h, last_hours

PERIOD_KEYS = {
    "previous_month_volume": "previous_m3",
    "month_cost": "month_eur",
    "year_cost": "year_eur",
    "month_change": "change_pct",
}

SENSORS = (
    SensorEntityDescription(
        key="previous_month_volume",
        device_class=SensorDeviceClass.VOLUME,
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        suggested_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        suggested_display_precision=3,
    ),
    SensorEntityDescription(
        key="month_change",
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
    ),
    *(
        SensorEntityDescription(
            key=metric,
            device_class=SensorDeviceClass.MONETARY,
            native_unit_of_measurement="EUR",
            suggested_display_precision=2,
        )
        for metric in ("month_cost", "year_cost")
    ),
    SensorEntityDescription(key="last_sync", device_class=SensorDeviceClass.TIMESTAMP),
    SensorEntityDescription(
        key="interval_hours",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.HOURS,
        suggested_display_precision=1,
    ),
    *(
        SensorEntityDescription(
            key=metric,
            device_class=SensorDeviceClass.VOLUME,
            native_unit_of_measurement=UnitOfVolume.LITERS,
            suggested_unit_of_measurement=UnitOfVolume.LITERS,
            suggested_display_precision=1,
        )
        for metric in ("last_normalized", "average_7d", "average_30d")
    ),
    SensorEntityDescription(
        key="meter_index",
        device_class=SensorDeviceClass.WATER,
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        suggested_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        suggested_display_precision=3,
    ),
    SensorEntityDescription(
        key="last_volume",
        device_class=SensorDeviceClass.VOLUME,
        native_unit_of_measurement=UnitOfVolume.LITERS,
        suggested_unit_of_measurement=UnitOfVolume.LITERS,
        suggested_display_precision=0,
    ),
    SensorEntityDescription(key="last_reading", device_class=SensorDeviceClass.TIMESTAMP),
    SensorEntityDescription(
        key="daily_average",
        device_class=SensorDeviceClass.VOLUME,
        native_unit_of_measurement=UnitOfVolume.LITERS,
        suggested_unit_of_measurement=UnitOfVolume.LITERS,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="month_volume",
        device_class=SensorDeviceClass.VOLUME,
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        suggested_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        suggested_display_precision=3,
    ),
    SensorEntityDescription(
        key="year_volume",
        device_class=SensorDeviceClass.VOLUME,
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        suggested_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        suggested_display_precision=3,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: WaterConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the reading sensors."""
    coordinator = entry.runtime_data
    async_add_entities(WaterSensor(coordinator, description) for description in SENSORS)
    added = set()

    def add_optional():
        sensors = []
        for source, keys in FIELDS.items():
            if not coordinator.summary.active(source):
                continue
            for key in keys:
                if key in added:
                    continue
                if key == "invoice_due" and coordinator.summary.value(source, key) is None:
                    continue
                added.add(key)
                sensors.append(ContractSensor(coordinator, source, key))
        if sensors:
            async_add_entities(sensors)

    add_optional()
    entry.async_on_unload(coordinator.async_add_listener(add_optional))


class WaterSensor(WaterEntity, SensorEntity):
    """Expose snapshots without creating a second long-term water series."""

    def __init__(
        self, coordinator: WaterCoordinator, description: SensorEntityDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        """Keep the last observed readings visible during portal outages."""
        return True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self.entity_description.key in ("month_volume", "year_volume", *PERIOD_KEYS):
            self._track_hourly_state()

    @property
    def extra_state_attributes(self) -> dict | None:
        key = self.entity_description.key
        if key == "previous_month_volume":
            return {"partial": self.coordinator.calendar_totals.previous_partial}
        if key == "month_change":
            return {"compared_hours": self.coordinator.calendar_totals.comparison_hours}
        return None

    @property
    def native_value(self) -> datetime | Decimal | float | int | None:
        """Return the dated reading or a period summary."""
        key = self.entity_description.key
        if key == "last_sync":
            return self.coordinator.last_sync
        reading = self.coordinator.latest
        if reading is None:
            return None
        if key in PERIOD_KEYS:
            return getattr(self.coordinator.calendar_totals, PERIOD_KEYS[key])
        rows = self.coordinator.data or ()
        if key == "interval_hours":
            return last_hours(rows)
        if key == "last_normalized":
            return average_24h(rows[-2:])
        if key == "average_7d":
            return average_24h(rows, 7)
        if key == "average_30d":
            return average_24h(rows, 30)
        if key == "meter_index":
            return reading.index_litres / 1000
        if key == "last_volume":
            return reading.volume_litres
        if key == "last_reading":
            return reading.measured_at

        summary = summarize(self.coordinator.totals_readings, datetime.now(PARIS).date())
        return {
            "daily_average": summary.average_litres,
            "month_volume": summary.month_m3,
            "year_volume": summary.year_m3,
        }[key]


class ContractSensor(WaterEntity, SensorEntity):
    """Optional snapshots. Do not feed billing amounts into Energy."""

    def __init__(self, coordinator, source, key):
        super().__init__(coordinator, key)
        self.source = source
        self.key = key
        if key == "reading_kind":
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = ["actual", "estimated"]
        elif key in ("provider_average", "provider_threshold"):
            self._attr_native_unit_of_measurement = "L/d" if key == "provider_average" else "L"
            self._attr_suggested_display_precision = 1 if key == "provider_average" else 0
        elif key.endswith("_date"):
            self._attr_device_class = SensorDeviceClass.DATE
        elif key != "invoice_month":
            self._attr_device_class = SensorDeviceClass.MONETARY
            self._attr_native_unit_of_measurement = "EUR"
            self._attr_suggested_display_precision = 2

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if self.source == "schedule":
            self._track_hourly_state()

    @property
    def available(self):
        return self.coordinator.summary.active(self.source)

    @property
    def native_value(self):
        value = self.coordinator.summary.value(self.source, self.key)
        if value is None or self.key in ("invoice_month", "reading_kind"):
            return value
        if self.key.endswith("_date"):
            return date.fromisoformat(value)
        return Decimal(value)

    @property
    def extra_state_attributes(self):
        record = self.coordinator.summary.cache.get(self.source, {})
        if self.available and record.get("ok"):
            attributes = {"last_success": record["fetched"]}
            if self.source == "average" and record["values"]:
                for key in ("period_start", "period_end"):
                    attributes[key] = record["values"][key]
            return attributes
        return None
