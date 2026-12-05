#!/usr/bin/env python3
"""Play an audio file through a Reolink camera speaker, without Home Assistant.

  python3 tools/talk_cli.py --host 192.168.x.y --user admin --password ... [--channel 0] file.mp3
  python3 tools/talk_cli.py --host ... --ability-only        # just print TalkAbility

Needs ffmpeg on PATH and the `cryptography` package. Loads the exact same
baichuan.py / talk.py / adpcm.py the Home Assistant integration uses.
"""
import argparse, asyncio, importlib.util, logging, os, sys, types

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "custom_components", "reolink_talk")
pkg = types.ModuleType("rt"); pkg.__path__ = [ROOT]; sys.modules["rt"] = pkg
for _name in ("adpcm", "baichuan", "talk"):
    _spec = importlib.util.spec_from_file_location(f"rt.{_name}", os.path.join(ROOT, f"{_name}.py"))
    _mod = importlib.util.module_from_spec(_spec); sys.modules[f"rt.{_name}"] = _mod; _spec.loader.exec_module(_mod)
baichuan = sys.modules["rt.baichuan"]
talk = sys.modules["rt.talk"]


async def main(a) -> None:
    client = baichuan.BaichuanClient(a.host, a.user, a.password, a.port)
    try:
        info = await client.login()
        print("Device:", info)
        session = talk.TalkSession(client, a.channel)
        ability = await session.get_ability()
        print("TalkAbility:", ability)
        if a.ability_only:
            return
        cfg = await session.open()
        print(f"Talk open on ch{a.channel}: {cfg.sample_rate} Hz, lengthPerEncoder={cfg.length_per_encoder}")
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", a.file,
            "-vn", "-ac", "1", "-ar", str(cfg.sample_rate), "-af", f"volume={a.volume}",
            "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1",
            stdout=asyncio.subprocess.PIPE)

        async def pcm():
            while chunk := await proc.stdout.read(4096):
                yield chunk

        try:
            await session.stream_pcm(pcm())
        finally:
            await session.close()
        await proc.wait()
        print("done")
    finally:
        await client.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--host", required=True); p.add_argument("--user", default="admin")
    p.add_argument("--password", required=True); p.add_argument("--port", type=int, default=9000)
    p.add_argument("--channel", type=int, default=0); p.add_argument("--volume", type=float, default=1.0)
    p.add_argument("--ability-only", action="store_true"); p.add_argument("-v", action="store_true")
    p.add_argument("file", nargs="?")
    a = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.v else logging.INFO)
    if not a.ability_only and not a.file:
        p.error("file is required unless --ability-only")
    asyncio.run(main(a))
