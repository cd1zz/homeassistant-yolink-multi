"""The YoLink Multi-Home integration.

This integration supports multiple YoLink homes using UAC (User Access Credentials).
Based on the official YoLink integration by @matrixd2.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from typing import Any

from yolink.const import ATTR_DEVICE_SMART_REMOTER, ATTR_DEVICE_SWITCH
from yolink.device import YoLinkDevice
from yolink.exception import YoLinkAuthFailError, YoLinkClientError
from yolink.home_manager import YoLinkHome
from yolink.message_listener import MessageListener

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import aiohttp_client, device_registry as dr

from . import api
from .const import (
    ATTR_LORA_INFO,
    CONF_HOME_ID,
    CONF_IGNORED_DEVICES,
    CONF_SECRET_KEY,
    CONF_UAID,
    DOMAIN,
    SUPPORTED_REMOTERS,
    YOLINK_EVENT,
)
from .coordinator import YoLinkCoordinator
from .device_trigger import CONF_LONG_PRESS, CONF_SHORT_PRESS

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.COVER,
    Platform.LIGHT,
    Platform.LOCK,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SIREN,
    Platform.SWITCH,
    Platform.VALVE,
]


class YoLinkHomeMessageListener(MessageListener):
    """YoLink home message listener."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Init YoLink home message listener."""
        self._hass = hass
        self._entry = entry

    def on_message(self, device: YoLinkDevice, msg_data: dict[str, Any]) -> None:
        """On YoLink home message received."""
        entry_data = self._hass.data[DOMAIN].get(self._entry.entry_id)
        if not entry_data:
            return
        device_coordinators = entry_data.device_coordinators
        if not device_coordinators:
            return
        device_coordinator: YoLinkCoordinator = device_coordinators.get(
            device.device_id
        )
        if device_coordinator is None:
            return
        device_coordinator.dev_online = True
        if (loraInfo := msg_data.get(ATTR_LORA_INFO)) is not None:
            device_coordinator.dev_net_type = loraInfo.get("devNetType")
        device_coordinator.async_set_updated_data(msg_data)
        # handling events
        if (
            device_coordinator.device.device_type
            in [ATTR_DEVICE_SMART_REMOTER, ATTR_DEVICE_SWITCH]
            and msg_data.get("event") is not None
        ):
            device_registry = dr.async_get(self._hass)
            # Use home_id in device identifier for multi-home support
            home_id = self._entry.data.get(CONF_HOME_ID)
            device_identifier = (
                f"{home_id}_{device_coordinator.device.device_id}"
                if home_id
                else device_coordinator.device.device_id
            )
            device_entry = device_registry.async_get_device(
                identifiers={(DOMAIN, device_identifier)}
            )
            if device_entry is None:
                return
            key_press_type = None
            if msg_data["event"]["type"] == "Press":
                key_press_type = CONF_SHORT_PRESS
            else:
                key_press_type = CONF_LONG_PRESS
            button_idx = msg_data["event"]["keyMask"]
            event_data = {
                "type": f"button_{button_idx}_{key_press_type}",
                "device_id": device_entry.id,
            }
            self._hass.bus.async_fire(YOLINK_EVENT, event_data)


@dataclass
class YoLinkHomeStore:
    """YoLink home store."""

    home_instance: YoLinkHome
    device_coordinators: dict[str, YoLinkCoordinator]
    home_id: str
    ignored_devices: set[str]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up YoLink Multi-Home from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    # Get UAC credentials from config entry
    uaid = entry.data[CONF_UAID]
    secret_key = entry.data[CONF_SECRET_KEY]
    home_id = entry.data.get(CONF_HOME_ID)

    # Create UAC authentication manager
    session = aiohttp_client.async_get_clientsession(hass)
    auth_mgr = api.YoLinkUACAuth(session, uaid, secret_key)

    # Initialize YoLink home
    yolink_home = YoLinkHome()
    try:
        async with asyncio.timeout(10):
            await yolink_home.async_setup(
                auth_mgr, YoLinkHomeMessageListener(hass, entry)
            )
    except YoLinkAuthFailError as yl_auth_err:
        raise ConfigEntryAuthFailed from yl_auth_err
    except (YoLinkClientError, TimeoutError) as err:
        raise ConfigEntryNotReady from err

    device_coordinators = {}

    # Reverse mapping for device pairing
    device_pairing_mapping = {}
    for device in yolink_home.get_devices():
        if (parent_id := device.get_paired_device_id()) is not None:
            device_pairing_mapping[parent_id] = device.device_id

    ignored_devices = set(entry.options.get(CONF_IGNORED_DEVICES, []))

    # Create device coordinators
    for device in yolink_home.get_devices():
        # Skip devices the user deleted from Home Assistant
        if device.device_id in ignored_devices:
            continue

        # Skip unsupported remoters
        if (
            device.device_type == ATTR_DEVICE_SMART_REMOTER
            and device.device_model_name not in SUPPORTED_REMOTERS
        ):
            continue

        # Get paired device if exists
        paired_device: YoLinkDevice | None = None
        if (
            paired_device_id := device_pairing_mapping.get(device.device_id)
        ) is not None:
            paired_device = yolink_home.get_device(paired_device_id)

        device_coordinator = YoLinkCoordinator(hass, entry, device, paired_device)
        try:
            await device_coordinator.async_config_entry_first_refresh()
        except ConfigEntryNotReady:
            # Not failure by fetching device state
            device_coordinator.data = {}
        device_coordinators[device.device_id] = device_coordinator

    # Store data
    hass.data[DOMAIN][entry.entry_id] = YoLinkHomeStore(
        yolink_home, device_coordinators, home_id, ignored_devices
    )

    # Migrate legacy device identifiers and clean up devices no longer
    # associated to the account
    device_registry = dr.async_get(hass)
    device_entries = dr.async_entries_for_config_entry(device_registry, entry.entry_id)
    for device_entry in device_entries:
        for identifier in device_entry.identifiers:
            if identifier[0] == DOMAIN:
                # Extract device_id from identifier (format: "home_id_device_id" or "device_id")
                device_identifier = identifier[1]
                device_id = (
                    device_identifier.removeprefix(f"{home_id}_")
                    if home_id
                    else device_identifier
                )
                if device_coordinators.get(device_id) is None:
                    device_registry.async_update_device(
                        device_entry.id, remove_config_entry_id=entry.entry_id
                    )
                elif home_id and device_identifier == device_id:
                    # Device registered before identifiers were prefixed with
                    # home_id; migrate in place so entities keep their device
                    # instead of spawning a duplicate.
                    new_identifier = (DOMAIN, f"{home_id}_{device_id}")
                    if (
                        device_registry.async_get_device(
                            identifiers={new_identifier}
                        )
                        is None
                    ):
                        device_registry.async_update_device(
                            device_entry.id, new_identifiers={new_identifier}
                        )
                    else:
                        # A prefixed duplicate already exists; drop the
                        # legacy device in favor of it.
                        device_registry.async_update_device(
                            device_entry.id, remove_config_entry_id=entry.entry_id
                        )

    # Set up platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    async def async_yolink_unload(event) -> None:
        """Unload YoLink."""
        await yolink_home.async_unload()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, async_yolink_unload)
    )
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload when a deleted device is restored from the options flow.

    Deleting a device only adds to the ignore list and needs no reload.
    """
    store: YoLinkHomeStore | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if store is None:
        return
    ignored = set(entry.options.get(CONF_IGNORED_DEVICES, []))
    restored = store.ignored_devices - ignored
    store.ignored_devices = ignored
    if restored:
        await hass.config_entries.async_reload(entry.entry_id)


def _device_id_from_entry(
    device_entry: dr.DeviceEntry, home_id: str | None
) -> str | None:
    """Return the YoLink device id behind a device registry entry."""
    for domain, identifier in device_entry.identifiers:
        if domain == DOMAIN:
            return identifier.removeprefix(f"{home_id}_") if home_id else identifier
    return None


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow the user to delete a device from the UI.

    The device stays on the YoLink account, so remember it in the entry's
    options and skip it on later setups; otherwise it would come back on the
    next reload or restart.
    """
    device_id = _device_id_from_entry(
        device_entry, config_entry.data.get(CONF_HOME_ID)
    )
    if device_id is None:
        return True
    ignored = list(config_entry.options.get(CONF_IGNORED_DEVICES, []))
    if device_id not in ignored:
        ignored.append(device_id)
        hass.config_entries.async_update_entry(
            config_entry,
            options={**config_entry.options, CONF_IGNORED_DEVICES: ignored},
        )
    if (store := hass.data.get(DOMAIN, {}).get(config_entry.entry_id)) is not None:
        store.device_coordinators.pop(device_id, None)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await hass.data[DOMAIN][entry.entry_id].home_instance.async_unload()
        hass.data[DOMAIN].pop(entry.entry_id)
    return unload_ok
