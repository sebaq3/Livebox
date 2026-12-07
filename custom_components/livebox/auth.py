"""Authentication helpers for Arcadyan Livebox routers."""

import base64
import hashlib
import re
import secrets
import string
from html.parser import HTMLParser

import aiohttp
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from yarl import URL

DEFAULT_USERNAME = "admin"
_LOGIN_REDIRECT_RE = re.compile(
    r"""(?:window\.)?location(?:\.href)?\s*=\s*['"][^'"]*login\.htm""",
    re.IGNORECASE,
)


class InvalidAuth(Exception):
    """Raised when the router rejects the supplied credentials."""


class RouterConnectionError(Exception):
    """Raised when the router returns an unexpected response during login."""


def is_login_redirect(response_text: str) -> bool:
    """Return whether a response contains the router's login redirect script."""
    return _LOGIN_REDIRECT_RE.search(response_text) is not None


class _DataImageParser(HTMLParser):
    """Collect data-image sources used by the router to carry login tokens."""

    def __init__(self) -> None:
        super().__init__()
        self.sources: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "img":
            source = dict(attrs).get("src", "")
            if source and source.startswith("data:"):
                self.sources.append(source)


def _decode_login_material(page: str) -> tuple[str, str, str]:
    """Extract the AES key, IV and httoken from the router's data image."""
    parser = _DataImageParser()
    parser.feed(page)
    for source in parser.sources:
        if len(source) <= 78:
            continue
        encoded = re.sub(r"[^A-Za-z0-9+/=]", "", source[78:])
        try:
            decoded = base64.b64decode(encoded + "=" * (-len(encoded) % 4)).decode(
                "utf-8"
            )
        except ValueError, UnicodeDecodeError:
            continue
        if len(decoded) >= 49:
            return decoded[:32], decoded[32:48], decoded[48:]
    raise ValueError("El router no incluyó el material de autenticación")


def _encode_login_field(value: str, key: str, iv: str) -> str:
    """Encode a login field using the router's AES-CBC form protocol."""
    if any(ord(char) < 0x20 or ord(char) > 0x7E for char in value):
        raise ValueError("El router solo admite ASCII imprimible")
    encoded_value = base64.b64encode(value.encode("ascii")).decode("ascii")
    digest = hashlib.md5(encoded_value.encode("ascii")).hexdigest()
    nonce = "".join(
        secrets.choice(string.digits + string.ascii_lowercase) for _ in range(32)
    )
    plaintext = base64.b64encode(f"{nonce} {digest}".encode("ascii"))
    plaintext += b"\x00" * (-len(plaintext) % 16)
    encryptor = Cipher(
        algorithms.AES(key.encode("latin-1")), modes.CBC(iv.encode("latin-1"))
    ).encryptor()
    ciphertext = encryptor.update(plaintext) + encryptor.finalize()
    return "".join(f"%{byte:02x}" for byte in ciphertext)


async def async_authenticate(
    session: aiohttp.ClientSession, host: str, port: int, password: str
) -> str:
    """Authenticate with the router and return the token for authenticated pages."""
    base_url = f"http://{host}:{port}"
    login_url = f"{base_url}/login.htm"
    session.cookie_jar.update_cookies(
        {"lang": "sp", "display_err_msg": "yes", "menu_sel": "0"},
        response_url=URL(base_url),
    )

    async with session.get(login_url) as response:
        if response.status != 200:
            raise RouterConnectionError(
                f"No se pudo cargar la página de login (HTTP {response.status})"
            )
        key, iv, token = _decode_login_material(await response.text())

    payload = {
        "httoken": token,
        "cnlvd2xh": _encode_login_field(password, key, iv),
        "dfr597hf": _encode_login_field(DEFAULT_USERNAME, key, iv),
        "login": "acceso",
    }
    async with session.post(
        f"{base_url}/login.cgi",
        data=payload,
        headers={"Referer": login_url},
        allow_redirects=False,
    ) as response:
        has_sid = any(cookie.key.upper() == "SID" for cookie in session.cookie_jar)
        if response.status != 302 or not has_sid:
            raise InvalidAuth

    async with session.get(
        f"{base_url}/network_connected.htm",
        headers={"Referer": f"{base_url}/index.htm"},
    ) as response:
        if response.status != 200:
            raise RouterConnectionError(
                f"No se pudo cargar network_connected.htm (HTTP {response.status})"
            )
        _, _, token = _decode_login_material(await response.text())
    return token
