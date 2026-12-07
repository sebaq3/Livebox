"""Config flow to configure an Arcadyan Livebox."""

import logging
from collections.abc import Mapping
from time import time
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .auth import (
    InvalidAuth,
    RouterConnectionError,
    async_authenticate,
    is_login_redirect,
)
from .const import (
    CONF_TRACKING_TIMEOUT,
    DEFAULT_HOST,
    DEFAULT_PORT,
    DEFAULT_TRACKING_TIMEOUT,
    DOMAIN,
)

DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST, default=DEFAULT_HOST): str,
        vol.Required(CONF_PASSWORD): str,
        vol.Required(CONF_PORT, default=DEFAULT_PORT): cv.port,
    }
)

_LOGGER = logging.getLogger(__name__)


class LiveboxFlowHandler(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a Livebox config flow."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry):
        """Get the options flow."""
        return LiveboxOptionsFlowHandler()

    async def _async_validate_input(
        self, user_input: Mapping[str, Any]
    ) -> tuple[dict[str, Any] | None, dict[str, str]]:
        """Verify connectivity and credentials against the router."""
        host = user_input.get(CONF_HOST)
        password = user_input.get(CONF_PASSWORD)
        if not isinstance(host, str) or not host.strip() or not password:
            return None, {"base": "cannot_connect"}

        host = host.strip()
        data = {
            CONF_HOST: host,
            CONF_PASSWORD: password,
            CONF_PORT: user_input.get(CONF_PORT, DEFAULT_PORT),
        }
        session = async_create_clientsession(
            self.hass,
            cookie_jar=aiohttp.CookieJar(unsafe=True),
            timeout=aiohttp.ClientTimeout(total=10),
            auto_cleanup=False,
        )
        try:
            base_url = f"http://{host}:{data[CONF_PORT]}"
            token = await async_authenticate(session, host, data[CONF_PORT], password)
            timestamp = int(time() * 1000)
            async with session.get(
                f"{base_url}/cgi/cgi_clients.js",
                params={"_tn": token, "_t": timestamp, "_": timestamp},
            ) as response:
                if response.status in (401, 403):
                    return None, {"base": "login_incorrect"}
                if response.status != 200:
                    return None, {"base": "cannot_connect"}
                if is_login_redirect(await response.text()):
                    return None, {"base": "login_incorrect"}
        except InvalidAuth:
            return None, {"base": "login_incorrect"}
        except (
            aiohttp.ClientError,
            TimeoutError,
            ValueError,
            RouterConnectionError,
        ) as err:
            _LOGGER.warning("Unable to validate Livebox connection: %s", err)
            return None, {"base": "cannot_connect"}
        finally:
            session.detach()

        return data, {}

    def _get_data_schema(
        self, suggested_values: Mapping[str, Any] | None = None
    ) -> vol.Schema:
        """Build the config form schema."""
        schema = DATA_SCHEMA
        if suggested_values:
            schema = self.add_suggested_values_to_schema(schema, suggested_values)
        return schema

    async def async_step_import(
        self, import_config: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Import a config entry."""
        return await self.async_step_user(import_config)

    async def async_step_user(
        self, user_input: Mapping[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle a flow initialized by the user."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data, errors = await self._async_validate_input(user_input)
            if data:
                await self.async_set_unique_id(data[CONF_HOST].lower().rstrip("."))
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"Livebox Arcadyan ({data[CONF_HOST]})",
                    data=data,
                )

        return self.async_show_form(
            step_id="user", data_schema=self._get_data_schema(), errors=errors
        )

    async def async_step_reconfigure(
        self, user_input: Mapping[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle a reconfiguration flow."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            data, errors = await self._async_validate_input(user_input)
            if data:
                await self.async_set_unique_id(data[CONF_HOST].lower().rstrip("."))
                self._abort_if_unique_id_mismatch()
                return self.async_update_reload_and_abort(entry, data=data)

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self._get_data_schema(entry.data),
            errors=errors,
        )

    async def async_step_reauth(
        self, _entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start reauthentication after the router rejects stored credentials."""
        entry = self._get_reauth_entry()
        await self.async_set_unique_id(entry.unique_id)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: Mapping[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Request a replacement router password."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data, errors = await self._async_validate_input(
                {
                    **entry.data,
                    CONF_PASSWORD: user_input[CONF_PASSWORD],
                }
            )
            if data:
                return self.async_update_reload_and_abort(entry, data=data)

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): str}),
            errors=errors,
        )


class LiveboxOptionsFlowHandler(config_entries.OptionsFlowWithReload):
    """Handle tracking options."""

    async def async_step_init(
        self, user_input: Mapping[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure the device tracker timeout."""
        if user_input:
            return self.async_create_entry(title="", data=user_input)

        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required(
                            CONF_TRACKING_TIMEOUT,
                            default=DEFAULT_TRACKING_TIMEOUT,
                        ): vol.All(int, vol.Range(min=0)),
                    }
                ),
                self.config_entry.options,
            ),
        )
