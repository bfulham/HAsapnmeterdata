"""Base entities for SA Power Networks Meter Data."""

from __future__ import annotations

from typing import Any

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import SAPNCoordinator


class SAPNAccountEntity(CoordinatorEntity[SAPNCoordinator]):
    """An entity describing the SAPN portal account."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: SAPNCoordinator, key: str) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=f"SAPN {entry.title}",
            manufacturer=MANUFACTURER,
            model="Your Meter Data portal",
            entry_type=DeviceEntryType.SERVICE,
        )


class SAPNMeterEntity(CoordinatorEntity[SAPNCoordinator]):
    """An entity describing one meter (NMI)."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: SAPNCoordinator, nmi: str, key: str) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._nmi = nmi
        self._attr_unique_id = f"{nmi}_{key}"
        self._attr_translation_key = key

    @property
    def device_info(self) -> DeviceInfo:
        """Return the meter's device, linked to the account device."""
        entry = self.coordinator.config_entry
        parent = (DOMAIN, entry.entry_id)
        via: dict[str, Any]
        if hasattr(dr, "async_get_device_id_by_identifier"):
            # The account device is registered when the account entity is added,
            # which happens first. Link only once it exists: an unknown
            # via_device_id makes Home Assistant reject the entity.
            try:
                via = {
                    "via_device_id": dr.async_get_device_id_by_identifier(
                        self.coordinator.hass, parent, config_entry_id=entry.entry_id
                    )
                }
            except ValueError:
                via = {}
        else:
            # Home Assistant before 2026.8 has no via_device_id.
            via = {"via_device": parent}
        return DeviceInfo(
            identifiers={(DOMAIN, self._nmi)},
            name=f"SAPN {self.coordinator.meter_name(self._nmi)}",
            manufacturer=MANUFACTURER,
            model="Interval meter",
            serial_number=self._nmi,
            entry_type=DeviceEntryType.SERVICE,
            **via,
        )

    @property
    def available(self) -> bool:
        """Return whether the meter is still selected."""
        return super().available and self._nmi in self.coordinator.data.meters
