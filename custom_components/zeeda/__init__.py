"""Zeeda (GWM/BYD) EV charger integration for Home Assistant."""

from __future__ import annotations

import logging

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.typing import ConfigType

from .api import ZeedaError
from .const import CONFIG_ENTRY_VERSION, DOMAIN, SERVICE_GET_CHARGE_HISTORY
from .coordinator import ZeedaCoordinator

_LOGGER = logging.getLogger(__name__)

type ZeedaConfigEntry = ConfigEntry[ZeedaCoordinator]

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]


CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

HISTORY_SCHEMA = vol.Schema(
    {
        vol.Required("config_entry_id"): cv.string,
        vol.Required("month"): cv.matches_regex(r"^\d{4}-(0[1-9]|1[0-2])$"),
    }
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the read-only charging history action."""

    async def _get_charge_history(call: ServiceCall) -> ServiceResponse:
        entry = hass.config_entries.async_get_entry(call.data["config_entry_id"])
        if (
            entry is None
            or entry.domain != DOMAIN
            or entry.state is not ConfigEntryState.LOADED
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="entry_not_loaded"
            )
        try:
            return await entry.runtime_data.async_get_charge_history(call.data["month"])
        except (
            ConfigEntryAuthFailed,
            ZeedaError,
            aiohttp.ClientError,
            TimeoutError,
        ) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="history_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_CHARGE_HISTORY,
        _get_charge_history,
        schema=HISTORY_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ZeedaConfigEntry) -> bool:
    coordinator = ZeedaCoordinator(hass, entry)
    try:
        await coordinator.async_setup()
    except ConfigEntryAuthFailed:
        raise
    except (ZeedaError, aiohttp.ClientError, TimeoutError) as err:
        # A cloud hiccup at boot is transient: let HA retry with backoff instead
        # of parking the entry in SETUP_ERROR (which needs a manual reload).
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="cloud_unreachable",
            translation_placeholders={"error": str(err)},
        ) from err
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ZeedaConfigEntry) -> None:
    """Reload when options (e.g. scan interval) change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ZeedaConfigEntry) -> bool:
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        coordinator: ZeedaCoordinator = entry.runtime_data
        await coordinator.async_shutdown()
    return unload_ok


async def async_migrate_entry(hass: HomeAssistant, entry: ZeedaConfigEntry) -> bool:
    """Migrate a config entry to the current version."""
    _LOGGER.debug("Migrating Zeeda entry from version %s", entry.version)
    if entry.version == CONFIG_ENTRY_VERSION:
        return True
    _LOGGER.error("Cannot migrate Zeeda config entry from version %s", entry.version)
    return False


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ZeedaConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow deleting a charger device that is no longer on the account."""
    coordinator: ZeedaCoordinator = entry.runtime_data
    codes = {
        identifier[1]
        for identifier in device_entry.identifiers
        if identifier[0] == DOMAIN
    }
    return not codes & coordinator.chargers.keys()
