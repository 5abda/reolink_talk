"""Self-contained Baichuan (Reolink port 9000) client.

Standalone: depends only on the Python stdlib plus `cryptography` (shipped with
Home Assistant). It does NOT use reolink-aio or the core reolink integration.

Reverse engineered from the Reolink Android app 4.65.4 and cross-checked against
reolink_aio's Baichuan module. Implements exactly what this integration needs:
login, the generic `send()`, device-info discovery, and keeping one TCP session
alive with reconnect. Talk framing lives in talk.py / adpcm.py.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from xml.etree import ElementTree as XML

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_LOGGER = logging.getLogger(__name__)

DEFAULT_PORT = 9000
MAGIC = bytes.fromhex("f0debc0a")
XML_KEY = (0x1F, 0x2D, 0x3C, 0x4B, 0x5A, 0x69, 0x78, 0xFF)
AES_IV = b"0123456789abcdef"
TIMEOUT = 15

CHANNEL_EXT = (
    '<?xml version="1.0" encoding="UTF-8" ?>\n<Extension version="1.1">\n'
    "<channelId>{channel}</channelId>\n</Extension>\n"
)
LOGIN_XML = (
    '<?xml version="1.0" encoding="UTF-8" ?>\n<body>\n'
    '<LoginUser version="1.1">\n<userName>{u}</userName>\n'
    "<password>{p}</password>\n<userVer>1</userVer>\n</LoginUser>\n"
    '<LoginNet version="1.1">\n<type>LAN</type>\n<udpPort>0</udpPort>\n'
    "</LoginNet>\n</body>\n"
)
LOGOUT_XML = (
    '<?xml version="1.0" encoding="UTF-8" ?>\n<body>\n'
    '<LoginUser version="1.1">\n<userVer>1</userVer>\n</LoginUser>\n</body>\n'
)


class BaichuanError(Exception):
    """Base error."""


class CannotConnect(BaichuanError):
    """Socket-level failure."""


class AuthFailed(BaichuanError):
    """Invalid credentials (login rejected)."""


class ApiError(BaichuanError):
    """Camera returned a non-OK status code."""

    def __init__(self, message: str, rsp_code: int | None = None) -> None:
        super().__init__(message)
        self.rsp_code = rsp_code


def _xor(buf: bytes, offset: int) -> bytes:
    offset %= 256
    key = bytes(XML_KEY[(offset + i) % 8] ^ offset for i in range(8))
    return bytes(b ^ key[i % 8] for i, b in enumerate(buf))


def md5_modern(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest()[:31].upper()


def _xml_value(xml: str, tag: str) -> str | None:
    match = re.search(rf"<{tag}>([^<]*)</{tag}>", xml)
    return match.group(1) if match else None


class BaichuanClient:
    """One persistent, re-connectable Baichuan session to one device."""

    def __init__(
        self, host: str, username: str, password: str, port: int = DEFAULT_PORT
    ) -> None:
        self.host = host
        self.port = port
        self._user = username
        self._pw = password
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._rx_task: asyncio.Task | None = None
        self._futures: dict[tuple[int, int], asyncio.Future] = {}
        self._mess_id = 0
        self._aes_key: bytes | None = None
        self._logged_in = False
        self._alive = False
        self._conn_lock = asyncio.Lock()
        # Serializes a full talk (open/stream/close) against other talks on the
        # same device; the camera handles only one talk session at a time.
        self.talk_lock = asyncio.Lock()
        self.device_info: dict[str, str] = {}

    @property
    def connected(self) -> bool:
        return self._alive and self._logged_in

    # --- crypto ---------------------------------------------------------
    def _aes(self, data: bytes, encrypt: bool) -> bytes:
        if not data:
            return b""
        cipher = Cipher(algorithms.AES(self._aes_key), modes.CFB(AES_IV))
        op = cipher.encryptor() if encrypt else cipher.decryptor()
        return op.update(data) + op.finalize()

    # --- transport ------------------------------------------------------
    async def _open_socket(self) -> None:
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), TIMEOUT
            )
        except (OSError, asyncio.TimeoutError) as err:
            raise CannotConnect(f"{self.host}:{self.port}: {err}") from err
        self._alive = True
        self._rx_task = asyncio.create_task(self._rx_loop())

    async def _rx_loop(self) -> None:
        reader = self._reader
        assert reader is not None
        try:
            while True:
                head = await reader.readexactly(20)
                if head[:4] != MAGIC:
                    raise CannotConnect(f"bad magic {head[:4].hex()}")
                cmd = int.from_bytes(head[4:8], "little")
                blen = int.from_bytes(head[8:12], "little")
                mid = int.from_bytes(head[12:16], "little")
                cls = head[18:20].hex()
                hlen = 24 if cls in ("1464", "0000") else 20
                extra = await reader.readexactly(4) if hlen == 24 else b""
                header = head + extra
                body = await reader.readexactly(blen)
                poff = int.from_bytes(extra, "little") if extra else 0
                if poff == 0:
                    poff = blen
                fut = self._futures.pop((cmd, mid), None)
                if fut is None or fut.done():
                    continue
                if hlen == 24:
                    status = int.from_bytes(header[16:18], "little")
                    if status not in (200, 201, 300):
                        fut.set_exception(
                            ApiError(f"cmd {cmd}: status {status}", status)
                        )
                        continue
                fut.set_result((header, hlen, body[:poff]))
        except (asyncio.IncompleteReadError, OSError, CannotConnect) as err:
            _LOGGER.debug("%s: rx loop ended: %s", self.host, err)
        except asyncio.CancelledError:
            raise
        finally:
            self._alive = False
            self._logged_in = False
            for fut in self._futures.values():
                if not fut.done():
                    fut.set_exception(CannotConnect(f"{self.host}: connection lost"))
            self._futures.clear()

    def _decrypt(self, header: bytes, hlen: int, enc: bytes, bc: bool) -> str:
        if not enc:
            return ""
        offset = header[12]
        etype = header[16:18].hex()
        if (hlen == 20 and etype in ("01dd", "12dd")) or bc:
            out = _xor(enc, offset)
        elif etype == "00dd":
            out = enc
        else:
            out = self._aes(enc, encrypt=False)
        if not out.startswith(b"<?xml"):
            alt = _xor(enc, offset)
            out = alt if alt.startswith(b"<?xml") else enc
        return out.decode("utf8", errors="replace")

    # --- protocol -------------------------------------------------------
    async def send(
        self,
        cmd_id: int,
        channel: int | None = None,
        body: str = "",
        extension: str = "",
        payload: bytes = b"",
        ch_id: int | None = None,
        bc_enc: bool = False,
        message_class: str = "1464",
        expect_reply: bool = True,
        **_kwargs,
    ) -> str:
        """Send one Baichuan message and return the decrypted XML reply.

        With expect_reply=False the message is written and flushed but no reply
        is awaited (used for the talk-audio stream, cmd 202, which must be paced
        by the wall clock, not throttled by a per-frame round-trip). Returns "".
        """
        if self._writer is None or not self._alive:
            raise CannotConnect(f"{self.host}: not connected")
        if ch_id is None:
            ch_id = 250 if channel is None else channel + 1
        ext = CHANNEL_EXT.format(channel=channel) if channel is not None else extension
        ext_b, body_b = ext.encode(), body.encode()
        mess_len = len(ext_b) + len(body_b) + len(payload)
        self._mess_id = (self._mess_id + 1) % 16777216
        mid_bytes = bytes([ch_id]) + self._mess_id.to_bytes(3, "little")
        mid = int.from_bytes(mid_bytes, "little")
        header = (
            MAGIC + cmd_id.to_bytes(4, "little") + mess_len.to_bytes(4, "little") + mid_bytes
        )
        if message_class == "1465":
            header += bytes.fromhex("12dc1465")
        else:
            header += bytes.fromhex("00001464") + len(ext_b).to_bytes(4, "little")
        if bc_enc:
            enc = _xor(ext_b, ch_id) + _xor(body_b, ch_id)
        else:
            enc = self._aes(ext_b, True) + self._aes(body_b, True)
        if not expect_reply:
            try:
                self._writer.write(header + enc + payload)
                await self._writer.drain()
            except OSError as err:
                raise CannotConnect(f"{self.host}: {err}") from err
            return ""
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._futures[(cmd_id, mid)] = fut
        try:
            self._writer.write(header + enc + payload)
            await self._writer.drain()
            rh, hlen, rbody = await asyncio.wait_for(fut, TIMEOUT)
        except asyncio.TimeoutError as err:
            raise CannotConnect(f"{self.host}: timeout on cmd {cmd_id}") from err
        except OSError as err:
            raise CannotConnect(f"{self.host}: {err}") from err
        finally:
            self._futures.pop((cmd_id, mid), None)
        return self._decrypt(rh, hlen, rbody, bc_enc)

    async def login(self) -> dict[str, str]:
        """Connect (if needed) and log in. Returns parsed DeviceInfo."""
        if self._writer is None or not self._alive:
            await self._open_socket()
        nonce_reply = await self.send(cmd_id=1, bc_enc=True, message_class="1465")
        nonce = _xml_value(nonce_reply, "nonce")
        if not nonce:
            raise AuthFailed(f"{self.host}: no login nonce (device may be cloud-locked)")
        self._aes_key = md5_modern(f"{nonce}-{self._pw}")[:16].encode()
        xml = LOGIN_XML.format(
            u=md5_modern(f"{self._user}{nonce}"), p=md5_modern(f"{self._pw}{nonce}")
        )
        try:
            reply = await self.send(cmd_id=1, bc_enc=True, body=xml)
        except ApiError as err:
            if err.rsp_code == 401:
                raise AuthFailed(f"{self.host}: invalid credentials") from err
            raise
        self._logged_in = True
        self.device_info = self._parse_device_info(reply)
        _LOGGER.debug("%s: logged in, device=%s", self.host, self.device_info)
        return self.device_info

    @staticmethod
    def _parse_device_info(reply: str) -> dict[str, str]:
        info: dict[str, str] = {}
        try:
            root = XML.fromstring(reply)
        except XML.ParseError:
            return info
        node = root.find(".//DeviceInfo")
        if node is None:
            return info
        for tag in (
            "type", "typeInfo", "channelNum", "firmVersion", "softVer",
            "secretCode", "name", "audioNum",
        ):
            el = node.find(tag)
            if el is not None and el.text:
                info[tag] = el.text.strip()
        return info

    async def ensure(self) -> None:
        """Make sure we are connected and logged in, reconnecting if the
        session died while idle."""
        if self.connected:
            return
        async with self._conn_lock:
            if self.connected:
                return
            await self._teardown()
            await self.login()

    async def _teardown(self) -> None:
        if self._rx_task:
            self._rx_task.cancel()
            self._rx_task = None
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except (OSError, asyncio.TimeoutError):
                pass
            self._writer = None
        self._reader = None
        self._alive = False
        self._logged_in = False

    async def drop(self) -> None:
        """Force the TCP session down now (no logout handshake).

        Used to unstick a talk task wedged on the socket: tearing the
        connection down makes its pending I/O error out. The next call to
        ensure()/login() reconnects.
        """
        await self._teardown()

    async def close(self) -> None:
        if self._logged_in and self._alive:
            try:
                await self.send(cmd_id=2, body=LOGOUT_XML)
            except BaichuanError as err:
                _LOGGER.debug("%s: logout failed: %s", self.host, err)
        await self._teardown()
