"""Offline checks: ADPCM vs ffmpeg's decoder, 01wb framing, talk message sequence.

Run: python3 -I tests/test_offline.py   (needs ffmpeg on PATH; no HA needed)
"""
import asyncio, importlib.util, math, os, struct, subprocess, sys, tempfile, types

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "custom_components", "reolink_talk")

def load_pkg():
    pkg = types.ModuleType("rt"); pkg.__path__ = [ROOT]; sys.modules["rt"] = pkg
    mods = {}
    for name in ("adpcm", "talk"):
        spec = importlib.util.spec_from_file_location(f"rt.{name}", os.path.join(ROOT, f"{name}.py"))
        m = importlib.util.module_from_spec(spec); sys.modules[f"rt.{name}"] = m; spec.loader.exec_module(m); mods[name] = m
    return mods["adpcm"], mods["talk"]

adpcm, talk = load_pkg()
RATE, LPE = 16000, 1024

def sine(n, f=440.0, amp=12000):
    return [int(amp * math.sin(2 * math.pi * f * i / RATE) + 3000 * math.sin(2 * math.pi * 97 * i / RATE)) for i in range(n)]

def snr(ref, out):
    sig = sum(x * x for x in ref); noise = sum((a - b) ** 2 for a, b in zip(ref, out)) or 1
    return 10 * math.log10(sig / noise)

def test_roundtrip_and_ffmpeg():
    enc = adpcm.ImaAdpcmEncoder(LPE // 2)
    spb = enc.samples_per_block; nblocks = 20
    pcm = sine(spb * nblocks)
    blocks = [enc.encode_block(pcm[i*spb:(i+1)*spb]) for i in range(nblocks)]
    assert all(len(b) == LPE // 2 + 4 for b in blocks)
    ours = [s for b in blocks for s in adpcm.decode_block(b)]
    s1 = snr(pcm, ours); print(f"self-decode SNR {s1:.1f} dB"); assert s1 > 25
    # Wrap in a WAV (WAVE_FORMAT_IMA_ADPCM = 0x11) and let ffmpeg decode it.
    data = b"".join(blocks); align = len(blocks[0])
    fmt = struct.pack("<HHIIHHHH", 0x11, 1, RATE, RATE * align // spb, align, 4, 2, spb)
    wav = b"RIFF" + struct.pack("<I", 4 + 8 + len(fmt) + 8 + len(data)) + b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(data)) + data
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "t.wav"); open(p, "wb").write(wav)
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", p, "-f", "s16le", "-"], capture_output=True, check=True).stdout
    ff = list(struct.unpack(f"<{len(raw)//2}h", raw))
    # ffmpeg's ima_wav decoder uses the ((2*code+1)*step)>>3 form, which rounds
    # slightly differently from the shift form; require same length + good SNR.
    assert len(ff) == len(ours), (len(ff), len(ours))
    maxdiff = max(abs(a - b) for a, b in zip(ff, ours))
    s2 = snr(pcm, ff); print(f"ffmpeg-decode SNR {s2:.1f} dB, {len(ff)} samples, max diff vs ours {maxdiff}")
    assert s2 > 25

def test_frame():
    blk = bytes(516)
    f = talk.adpcm_frame(blk)
    assert f[:4] == b"01wb" and len(f) == 532
    assert struct.unpack_from("<HHHH", f, 4) == (520, 520, 0x0100, 256)
    print("01wb frame layout ok")

ABILITY = """<?xml version="1.0" encoding="UTF-8" ?><body><TalkAbility version="1.1"><duplexList><duplex>FDX</duplex></duplexList><audioStreamModeList><audioStreamMode>followVideoStream</audioStreamMode></audioStreamModeList><audioConfigList><audioConfig><priority>0</priority><audioType>adpcm</audioType><sampleRate>16000</sampleRate><samplePrecision>16</samplePrecision><lengthPerEncoder>1024</lengthPerEncoder><soundTrack>mono</soundTrack></audioConfig></audioConfigList></TalkAbility></body>"""

class ApiError(Exception):
    def __init__(self, code): super().__init__(f"status {code}"); self.rsp_code = code  # match baichuan.ApiError

class FakeBC:
    def __init__(self, busy=False): self.log = []; self.busy = busy
    async def send(self, cmd_id, channel=None, body="", extension="", payload=b"", ch_id=None, retry=3, **kw):
        self.log.append((cmd_id, channel, ch_id, body, extension, len(payload)))
        if cmd_id == 10: return ABILITY
        if cmd_id == 201 and self.busy:
            self.busy = False; raise ApiError(422)
        if cmd_id == 202:
            assert payload[:4] == b"01wb" and "<binaryData>1</binaryData>" in extension
        return ""

async def _session(busy):
    talk.LEAD_SECONDS = 100  # don't actually sleep in the test
    bc = FakeBC(busy); s = talk.TalkSession(bc, 2)
    cfg = await s.open()
    async def pcm():
        data = struct.pack(f"<{16000}h", *sine(16000))
        for i in range(0, len(data), 4096): yield data[i:i+4096]
    orig_sleep = asyncio.sleep
    talk.asyncio.sleep = lambda *_a, **_k: orig_sleep(0)
    try: await s.stream_pcm(pcm())
    finally: talk.asyncio.sleep = orig_sleep
    await s.close()
    return bc.log, cfg

def test_session():
    log, cfg = asyncio.run(_session(False))
    cmds = [e[0] for e in log]
    assert cmds[:2] == [10, 201] and cmds[-1] == 11 and set(cmds[2:-1]) == {202}, cmds
    n202 = cmds.count(202); assert n202 == math.ceil(16000 / cfg.samples_per_block), n202
    assert "<channelId>2</channelId>" in log[1][3] and "<lengthPerEncoder>1024</lengthPerEncoder>" in log[1][3]
    assert all(e[2] == 3 for e in log if e[0] == 202)
    print(f"session ok: 10,201, {n202}x202, 11")
    log, _ = asyncio.run(_session(True))
    assert [e[0] for e in log][:4] == [10, 201, 11, 201]; print("422 busy -> reset -> retry ok")


def test_pause_resume():
    import time as _t
    talk.LEAD_SECONDS = 100
    bc = FakeBC(False); s = talk.TalkSession(bc, 0)
    async def run():
        await s.open()
        ev = asyncio.Event(); ev.set()
        pcm_bytes = struct.pack(f"<{8000}h", *sine(8000))
        async def pcm():
            # feed half, pause, feed rest
            yield pcm_bytes[:16000]
            ev.clear()
            asyncio.get_event_loop().call_later(0, ev.set)  # immediate resume in test
            yield pcm_bytes[16000:]
        orig = asyncio.sleep
        talk.asyncio.sleep = lambda *_a, **_k: orig(0)
        try:
            await s.stream_pcm(pcm(), ev)
        finally:
            talk.asyncio.sleep = orig
        await s.close()
    asyncio.run(run())
    n202 = [e[0] for e in bc.log].count(202)
    assert n202 == math.ceil(8000 / s.config.samples_per_block), n202
    # all audio still delivered across the pause
    print(f"pause/resume ok: {n202}x202 across a pause")


def test_stop_while_paused():
    talk.LEAD_SECONDS = 100
    bc = FakeBC(False); s = talk.TalkSession(bc, 0)
    async def run():
        await s.open()
        ev = asyncio.Event()  # start PAUSED
        async def pcm():
            yield struct.pack(f"<{4000}h", *sine(4000))
        task = asyncio.ensure_future(s.stream_pcm(pcm(), ev))
        await asyncio.sleep(0)            # let it reach the pause gate
        assert not task.done()
        ev.set(); task.cancel()           # stop while paused
        try:
            await task
        except asyncio.CancelledError:
            pass
        await s.close()                   # must still send TalkReset (cmd 11)
    asyncio.run(run())
    assert bc.log[-1][0] == 11, bc.log[-1]
    print("stop-while-paused ok: unwinds and sends TalkReset")

if __name__ == "__main__":
    test_roundtrip_and_ffmpeg(); test_frame(); test_session(); test_pause_resume(); test_stop_while_paused(); print("ALL OK")
