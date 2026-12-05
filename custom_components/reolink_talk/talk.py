"""Reolink Baichuan two-way-audio ("talk") client.

Reverse engineered from the Reolink Android app 4.65.4 (libBCSDKWrapper.so,
com.android.bc.devicemanager.Channel / TalkController) and cross-checked
against neolink's implementation.

Flow (all on the Baichuan TCP session, port 9000, message class 0x6414):
  cmd 10  TalkAbility   -> camera returns duplex / stream-mode / audio configs
  cmd 201 TalkConfig    -> open the talk channel with one of those configs
  cmd 202 talk data     -> binary payload, extension <binaryData>1</binaryData>
                           payload = one or more "01wb" ADPCM frames
  cmd 11  TalkReset     -> close the talk channel

The app records PCM S16 mono at the advertised sampleRate and the SDK encodes
it with IMA/DVI ADPCM (ALG_AdpcmEncode) into blocks of lengthPerEncoder/2
bytes + a 4-byte predictor header.

This module only depends on a `baichuan` object exposing reolink_aio's
`Baichuan.send(cmd_id, channel=..., body=..., extension=..., payload=...,
ch_id=...)` coroutine, so it works both inside Home Assistant and from the
standalone CLI in tools/.
"""

from __future__ import annotations

import asyncio
import logging
import struct
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from xml.etree import ElementTree as XML

from .adpcm import ImaAdpcmEncoder

_LOGGER = logging.getLogger(__name__)

CMD_TALK_ABILITY = 10
CMD_TALK_RESET = 11
CMD_TALK_CONFIG = 201
CMD_TALK_DATA = 202

ADPCM_FRAME_MAGIC = 0x62773130  # b"01wb" little-endian
ADPCM_DATA_MAGIC = 0x0100

# How far ahead of real time we let the sender run. The camera buffers a
# little; too much and stop() lags, too little and playback stutters.
LEAD_SECONDS = 0.5
BLOCKS_PER_MESSAGE = 1
BUSY_RETRIES = 3
BUSY_RETRY_DELAY = 4.0


class TalkError(Exception):
    """Talk could not be opened or failed mid-stream."""


@dataclass
class AudioConfig:
    audio_type: str = "adpcm"
    sample_rate: int = 16000
    sample_precision: int = 16
    length_per_encoder: int = 1024
    sound_track: str = "mono"
    priority: int | None = None

    @property
    def block_bytes(self) -> int:
        return self.length_per_encoder // 2

    @property
    def samples_per_block(self) -> int:
        return self.block_bytes * 2 + 1


@dataclass
class TalkAbility:
    duplex: list[str] = field(default_factory=list)
    stream_modes: list[str] = field(default_factory=list)
    configs: list[AudioConfig] = field(default_factory=list)

    @classmethod
    def from_xml(cls, xml: str) -> TalkAbility:
        root = XML.fromstring(xml)
        node = root if root.tag == "TalkAbility" else root.find(".//TalkAbility")
        if node is None:
            raise TalkError(f"No TalkAbility in response: {xml[:200]}")
        ability = cls(
            duplex=[e.text or "" for e in node.iterfind(".//duplexList/duplex")],
            stream_modes=[
                e.text or ""
                for e in node.iterfind(".//audioStreamModeList/audioStreamMode")
            ],
        )
        for cfg in node.iterfind(".//audioConfigList/audioConfig"):

            def _txt(tag: str, default: str, _cfg=cfg) -> str:
                el = _cfg.find(tag)
                return el.text.strip() if el is not None and el.text else default

            prio = cfg.find("priority")
            ability.configs.append(
                AudioConfig(
                    audio_type=_txt("audioType", "adpcm"),
                    sample_rate=int(_txt("sampleRate", "16000")),
                    sample_precision=int(_txt("samplePrecision", "16")),
                    length_per_encoder=int(_txt("lengthPerEncoder", "1024")),
                    sound_track=_txt("soundTrack", "mono"),
                    priority=int(prio.text) if prio is not None and prio.text else None,
                )
            )
        return ability

    def pick_config(self) -> AudioConfig:
        """The app always uses audioConfigs[0]; we prefer ADPCM if listed."""
        for cfg in self.configs:
            if cfg.audio_type.lower() == "adpcm":
                return cfg
        if self.configs:
            raise TalkError(
                f"Camera only offers {self.configs[0].audio_type}; only ADPCM is implemented"
            )
        raise TalkError("Camera reported no talk audio configs")

    def pick_duplex(self) -> str:
        # App: eDuplexMode = 0 (BC_DUPLEX_MODE_FULL)
        return "FDX" if "FDX" in self.duplex or not self.duplex else self.duplex[0]

    def pick_stream_mode(self) -> str:
        return self.stream_modes[0] if self.stream_modes else "followVideoStream"


def build_talk_config_xml(
    channel: int, duplex: str, stream_mode: str, cfg: AudioConfig
) -> str:
    prio = f"<priority>{cfg.priority}</priority>" if cfg.priority is not None else ""
    return (
        '<?xml version="1.0" encoding="UTF-8" ?>\n<body>\n'
        '<TalkConfig version="1.1">\n'
        f"<channelId>{channel}</channelId>\n"
        f"<duplex>{duplex}</duplex>\n"
        f"<audioStreamMode>{stream_mode}</audioStreamMode>\n"
        "<audioConfig>\n"
        f"{prio}"
        f"<audioType>{cfg.audio_type}</audioType>\n"
        f"<sampleRate>{cfg.sample_rate}</sampleRate>\n"
        f"<samplePrecision>{cfg.sample_precision}</samplePrecision>\n"
        f"<lengthPerEncoder>{cfg.length_per_encoder}</lengthPerEncoder>\n"
        f"<soundTrack>{cfg.sound_track}</soundTrack>\n"
        "</audioConfig>\n</TalkConfig>\n</body>\n"
    )


def binary_extension_xml(channel: int) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" ?>\n'
        '<Extension version="1.1">\n'
        "<binaryData>1</binaryData>\n"
        f"<channelId>{channel}</channelId>\n"
        "</Extension>\n"
    )


def adpcm_frame(block: bytes) -> bytes:
    """Wrap one ADPCM block (4-byte header + nibbles) in a BcMedia '01wb' frame."""
    n = len(block)
    pad = (8 - n % 8) % 8
    return (
        struct.pack("<IHHHH", ADPCM_FRAME_MAGIC, n + 4, n + 4, ADPCM_DATA_MAGIC, (n - 4) // 2)
        + block
        + b"\x00" * pad
    )


def _rsp_code(err: Exception) -> int | None:
    # baichuan.ApiError exposes the camera status as `rsp_code`; accept the
    # legacy `rspCode` spelling too so a stray carrier can't slip the check.
    code = getattr(err, "rsp_code", None)
    return code if code is not None else getattr(err, "rspCode", None)


class TalkSession:
    """One talk session to one camera channel."""

    def __init__(self, baichuan, channel: int) -> None:
        self._bc = baichuan
        self._channel = channel
        self._ch_id = channel + 1  # Baichuan header channel byte, as reolink_aio uses
        self.ability: TalkAbility | None = None
        self.config: AudioConfig | None = None
        self._open = False

    @property
    def is_open(self) -> bool:
        return self._open

    async def get_ability(self) -> TalkAbility:
        xml = await self._bc.send(cmd_id=CMD_TALK_ABILITY, channel=self._channel)
        self.ability = TalkAbility.from_xml(xml)
        _LOGGER.debug("ch%s TalkAbility: %s", self._channel, self.ability)
        return self.ability

    async def open(self) -> AudioConfig:
        ability = self.ability or await self.get_ability()
        cfg = ability.pick_config()
        body = build_talk_config_xml(
            self._channel, ability.pick_duplex(), ability.pick_stream_mode(), cfg
        )
        # 422 = another client, or a stale session on a dropped connection, is
        # still talking. Reset and retry; a session orphaned by a dead TCP link
        # can take a few seconds on the camera side to free.
        last: Exception | None = None
        for attempt in range(BUSY_RETRIES + 1):
            try:
                await self._bc.send(
                    cmd_id=CMD_TALK_CONFIG, channel=self._channel, body=body
                )
                self.config = cfg
                self._open = True
                return cfg
            except Exception as err:  # ApiError carries rsp_code
                if _rsp_code(err) != 422:
                    raise TalkError(f"TalkConfig rejected: {err}") from err
                last = err
                if attempt < BUSY_RETRIES:
                    _LOGGER.info(
                        "ch%s talk busy (422), reset and retry %s/%s",
                        self._channel, attempt + 1, BUSY_RETRIES,
                    )
                    await self._reset()
                    await asyncio.sleep(BUSY_RETRY_DELAY)
        raise TalkError(f"TalkConfig still busy after {BUSY_RETRIES} retries: {last}")

    async def _reset(self) -> None:
        # Fire-and-forget: we don't need (and must not block teardown/cancel on)
        # the camera's ack of a reset. Waiting for a reply here could stall for
        # the full send timeout on a slow or busy camera.
        try:
            await self._bc.send(
                cmd_id=CMD_TALK_RESET, channel=self._channel, expect_reply=False
            )
        except Exception as err:  # noqa: BLE001 - best effort
            _LOGGER.debug("ch%s TalkReset failed: %s", self._channel, err)

    async def close(self) -> None:
        if self._open:
            self._open = False
            await self._reset()

    async def _send_frames(self, payload: bytes) -> None:
        # Fire-and-forget: the audio stream is paced by the wall clock below, so
        # we must not block on a per-frame round-trip to the camera (that RTT
        # jitter is what made playback speed up and slow down).
        await self._bc.send(
            cmd_id=CMD_TALK_DATA,
            extension=binary_extension_xml(self._channel),
            payload=payload,
            ch_id=self._ch_id,
            expect_reply=False,
        )

    async def stream_pcm(
        self, pcm: AsyncIterator[bytes], pause_event: asyncio.Event | None = None
    ) -> None:
        """Send S16LE mono PCM (at self.config.sample_rate) until exhausted.

        Paced to real time with LEAD_SECONDS of look-ahead, then waits for the
        camera to drain before returning. Caller must call close().

        pause_event: when provided and cleared, streaming halts (the camera
        plays out its ~LEAD_SECONDS buffer, then is silent) and the ffmpeg
        source back-pressures; setting it resumes from the same spot. The
        real-time pacing clock is frozen for the paused span so playback does
        not burst on resume.
        """
        if not self._open or self.config is None:
            raise TalkError("Talk not open")
        cfg = self.config
        enc = ImaAdpcmEncoder(cfg.block_bytes)
        bytes_per_block = enc.samples_per_block * 2
        block_seconds = enc.samples_per_block / cfg.sample_rate
        loop = asyncio.get_running_loop()

        buf = bytearray()
        frames: list[bytes] = []
        start = time.monotonic()
        sent_seconds = 0.0

        async def gate() -> None:
            nonlocal start
            if pause_event is not None and not pause_event.is_set():
                paused_at = time.monotonic()
                await pause_event.wait()
                start += time.monotonic() - paused_at  # exclude pause from pacing

        async def flush() -> None:
            nonlocal sent_seconds
            await gate()
            await self._send_frames(b"".join(frames))
            sent_seconds += block_seconds * len(frames)
            frames.clear()
            ahead = sent_seconds - (time.monotonic() - start)
            if ahead > LEAD_SECONDS:
                await asyncio.sleep(ahead - LEAD_SECONDS)

        async def encode_ready() -> None:
            while len(buf) >= bytes_per_block:
                chunk = bytes(buf[:bytes_per_block])
                del buf[:bytes_per_block]
                samples = struct.unpack(f"<{enc.samples_per_block}h", chunk)
                # Encoding a block is ~1k samples of pure Python; keep it off the loop.
                block = await loop.run_in_executor(None, enc.encode_block, samples)
                frames.append(adpcm_frame(block))
                if len(frames) >= BLOCKS_PER_MESSAGE:
                    await flush()

        async for data in pcm:
            await gate()  # don't pull more from ffmpeg while paused
            buf.extend(data)
            await encode_ready()
        if buf:
            n = len(buf) // 2
            samples = struct.unpack(f"<{n}h", bytes(buf[: n * 2]))
            frames.append(adpcm_frame(enc.encode_block(samples)))
        if frames:
            await flush()
        # Let the camera finish playing what it has buffered.
        remaining = sent_seconds - (time.monotonic() - start)
        if remaining > 0:
            await asyncio.sleep(remaining + 0.2)
