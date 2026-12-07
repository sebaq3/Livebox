"""Diagnostic sensors for Livebox clients."""

from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorEntityDescription
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import LiveboxConfigEntry
from .const import DOMAIN
from .coordinator import LiveboxDataUpdateCoordinator

_DIAGNOSTIC_FIELDS: tuple[tuple[str, str], ...] = (
    ("mac_address", "Key"),
    ("ip_address", "IPAddress"),
    ("device_type", "DeviceType"),
    ("last_connection", "LastConnection"),
)
_SENSOR_DESCRIPTIONS = {
    key: SensorEntityDescription(
        key=key,
        translation_key=key,
        entity_category=EntityCategory.DIAGNOSTIC,
    )
    for key, _ in _DIAGNOSTIC_FIELDS
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LiveboxConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up diagnostic client sensors."""
    coordinator = entry.runtime_data
    tracked: set[str] = set()

    @callback
    def async_update_router() -> None:
        """Add diagnostic sensors for newly discovered client data."""
        entities = []
        for device_key, device in coordinator.data.get("devices", {}).items():
            for field_key, field_name in _DIAGNOSTIC_FIELDS:
                if not device.get(field_name):
                    continue
                unique_id = f"{coordinator.unique_id}_{device_key}_{field_key}"
                if unique_id in tracked:
                    continue
                tracked.add(unique_id)
                entities.append(
                    LiveboxDiagnosticSensor(
                        coordinator,
                        device_key,
                        device,
                        _SENSOR_DESCRIPTIONS[field_key],
                        field_name,
                    )
                )
        if entities:
            async_add_entities(entities)

    entry.async_on_unload(coordinator.async_add_listener(async_update_router))
    async_update_router()


class LiveboxDiagnosticSensor(
    CoordinatorEntity[LiveboxDataUpdateCoordinator], SensorEntity
):
    """Expose one available client property as a diagnostic sensor."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = True

    def __init__(
        self,
        coordinator: LiveboxDataUpdateCoordinator,
        device_key: str,
        device: dict[str, Any],
        description: SensorEntityDescription,
        field_name: str,
    ) -> None:
        """Initialize the client diagnostic sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._device_key = device_key
        self._device = device
        self._field_name = field_name
        self._attr_unique_id = f"{coordinator.unique_id}_{device_key}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_key)},
            name=f"Livebox {device.get('Name') or 'Unknown'}",
            via_device_id=coordinator.get_parent_device_id(),
        )

    @property
    def native_value(self) -> str | None:
        """Return the current value for this diagnostic property."""
        value = self._device.get(self._field_name)
        return str(value) if value is not None else None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Refresh the property from the latest router response."""
        self._device = self.coordinator.data.get("devices", {}).get(
            self._device_key, {}
        )
        self.async_write_ha_state()
