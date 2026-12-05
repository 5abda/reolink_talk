"""Reolink Talk: play audio (music, TTS, announcements) through Reolink camera
speakers, as standalone Home Assistant media players.

Fully independent of the core `reolink` integration: it opens its own Baichuan
session to each configured camera/NVR and discovers which channels support
two-way audio by probing TalkAbility.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .baichuan import AuthFailed, BaichuanClient, CannotConnect
from .const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME, DEFAULT_PORT
from .http_api import ReolinkHttp
from .talk import TalkError, TalkSession

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [Platform.MEDIA_PLAYER]


@dataclass
class ReolinkTalkData:
    """Runtime data shared across platforms."""

    client: BaichuanClient
    http: ReolinkHttp
    channels: list[int] = field(default_factory=list)
    # channel -> current speaker volume (0-100); only channels whose volume the
    # HTTP API exposes appear here, and those entities get a volume slider.
    volumes: dict[int, int] = field(default_factory=dict)


type ReolinkTalkEntry = ConfigEntry[ReolinkTalkData]


async def discover_talk_channels(client: BaichuanClient) -> list[int]:
    """Return channels that accept talk, from channelNum, probing each."""
    try:
        count = int(client.device_info.get("channelNum", "1"))
    except ValueError:
        count = 1
    channels: list[int] = []
    for channel in range(max(count, 1)):
        try:
            ability = await TalkSession(client, channel).get_ability()
            ability.pick_config()
        except (TalkError, CannotConnect) as err:
            _LOGGER.debug("ch%s: no talk support (%s)", channel, err)
            continue
        channels.append(channel)
    return channels


async def async_setup_entry(hass: HomeAssistant, entry: ReolinkTalkEntry) -> bool:
    client = BaichuanClient(
        entry.data[CONF_HOST],
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
        entry.data.get(CONF_PORT, DEFAULT_PORT),
    )
    try:
        await client.login()
        channels = await discover_talk_channels(client)
    except AuthFailed as err:
        await client.close()
        raise ConfigEntryAuthFailed(str(err)) from err
    except CannotConnect as err:
        await client.close()
        raise ConfigEntryNotReady(str(err)) from err

    if not channels:
        await client.close()
        _LOGGER.warning(
            "%s: no channels support two-way audio; nothing to add",
            entry.data[CONF_HOST],
        )
        # Still set up so the device shows; just no entities.

    # Speaker volume rides on the HTTP API (SetAudioCfg); best-effort, since
    # some models disable HTTP and only speak Baichuan.
    http = ReolinkHttp(
        entry.data[CONF_HOST],
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
        async_get_clientsession(hass),
    )
    volumes: dict[int, int] = {}
    for channel in channels:
        vol = await http.get_volume(channel)
        if vol is not None:
            volumes[channel] = vol
    if channels and not volumes:
        _LOGGER.info(
            "%s: speaker volume not available over HTTP; volume control disabled",
            entry.data[CONF_HOST],
        )

    entry.runtime_data = ReolinkTalkData(
        client=client, http=http, channels=channels, volumes=volumes
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ReolinkTalkEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.client.close()
    return unloaded
