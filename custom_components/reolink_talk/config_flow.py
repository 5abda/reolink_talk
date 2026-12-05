"""Config flow for Reolink Talk (standalone), with active network discovery."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from .baichuan import AuthFailed, BaichuanClient, CannotConnect
from .const import (
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USERNAME,
    DEFAULT_PORT,
    DOMAIN,
)
from .discovery import async_discover

_LOGGER = logging.getLogger(__name__)

MANUAL = "__manual__"


class ReolinkTalkConfigFlow(ConfigFlow, domain=DOMAIN):
    """One config entry per camera or NVR."""

    VERSION = 1

    def __init__(self) -> None:
        self._discovered_host: str | None = None
        self._scan_results: list[str] = []

    async def _validate(self, data: dict[str, Any]) -> dict[str, str]:
        """Return parsed device info, or raise AuthFailed / CannotConnect."""
        client = BaichuanClient(
            data[CONF_HOST],
            data[CONF_USERNAME],
            data[CONF_PASSWORD],
            data.get(CONF_PORT, DEFAULT_PORT),
        )
        try:
            return await client.login()
        finally:
            await client.close()

    def _configured_hosts(self) -> set[str]:
        return {
            e.data.get(CONF_HOST)
            for e in self._async_current_entries()
            if e.data.get(CONF_HOST)
        }

    # --- entry point: scan, then let the user pick or go manual ---------
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            choice = user_input[CONF_HOST]
            if choice == MANUAL:
                return await self.async_step_manual()
            self._discovered_host = choice
            return await self.async_step_manual()

        # First visit: actively scan the network for cameras.
        try:
            found = await async_discover(self.hass)
        except Exception:  # noqa: BLE001 - discovery is best effort
            _LOGGER.exception("Reolink Talk discovery failed")
            found = []
        configured = self._configured_hosts()
        self._scan_results = [ip for ip in found if ip not in configured]

        if not self._scan_results:
            # Nothing new found: fall straight through to manual entry.
            return await self.async_step_manual()

        options = {ip: ip for ip in self._scan_results}
        options[MANUAL] = "Enter a camera manually"
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required(CONF_HOST): vol.In(options)}),
            description_placeholders={"count": str(len(self._scan_results))},
        )

    # --- manual / credentials ------------------------------------------
    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                info = await self._validate(user_input)
            except AuthFailed:
                errors["base"] = "invalid_auth"
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error validating Reolink camera")
                errors["base"] = "unknown"
            else:
                secret = info.get("secretCode")
                unique = secret or (
                    f"{user_input[CONF_HOST]}:{user_input.get(CONF_PORT, DEFAULT_PORT)}"
                )
                await self.async_set_unique_id(unique)
                self._abort_if_unique_id_configured(
                    updates={CONF_HOST: user_input[CONF_HOST]}
                )
                title = (
                    user_input.get(CONF_NAME)
                    or info.get("name")
                    or info.get("type", user_input[CONF_HOST])
                )
                return self.async_create_entry(title=title, data=user_input)
            defaults = user_input
        else:
            defaults = {CONF_HOST: self._discovered_host or ""}

        return self.async_show_form(
            step_id="manual",
            data_schema=self._manual_schema(defaults),
            errors=errors,
        )

    def _manual_schema(self, defaults: dict[str, Any]) -> vol.Schema:
        return vol.Schema(
            {
                vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, "")): str,
                vol.Required(
                    CONF_USERNAME, default=defaults.get(CONF_USERNAME, "admin")
                ): str,
                vol.Required(CONF_PASSWORD): str,
                vol.Optional(
                    CONF_PORT, default=defaults.get(CONF_PORT, DEFAULT_PORT)
                ): int,
                vol.Optional(CONF_NAME): str,
            }
        )

    # --- passive DHCP discovery ----------------------------------------
    async def async_step_dhcp(
        self, discovery_info: DhcpServiceInfo
    ) -> ConfigFlowResult:
        if discovery_info.ip in self._configured_hosts():
            return self.async_abort(reason="already_configured")
        self._discovered_host = discovery_info.ip
        self.context["title_placeholders"] = {
            "name": discovery_info.hostname or discovery_info.ip
        }
        return await self.async_step_manual()
