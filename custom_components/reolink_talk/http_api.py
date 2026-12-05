"""Tiny Reolink HTTP CGI client, used only for speaker volume.

Talk goes over Baichuan (baichuan.py); but the camera's speaker volume is set
through the HTTP API's SetAudioCfg (the same knob the Reolink app and the core
reolink integration use). Software gain on the ADPCM stream is cancelled by the
camera's AGC, so we set the device volume instead.

Best-effort: some models (e.g. battery cams) disable the HTTP API and only
speak Baichuan. When login here fails, the caller simply doesn't offer volume.
"""

from __future__ import annotations

import asyncio
import logging

import aiohttp

_LOGGER = logging.getLogger(__name__)

TOKEN_LEASE_FALLBACK = 3000  # seconds; refresh a bit before the usual 3600


class ReolinkHttpError(Exception):
    """HTTP API call failed."""


class ReolinkHttp:
    """Minimal CGI client: login (token) + Get/SetAudioCfg volume."""

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        session: aiohttp.ClientSession,
    ) -> None:
        self._host = host
        self._user = username
        self._pw = password
        self._session = session
        self._base: str | None = None  # resolved scheme://host once login works
        self._token: str | None = None
        self._token_expires = 0.0
        self._lock = asyncio.Lock()

    async def _candidate_bases(self) -> list[str]:
        return [f"https://{self._host}", f"http://{self._host}"]

    async def _post(self, base: str, cmd: str, body: list, token: str | None) -> list:
        url = f"{base}/cgi-bin/api.cgi?cmd={cmd}"
        if token:
            url += f"&token={token}"
        async with self._session.post(
            url, json=body, ssl=False, timeout=aiohttp.ClientTimeout(total=10)
        ) as resp:
            resp.raise_for_status()
            return await resp.json(content_type=None)

    async def _login(self) -> None:
        body = [
            {
                "cmd": "Login",
                "param": {"User": {"userName": self._user, "password": self._pw}},
            }
        ]
        last: Exception | None = None
        for base in await self._candidate_bases():
            try:
                data = await self._post(base, "Login", body, None)
                token = data[0]["value"]["Token"]["name"]
                lease = data[0]["value"]["Token"].get("leaseTime", TOKEN_LEASE_FALLBACK)
            except (aiohttp.ClientError, KeyError, IndexError, TypeError) as err:
                last = err
                continue
            self._base = base
            self._token = token
            self._token_expires = asyncio.get_running_loop().time() + max(
                60, lease - 60
            )
            _LOGGER.debug("%s: HTTP login ok via %s", self._host, base)
            return
        raise ReolinkHttpError(f"{self._host}: HTTP login failed ({last})")

    async def _ensure_token(self) -> str:
        if self._token and asyncio.get_running_loop().time() < self._token_expires:
            return self._token
        await self._login()
        assert self._token is not None
        return self._token

    async def _call(self, cmd: str, body: list) -> list:
        async with self._lock:
            token = await self._ensure_token()
            try:
                return await self._post(self._base, cmd, body, token)
            except aiohttp.ClientResponseError as err:
                if err.status not in (401, 403):
                    raise
                self._token = None  # expired; re-login once
                token = await self._ensure_token()
                return await self._post(self._base, cmd, body, token)

    async def get_volume(self, channel: int) -> int | None:
        """Return the speaker volume 0-100, or None if unavailable."""
        try:
            data = await self._call(
                "GetAudioCfg",
                [{"cmd": "GetAudioCfg", "action": 0, "param": {"channel": channel}}],
            )
            return int(data[0]["value"]["AudioCfg"]["volume"])
        except (ReolinkHttpError, aiohttp.ClientError, KeyError, IndexError,
                TypeError, ValueError) as err:
            _LOGGER.debug("%s ch%s GetAudioCfg failed: %s", self._host, channel, err)
            return None

    async def set_volume(self, channel: int, volume: int) -> None:
        volume = max(0, min(100, int(volume)))
        data = await self._call(
            "SetAudioCfg",
            [{"cmd": "SetAudioCfg",
              "param": {"AudioCfg": {"channel": channel, "volume": volume}}}],
        )
        try:
            code = data[0].get("code", data[0].get("value", {}).get("rspCode"))
        except (IndexError, AttributeError):
            code = None
        if code not in (0, 200):
            raise ReolinkHttpError(
                f"{self._host} ch{channel}: SetAudioCfg returned {data!r}"
            )
