import ast
import logging
import re
import time
from datetime import timedelta

import aiohttp
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .auth import (
    InvalidAuth,
    RouterConnectionError,
    async_authenticate,
    is_login_redirect,
)
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
_CLIENT_FIELD_RE = re.compile(r"^client_(hostname|mac|deviceType)(\d+)$", re.IGNORECASE)
_MAX_LOGIN_ATTEMPTS = 3


def _parse_client_devices(response_text):
    """Build tracker records from the router's client, DHCP, and online arrays."""
    configured_clients = {}
    for property_name, _property_id, property_value in re.findall(
        r'addCfg\("([^"]+)",\s*"([^"]*)",\s*"([^"]*)"\);',
        response_text,
    ):
        match = _CLIENT_FIELD_RE.fullmatch(property_name)
        if match:
            field_name, index = match.groups()
            configured_clients.setdefault(index, {})[field_name.lower()] = (
                property_value.strip()
            )

    def extract_array(variable_name):
        assignment = re.search(
            rf"\bvar\s+{re.escape(variable_name)}\s*=\s*\[", response_text
        )
        if assignment is None:
            return []

        start = assignment.end() - 1
        depth = 0
        quote = None
        escaped = False
        for index in range(start, len(response_text)):
            character = response_text[index]
            if quote is not None:
                if escaped:
                    escaped = False
                elif character == "\\":
                    escaped = True
                elif character == quote:
                    quote = None
                continue
            if character in ("'", '"'):
                quote = character
            elif character == "[":
                depth += 1
            elif character == "]":
                depth -= 1
                if depth == 0:
                    try:
                        value = ast.literal_eval(response_text[start : index + 1])
                    except SyntaxError, ValueError:
                        return []
                    return value if isinstance(value, list) else []
        return []

    devices = {}

    def get_device(mac_address):
        if not isinstance(mac_address, str):
            return None
        mac_address = mac_address.strip().upper()
        if not re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", mac_address):
            return None
        return devices.setdefault(
            mac_address,
            {
                "Key": mac_address,
                "Name": mac_address,
                "DeviceType": "",
                "Active": False,
                "IPAddress": None,
            },
        )

    def update_device(device, name=None, ip_address=None, device_type=None):
        if name and name.strip() not in ("--", "unknown"):
            device["Name"] = name.strip()
        if ip_address and ip_address.strip():
            device["IPAddress"] = ip_address.strip()
        if device_type and device_type.strip():
            device["DeviceType"] = device_type.strip()

    for row in extract_array("online_client"):
        if not isinstance(row, (list, tuple)) or len(row) <= 16:
            continue
        device = get_device(row[2])
        if device is None:
            continue
        update_device(device, name=row[0], ip_address=row[1])
        device["Active"] = device["Active"] or row[9] == "Online"

    dhcp_clients = extract_array("dhcp_client")
    if isinstance(dhcp_clients, list):
        for offset in range(0, len(dhcp_clients) - 4, 5):
            name, ip_address, mac_address, _, _ = dhcp_clients[offset : offset + 5]
            device = get_device(mac_address)
            if device is not None:
                update_device(device, name=name, ip_address=ip_address)

    for client in configured_clients.values():
        device = get_device(client.get("mac"))
        if device is not None:
            update_device(
                device,
                name=client.get("hostname"),
                device_type=client.get("devicetype"),
            )
    return devices


class LiveboxDataUpdateCoordinator(DataUpdateCoordinator):
    def __init__(
        self, hass, host, password, *, port=80, unique_id=None, config_entry=None
    ):
        """Inicializa el coordinador y la sesión HTTP persistente."""
        self.config_entry = config_entry
        self.hass = hass
        self.host = host
        self.port = port
        self.password = password
        self.unique_id = unique_id or host
        self.httoken = None
        self.device_info = DeviceInfo(
            identifiers={(DOMAIN, self.unique_id)},
            name="Livebox Arcadyan",
            manufacturer="Orange",
            model="Livebox Arcadyan",
        )
        super().__init__(
            hass,
            _LOGGER,
            name="livebox",
            update_interval=timedelta(seconds=30),
            config_entry=config_entry,
        )
        self.session = async_create_clientsession(
            hass,
            cookie_jar=aiohttp.CookieJar(unsafe=True),
            timeout=aiohttp.ClientTimeout(total=10),
        )

    def get_parent_device_identifier(self):
        """Return the router device identifier for tracked clients."""
        return (DOMAIN, self.unique_id)

    def get_parent_device_id(self):
        """Return the Home Assistant device ID for the router."""
        device = dr.async_get(self.hass).async_get_device_by_identifier(
            self.get_parent_device_identifier(), self.config_entry.entry_id
        )
        return device.id if device else None

    async def async_login(self):
        """Authenticate, stopping after three rejected credential attempts."""
        for attempt in range(1, _MAX_LOGIN_ATTEMPTS + 1):
            try:
                self.httoken = await async_authenticate(
                    self.session, self.host, self.port, self.password
                )
                _LOGGER.debug("Sesión autenticada con el Livebox.")
                return
            except InvalidAuth:
                if attempt == _MAX_LOGIN_ATTEMPTS:
                    raise ConfigEntryAuthFailed(
                        "El Livebox rechazó las credenciales."
                    ) from None
                _LOGGER.debug(
                    "El Livebox rechazó el intento de login %d/%d.",
                    attempt,
                    _MAX_LOGIN_ATTEMPTS,
                )

    async def _async_update_data(self):
        """Fetch connected devices using the router token and session cookie."""
        if not self.httoken:
            try:
                await self.async_login()
            except (
                aiohttp.ClientError,
                TimeoutError,
                ValueError,
                RouterConnectionError,
            ) as err:
                raise UpdateFailed("No se pudo autenticar en el Livebox.") from err

        timestamp = int(time.time() * 1000)
        url = f"http://{self.host}:{self.port}/cgi/cgi_clients.js"
        params = {"_tn": self.httoken, "_t": timestamp, "_": timestamp}
        headers = {
            "Accept": (
                "text/javascript, application/javascript, application/ecmascript, "
                "application/x-ecmascript, */*; q=0.01"
            ),
            "Accept-Language": (
                "es-US,es;q=0.9,en-US;q=0.8,en;q=0.7,es-AR;q=0.6,es-419;q=0.5"
            ),
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "Pragma": "no-cache",
            "Referer": f"http://{self.host}:{self.port}/network_connected.htm?t={timestamp}",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/157.0.0.0 Safari/537.36"
            ),
            "X-Requested-With": "XMLHttpRequest",
        }

        for attempt in range(2):
            try:
                async with self.session.get(
                    url, params=params, headers=headers
                ) as response:
                    if response.status == 200:
                        text_data = await response.text()
                        if is_login_redirect(text_data) and attempt == 0:
                            _LOGGER.warning(
                                "La sesión del Livebox ha expirado. Renovando..."
                            )
                            self.httoken = None
                            await self.async_login()
                            params["_tn"] = self.httoken
                            continue

                        devices = _parse_client_devices(text_data)
                        _LOGGER.debug(
                            "El CGI devolvió %d dispositivos con MAC.", len(devices)
                        )
                        return {"devices": devices, "topology_repeaters": {}}

                    if response.status in (401, 403) and attempt == 0:
                        _LOGGER.warning(
                            "La sesión del Livebox ha expirado "
                            "(Código HTTP). Renovando..."
                        )
                        self.httoken = None
                        await self.async_login()
                        params["_tn"] = self.httoken
                        continue

                    raise UpdateFailed(
                        f"Error al obtener datos, código HTTP: {response.status}"
                    )

            except (aiohttp.ClientError, TimeoutError) as error:
                if attempt == 0:
                    _LOGGER.warning(
                        "Fallo de red temporal, reintentando login: %s", error
                    )
                    self.httoken = None
                    try:
                        await self.async_login()
                    except (
                        aiohttp.ClientError,
                        TimeoutError,
                        ValueError,
                        RouterConnectionError,
                    ) as login_error:
                        raise UpdateFailed(
                            "No se pudo renovar la sesión del Livebox."
                        ) from login_error
                    else:
                        params["_tn"] = self.httoken
                        continue
                raise UpdateFailed(f"Error de comunicación: {error}") from error

        raise UpdateFailed("No se pudo mantener la sesión activa en el Livebox.")
