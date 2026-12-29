from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DOMAIN
from .store import SlideshowStore


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    store: SlideshowStore = hass.data[DOMAIN][entry.entry_id]["store"]
    async_add_entities([
        PauseSwitch(entry, store),
        PauseWhenUnwatchedSwitch(entry, store),
        ResumeShuffleSwitch(entry, store),
        CropDebugSwitch(entry, store),
    ])


class _StoreSwitch(SwitchEntity, RestoreEntity):
    """A switch for one on/off setting in the store, restored at startup."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    # The setting's name in the store.
    _setting: str
    # Ends the unique ID when it differs from the setting's name.
    _unique_suffix: str | None = None

    def __init__(self, entry: ConfigEntry, store: SlideshowStore) -> None:
        self.entry = entry
        self.store = store
        self._attr_unique_id = f"{entry.entry_id}_{self._unique_suffix or self._setting}"

    @property
    def is_on(self) -> bool:
        return bool(getattr(self.store, self._setting))

    @property
    def device_info(self):
        return {
            "identifiers": {(DOMAIN, self.entry.entry_id)},
            "name": f"Album Slideshow {self.entry.title}",
            "manufacturer": "Album Slideshow",
        }

    def _set(self, value: bool) -> None:
        setattr(self.store, self._setting, value)
        self.store.notify()

    async def async_turn_on(self, **kwargs) -> None:
        self._set(True)

    async def async_turn_off(self, **kwargs) -> None:
        self._set(False)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.store.add_listener(self.async_write_ha_state)
        old = await self.async_get_last_state()
        if old is not None and old.state in ("on", "off"):
            self._set(old.state == "on")


class PauseSwitch(_StoreSwitch):
    _attr_icon = "mdi:pause"
    _attr_name = "Pause slideshow"
    _setting = "paused"


class PauseWhenUnwatchedSwitch(_StoreSwitch):
    """Hold the slideshow while no card or live stream is showing it."""

    _attr_icon = "mdi:eye-off-outline"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_name = "Pause when not viewed"
    _setting = "pause_when_unwatched"


class ResumeShuffleSwitch(_StoreSwitch):
    """Carry on the random-order cycle after a restart."""

    _attr_icon = "mdi:shuffle-variant"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_name = "Continue shuffle after restart"
    _setting = "resume_shuffle"


class CropDebugSwitch(_StoreSwitch):
    """Overlay face boxes, a centre crosshair and a crop summary on slides."""

    _attr_icon = "mdi:face-recognition"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_name = "Crop debug overlay"
    _setting = "face_debug"
    _unique_suffix = "crop_debug"
