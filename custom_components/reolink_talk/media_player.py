"""Media players that play audio through Reolink camera speakers."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import AsyncIterator
from typing import Any

from homeassistant.components import media_source
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.components.media_player import (
    BrowseMedia,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
    async_process_play_media_url,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import ReolinkTalkData, ReolinkTalkEntry
from .baichuan import BaichuanError
from .const import DOMAIN
from .talk import TalkError, TalkSession

_LOGGER = logging.getLogger(__name__)
READ_CHUNK = 4096
# A clip left paused this long is stopped cleanly (ffmpeg killed, talk session
# reset, camera lock released) so a forgotten pause can't hold the camera.
PAUSE_TIMEOUT = 30.0
# How long to wait for a clip to unwind cooperatively before we force the
# camera connection down to unstick it. A normal stop/switch unwinds in
# milliseconds; this only bites a wedged socket or a badly starved event loop.
CANCEL_TIMEOUT = 8.0
# How long to wait for a killed ffmpeg to be reaped. SIGKILL is immediate; the
# bound just guarantees teardown can't hang here (and so can't strand the lock).
PROC_KILL_TIMEOUT = 3.0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ReolinkTalkEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    data = entry.runtime_data
    async_add_entities(
        ReolinkTalkPlayer(hass, entry, data, channel) for channel in data.channels
    )


class ReolinkTalkPlayer(MediaPlayerEntity):
    """A camera speaker as a media player (announce / play_media target)."""

    _attr_has_entity_name = True
    _attr_name = "Speaker"
    _attr_icon = "mdi:bullhorn"
    _attr_media_content_type = MediaType.MUSIC
    _BASE_FEATURES = (
        MediaPlayerEntityFeature.PLAY_MEDIA
        | MediaPlayerEntityFeature.BROWSE_MEDIA
        | MediaPlayerEntityFeature.STOP
        | MediaPlayerEntityFeature.PAUSE
        | MediaPlayerEntityFeature.PLAY
        | MediaPlayerEntityFeature.MEDIA_ANNOUNCE
    )

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ReolinkTalkEntry,
        data: ReolinkTalkData,
        channel: int,
    ) -> None:
        self.hass = hass
        self._data = data
        self._channel = channel
        self._http = data.http
        self._task: asyncio.Task | None = None
        self._pause_timer: asyncio.Task | None = None
        # The talk session is kept open across a back-to-back clip change so we
        # never reset+reopen the camera's talk channel (an immediate reopen is
        # rejected with 422 for several seconds). A new clip interrupts the
        # current one with handoff=True, which leaves the session open for it.
        self._session: TalkSession | None = None
        self._pause_event = asyncio.Event()
        self._pause_event.set()
        # Playback position, so HA can draw a progress bar. _pos_accum is the
        # seconds played before the current running segment; _pos_segment_start
        # is monotonic() when the current (unpaused) segment began, or None when
        # paused/idle. HA extrapolates the moving position from these.
        self._pos_accum = 0.0
        self._pos_segment_start: float | None = None
        self._attr_state = MediaPlayerState.IDLE

        self._attr_supported_features = self._BASE_FEATURES
        if channel in data.volumes:
            self._attr_supported_features |= MediaPlayerEntityFeature.VOLUME_SET
            self._attr_volume_level = data.volumes[channel] / 100

        info = data.client.device_info
        base_id = entry.unique_id or entry.entry_id
        multi = int(info.get("channelNum", "1") or "1") > 1
        dev_id = f"{base_id}_ch{channel}" if multi else base_id
        dev_name = entry.title + (f" CH{channel + 1}" if multi else "")
        self._attr_unique_id = f"{base_id}_ch{channel}_talk"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, dev_id)},
            name=dev_name,
            manufacturer="Reolink",
            model=info.get("type"),
            sw_version=info.get("firmVersion"),
            configuration_url=f"http://{data.client.host}",
        )

    @property
    def available(self) -> bool:
        return True

    # --- browse ---------------------------------------------------------
    async def async_browse_media(
        self,
        media_content_type: MediaType | str | None = None,
        media_content_id: str | None = None,
    ) -> BrowseMedia:
        return await media_source.async_browse_media(
            self.hass,
            media_content_id,
            content_filter=lambda item: item.media_content_type.startswith("audio/"),
        )

    # --- controls -------------------------------------------------------
    async def async_set_volume_level(self, volume: float) -> None:
        """Set the camera's speaker volume (0-100) via the HTTP API.

        Software gain on the ADPCM stream is cancelled by the camera's AGC, so
        the device volume is the real control.
        """
        try:
            await self._http.set_volume(self._channel, round(volume * 100))
        except Exception as err:  # noqa: BLE001
            raise HomeAssistantError(f"Failed to set volume: {err}") from err
        self._attr_volume_level = volume
        self.async_write_ha_state()

    async def async_media_stop(self) -> None:
        self._cancel_pause_timer()
        self._pause_event.set()  # unblock the streamer so it can unwind
        await self._cancel()

    async def async_media_pause(self) -> None:
        if self._task and not self._task.done():
            self._pause_event.clear()
            self._freeze_position()
            self._attr_state = MediaPlayerState.PAUSED
            self.async_write_ha_state()
            # Don't let a forgotten pause hold the camera's talk session open.
            self._cancel_pause_timer()
            self._pause_timer = self.hass.async_create_background_task(
                self._pause_timeout(), f"reolink_talk pause timeout {self.entity_id}"
            )

    async def async_media_play(self) -> None:
        if self._task and not self._task.done():
            self._cancel_pause_timer()
            self._pause_event.set()
            self._resume_position()
            self._attr_state = MediaPlayerState.PLAYING
            self.async_write_ha_state()

    # --- position (progress bar) ---------------------------------------
    def _position_now(self) -> float:
        pos = self._pos_accum
        if self._pos_segment_start is not None:
            pos += time.monotonic() - self._pos_segment_start
        if self._attr_media_duration is not None:
            pos = min(pos, self._attr_media_duration)
        return pos

    def _publish_position(self) -> None:
        self._attr_media_position = int(self._position_now())
        self._attr_media_position_updated_at = dt_util.utcnow()

    def _start_position(self, duration: int | None) -> None:
        self._attr_media_duration = duration
        self._pos_accum = 0.0
        self._pos_segment_start = time.monotonic()
        self._publish_position()

    def _freeze_position(self) -> None:
        self._pos_accum = self._position_now()
        self._pos_segment_start = None
        self._publish_position()

    def _resume_position(self) -> None:
        self._pos_segment_start = time.monotonic()
        self._publish_position()

    def _clear_position(self) -> None:
        self._pos_accum = 0.0
        self._pos_segment_start = None
        self._attr_media_duration = None
        self._attr_media_position = None
        self._attr_media_position_updated_at = None

    def _cancel_pause_timer(self) -> None:
        timer, self._pause_timer = self._pause_timer, None
        if timer and not timer.done():
            timer.cancel()

    async def _pause_timeout(self) -> None:
        try:
            await asyncio.sleep(PAUSE_TIMEOUT)
        except asyncio.CancelledError:
            return
        # Clear the handle first so async_media_stop won't try to cancel us.
        self._pause_timer = None
        _LOGGER.info(
            "%s: paused for %.0fs, stopping playback", self.entity_id, PAUSE_TIMEOUT
        )
        await self.async_media_stop()

    async def async_play_media(
        self, media_type: MediaType | str, media_id: str, **kwargs: Any
    ) -> None:
        if media_source.is_media_source_id(media_id):
            item = await media_source.async_resolve_media(
                self.hass, media_id, self.entity_id
            )
            media_id = item.url
        url = async_process_play_media_url(self.hass, media_id)
        # Interrupt any current clip but keep the talk session open, so the new
        # clip streams straight onto it with no reset/reopen (which would 422).
        await self._cancel(handoff=True)
        self._pause_event.set()  # start un-paused
        self._task = self.hass.async_create_background_task(
            self._play(url), f"reolink_talk play {self.entity_id}"
        )

    async def async_will_remove_from_hass(self) -> None:
        await self._cancel()

    async def _cancel(self, handoff: bool = False) -> None:
        """Stop the current clip. With handoff, leave the talk session open for
        a replacement clip; otherwise close it."""
        self._cancel_pause_timer()
        self._pause_event.set()  # ensure a paused streamer can observe the cancel
        task, self._task = self._task, None
        if task and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), CANCEL_TIMEOUT)
            except asyncio.CancelledError:
                pass  # task unwound (the normal, fast path)
            except asyncio.TimeoutError:
                # The clip won't unwind cooperatively (e.g. wedged on a dead
                # socket, or the event loop is badly starved). Drop the camera
                # connection so any pending I/O errors out, then wait for the
                # task so it releases the talk lock -- never leave it detached
                # holding the lock, or every later clip blocks on it forever.
                # The session can't be reused after this, so the next clip
                # reopens.
                _LOGGER.warning(
                    "%s: forcing stop of a stuck clip", self.entity_id
                )
                with contextlib.suppress(Exception):
                    await self._data.client.drop()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await asyncio.wait_for(asyncio.shield(task), CANCEL_TIMEOUT)
                if not task.done():
                    _LOGGER.error(
                        "%s: clip did not stop even after a connection reset",
                        self.entity_id,
                    )
                self._session = None
                handoff = False
        if not handoff:
            await self._close_session()

    # --- talk session lifecycle ----------------------------------------
    async def _ensure_session(self) -> TalkSession:
        """Reuse the open talk session, or open a fresh one."""
        if self._session is not None and self._session.is_open:
            return self._session
        session = TalkSession(self._data.client, self._channel)
        await session.open()
        self._session = session
        return session

    async def _close_session(self) -> None:
        session, self._session = self._session, None
        if session is not None:
            with contextlib.suppress(Exception):
                await asyncio.shield(session.close())

    _DURATION_RE = re.compile(rb"Duration:\s*(\d+):(\d+):(\d+)\.(\d+)")

    async def _probe_duration(self, url: str) -> int | None:
        """Best-effort track length in seconds (for the progress bar).

        Runs `ffmpeg -i <url>` with no output, which prints the input's
        Duration to stderr and exits. Returns None for streams/TTS with no
        known duration; playback still works, just without a total.
        """
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                get_ffmpeg_manager(self.hass).binary,
                "-hide_banner", "-i", url,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), 15)
        except (OSError, asyncio.TimeoutError) as err:
            _LOGGER.debug("%s: duration probe failed: %s", self.entity_id, err)
            if proc and proc.returncode is None:
                with contextlib.suppress(Exception):
                    proc.kill()
            return None
        match = self._DURATION_RE.search(stderr)
        if not match:
            return None
        hours, minutes, seconds, centis = (int(g) for g in match.groups())
        total = hours * 3600 + minutes * 60 + seconds + (1 if centis >= 50 else 0)
        return total or None

    # --- playback -------------------------------------------------------
    async def _play(self, url: str) -> None:
        client = self._data.client
        # One clip at a time per device; a new clip waits for the previous one.
        async with client.talk_lock:
            proc: asyncio.subprocess.Process | None = None
            try:
                await client.ensure()
                session = await self._ensure_session()
                cfg = session.config
                assert cfg is not None
                duration = await self._probe_duration(url)
                self._attr_state = MediaPlayerState.PLAYING
                self._attr_media_content_id = url
                self._start_position(duration)
                self.async_write_ha_state()
                _LOGGER.debug("%s: streaming %s (%ss)", self.entity_id, url, duration)
                proc = await asyncio.create_subprocess_exec(
                    get_ffmpeg_manager(self.hass).binary,
                    "-hide_banner", "-loglevel", "error", "-nostdin",
                    "-i", url,
                    "-vn", "-ac", "1", "-ar", str(cfg.sample_rate),
                    "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1",
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                await session.stream_pcm(_read_stdout(proc), self._pause_event)
                rc = await proc.wait()
                if rc != 0:
                    err = (await proc.stderr.read()).decode(errors="replace").strip()
                    _LOGGER.error("ffmpeg failed for %s (rc=%s): %s", url, rc, err)
                # Natural end: release the mic (a replacement clip would have
                # cancelled us with handoff before reaching here).
                await self._close_session()
            except TalkError as err:
                # Runs as a detached background task, so log rather than raise
                # (a raise here is only ever "never retrieved" noise).
                await self._close_session()
                _LOGGER.error("%s: camera refused talk: %s", self.entity_id, err)
            except BaichuanError as err:
                await self._close_session()
                _LOGGER.error(
                    "%s: camera connection failed: %s", self.entity_id, err
                )
            except asyncio.CancelledError:
                _LOGGER.debug("%s: clip cancelled", self.entity_id)
                raise  # _cancel() decides whether to keep or close the session
            finally:
                if proc and proc.returncode is None:
                    proc.kill()
                    # Bound the reap: if this ever hangs, the whole task hangs
                    # and keeps holding the talk lock, blocking every later clip.
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(
                            asyncio.shield(proc.wait()), PROC_KILL_TIMEOUT
                        )
                self._attr_state = MediaPlayerState.IDLE
                self._attr_media_content_id = None
                self._clear_position()
                self.async_write_ha_state()
                _LOGGER.debug("%s: clip finished, lock released", self.entity_id)


async def _read_stdout(proc: asyncio.subprocess.Process) -> AsyncIterator[bytes]:
    assert proc.stdout is not None
    while chunk := await proc.stdout.read(READ_CHUNK):
        yield chunk
