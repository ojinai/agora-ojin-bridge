"""M2 live proof: send a 16 kHz mono clip to an Ojin avatar session, write an mp4.

    AGORA_CAPTURE_APPROVED=yes uv run python scripts/live_m2.py --wav evidence/clip.wav [--live]

Uses OJIN_API_KEY and OJIN_FACE_CONFIG_ID (read by name from the env-secrets file, never printed). Clip <= 25 s.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import capture_run as cr  # noqa: E402

from ojin_agora_gateway import ojin_bridge as ob  # noqa: E402

FACE = os.environ.get("OJIN_FACE_CONFIG_ID", "")
EVIDENCE = Path(__file__).resolve().parent.parent / "evidence"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wav", required=True)
    ap.add_argument("--out", default=str(EVIDENCE / "ojin_m2.mp4"))
    ap.add_argument("--live", action="store_true")
    a = ap.parse_args()
    with wave.open(a.wav) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 16000), "need 16 kHz mono s16"
        pcm = w.readframes(w.getnframes())
    print(f"clip {len(pcm) / 32000:.1f}s; WS {ob.DEFAULT_WS_URL}")
    if not a.live:
        print("dry run")
        return 0
    key = cr.load_secrets(["OJIN_API_KEY"]).get("OJIN_API_KEY")
    if not key:
        print("OJIN_API_KEY missing", file=sys.stderr)
        return 2
    res = asyncio.run(ob.render(pcm, 16000, api_key=key, config_id=FACE))
    out = Path(a.out)
    summary = {
        "error": res.error,
        "ready_s": res.session_ready_s,
        "first_frame_s": res.first_frame_delay_s,
        "wall_s": round(res.wall_s, 1),
        "frames": len(res.frames),
        "res": [res.width, res.height],
        "audio_s": len(res.audio_pcm) / 2 / res.audio_rate,
    }
    print(json.dumps(summary, default=str))
    if res.frames:
        wav = out.with_suffix(".audio.wav")
        ob.write_wav(wav, bytes(res.audio_pcm) or pcm, res.audio_rate if res.audio_pcm else 16000)
        ob.write_mp4(res, out, wav)
        print("mp4:", json.dumps(ob.probe_mp4(out)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
