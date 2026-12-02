"""The Homevolt Local integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import (
    HomevoltApi,
    HomevoltAuthError,
    HomevoltConnectionError,
    HomevoltRateLimitError,
)
from .const import CONF_ECU_ID, DOMAIN
from .coordinator import HomevoltCoordinator, HomevoltErrorReportCoordinator
from .device import async_migrate_device_identifiers, async_register_ecu_device
from .services import async_setup_services, async_unload_services

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]

type HomevoltConfigEntry = ConfigEntry[HomevoltCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: HomevoltConfigEntry) -> bool:
    """Set up Homevolt Local from a config entry."""
    host = entry.data[CONF_HOST]
    username = entry.data.get(CONF_USERNAME)
    password = entry.data.get(CONF_PASSWORD)

    session = async_get_clientsession(hass)
    api = HomevoltApi(host, password, username, session)

    try:
        # Test connection first
        await api.test_connection()
        # Fetch initial data including EMS for device identification
        initial_data = await api.get_all_data()
    except HomevoltAuthError as err:
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN,
            translation_key="invalid_auth",
            translation_placeholders={"host": host},
        ) from err
    except HomevoltRateLimitError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="rate_limited",
        ) from err
    except HomevoltConnectionError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders={"host": host},
        ) from err

    # The entry's unique ID is the device ID: the reported ecu_id can change with firmware
    coordinator = HomevoltCoordinator(hass, api, host, initial_data, entry.unique_id)
    coordinator.config_entry = entry

    await coordinator.async_config_entry_first_refresh()

    # Non-fatal first refresh: this diagnostic data must never block setup, and older
    # firmware may not serve the endpoint at all (the sensor just stays unavailable).
    error_report = HomevoltErrorReportCoordinator(hass, api, host)
    error_report.config_entry = entry
    await error_report.async_refresh()
    coordinator.error_report_coordinator = error_report

    entry.runtime_data = coordinator

    # Remember the ID the device reports now, so reconfigure and zeroconf discovery
    # still recognise it after a firmware update changed its ecu_id
    reported_id = coordinator.reported_device_id
    if reported_id != entry.unique_id and entry.data.get(CONF_ECU_ID) != reported_id:
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_ECU_ID: reported_id})

    async_migrate_device_identifiers(hass, entry)

    # Register the ECU device up front so the cluster device can reference it by
    # device registry entry id (via_device_id) when the platforms are set up.
    coordinator.ecu_device_entry_id = async_register_ecu_device(hass, entry, coordinator)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    async_setup_services(hass)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: HomevoltConfigEntry) -> bool:
    """Unload a config entry."""
    result = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if result:
        # Remove services if no more entries remain
        remaining = [
            e for e in hass.config_entries.async_entries(DOMAIN) if e.entry_id != entry.entry_id
        ]
        if not remaining:
            async_unload_services(hass)
    return result


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: HomevoltConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow removing a device that is no longer this entry's ECU or cluster device.

    Stale devices are left behind when IDs change, as with firmware 2603.1.15 before
    device IDs were pinned to the entry's unique ID.
    """
    coordinator = entry.runtime_data
    current = {(DOMAIN, coordinator.device_id), (DOMAIN, coordinator.cluster_id)}
    return not device_entry.identifiers & current
