# Reolink Talk — camera speakers as Home Assistant media players

A **standalone** Home Assistant custom integration that turns Reolink camera
speakers into `media_player` entities, so you can play music, TTS, or
announcements through them. It is **completely independent of the core
`reolink` integration** — it opens its own connection to each camera and does
its own discovery. You can run both at once.

## What it does

- **Finds cameras for you.** On setup it actively scans your local subnet(s)
  for Reolink cameras (TCP 9000 + a credential-free Baichuan nonce check) and
  lists them to pick from; manual entry and passive DHCP discovery also work.
- You then give a found camera its **local** username/password.
- It logs in over Reolink's local **Baichuan** protocol (TCP 9000), reads the
  device info, and probes each channel for two-way-audio support.
- Every talk-capable channel becomes a `media_player` on its own device:
  `media_player.<name>_speaker`. Supports `play_media`, media browsing,
  `media_player.play_media` with `announce: true`, and TTS.
- **Volume** sets the camera's real speaker volume via its HTTP API
  (`SetAudioCfg`) — software gain on the stream is cancelled by the camera's
  AGC, so the device volume is the real control. Shown only on cameras whose
  HTTP API exposes it.
- **Stop, pause and resume work at any point during playback.** Pause freezes
  the real-time pacing clock and stops feeding frames (the camera plays out its
  ~0.5 s buffer, then is silent); resume continues from the same spot with no
  burst; stop ends immediately and resets the talk session — including while
  paused. A clip left paused for 30 s is stopped cleanly on its own (ffmpeg
  killed, talk session reset, camera freed) so a forgotten pause can't hold the
  camera.
- **Constant playback rate.** Audio frames are fire-and-forget, paced purely by
  the wall clock, so the stream doesn't speed up and slow down with network
  round-trip jitter.
- **Switch tracks instantly.** Playing a new clip while one is already playing
  (or paused) interrupts it and starts the new one straight away — the talk
  session is kept open and reused rather than reset and reopened, so there's no
  several-second "camera busy" (422) gap.
- Audio of any format is transcoded by Home Assistant's ffmpeg to the camera's
  format and streamed live. Nothing goes through the cloud.
- **Progress bar.** The player reports media duration and a pause-aware
  position, so Home Assistant shows the song position as it plays. (Duration is
  probed with ffmpeg; streams/TTS with no known length just show elapsed time.)

## How Reolink local audio works (from reolink 4.65.4 APK)

`com.android.bc.realplay.TalkController` records **PCM S16 mono at the camera's
sampleRate** → `Channel.talkSend()` → JNA `BCSDK_AudioTalkSendStream` in
`libBCSDKWrapper.so`. The native SDK (`BaichuanTalker`, `ALG_AdpcmEncode`)
encodes **IMA/DVI ADPCM** and sends it over Baichuan. `Channel.talkOpen()` uses
`talkAbility.audioConfigs[0]`, duplex=FDX.

Wire protocol (Baichuan, message class 0x6414):

| cmd | purpose | notes |
|-----|---------|-------|
| 1   | login | md5-modern(user+nonce)/(pw+nonce); AES key = md5-modern(nonce-pw)[:16] |
| 10  | TalkAbility | → duplexList / audioStreamModeList / audioConfigList (adpcm,16000,16,1024,mono) |
| 201 | TalkConfig (open) | 422 = busy → send 11, retry |
| 202 | audio | ext `<binaryData>1</binaryData>`, payload = `01wb` ADPCM frames (not encrypted) |
| 11  | TalkReset (close) | |

`01wb` frame: `<IHHHH` = `0x62773130, n+4, n+4, 0x0100, (n-4)/2` + block + pad to 8;
block = `int16 predictor, u8 step, u8 0` + `lengthPerEncoder/2` nibble bytes.

Confirmed on hardware: Reolink **wifi_solo_ipc**, ADPCM 16 kHz mono, 1024-sample blocks.

Other SDK audio paths (not used): `INSTANT_PLAY_AUDIO` (upload+play a file),
`PlayAudioFile` / quick-reply (cmd 349), siren `audioPlayInfo` (cmd 263).

## Layout

```
custom_components/reolink_talk/
  __init__.py       setup: login, discover talk channels, probe volume
  baichuan.py       self-contained Baichuan client (stdlib + cryptography)
  talk.py           TalkAbility / TalkConfig / ADPCM framing / paced streaming
  adpcm.py          IMA/DVI ADPCM encoder
  http_api.py       tiny HTTP CGI client, used only for speaker volume
  discovery.py      active network scan for Reolink cameras
  config_flow.py    pick a discovered camera / manual / DHCP
  media_player.py   one speaker entity per talk-capable channel
tools/talk_cli.py   same talk code, driven from the shell (no HA)
tests/test_offline.py  ADPCM vs ffmpeg, frame layout, message sequence, pause, stop
```

No external Python requirements: `baichuan.py` uses the stdlib plus
`cryptography`, and `http_api.py` uses `aiohttp` — both already shipped with
Home Assistant. (The core `reolink` integration's library, reolink-aio, is
**not** used.)

## Install

Install via HACS (custom repository, category *Integration*), or copy
`custom_components/reolink_talk` into `<config>/custom_components/`. Restart,
then **Settings → Devices & services → Add integration → Reolink Talk**. It
scans for cameras; pick one (or choose manual entry) and give it the camera's
local account. Add one entry per camera/NVR.

```yaml
action: media_player.play_media
target: { entity_id: media_player.backyard_speaker }
data:
  media_content_id: media-source://media_source/local/doorbell.mp3
  media_content_type: music
  announce: true
```
or `tts.speak` with `media_player_entity_id: media_player.backyard_speaker`.

## Test without Home Assistant

```
python3 tools/talk_cli.py --host <ip> --user admin --password '<pw>' --ability-only
python3 tools/talk_cli.py --host <ip> --user admin --password '<pw>' song.mp3
```

## Notes / not yet verified
- Multi-channel NVRs and battery cameras: channel enumeration uses `channelNum`
  and probes each channel; tested only on a single-channel Wi-Fi IPC.
- Volume needs the camera's HTTP API reachable (it drives `SetAudioCfg`); on
  models that disable HTTP, the slider is simply not offered and talk still
  works over Baichuan.
- Cameras using full-AES **media** encryption may expect the 202 payload
  encrypted; the tested camera does not.
- Discovery scans only subnets Home Assistant reports; subnets larger than
  /22 are skipped.
- Use the camera's **local** account, not the Reolink cloud login. Too many
  failed logins temporarily lock the account.
- Stopping/replacing a clip is non-blocking (the talk reset is fire-and-forget
  and the wait is bounded), so a clip playing or paused across a Home Assistant
  restart won't stall startup.
