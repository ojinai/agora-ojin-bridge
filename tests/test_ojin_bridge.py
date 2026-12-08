import pytest
from ojin.stv import STVAudioFrame, STVEvent, STVVideoFrame

from ojin_agora_gateway import ojin_bridge as ob


class FakeClient:
    def __init__(self, **kw):
        self.kw = kw
        self.out = kw["output"]
        self.listeners = {}

    def add_listener(self, ev, cb):
        self.listeners[ev] = cb

    async def start(self):
        self.listeners[STVEvent.SESSION_READY]()

    async def say(self, pcm, sample_rate, num_channels):
        for i in range(5):
            await self.out.write_video(
                STVVideoFrame(rgb=bytes(12), source_bytes=b"", width=2, height=2, frame_type=1, pts=i)
            )
        await self.out.write_audio(STVAudioFrame(pcm=bytes(640), sample_rate=16000, num_channels=1, pts=0))
        self.listeners[STVEvent.BOT_STOPPED_SPEAKING]()

    async def output_stream(self):
        async for f in self.out.stream():
            yield f

    async def close(self):
        await self.out.aclose()


async def test_render_collects_frames_and_audio():
    res = await ob.render(bytes(32000), 16000, api_key="k", config_id="c", client_factory=FakeClient)
    assert len(res.frames) == 5 and (res.width, res.height) == (2, 2)
    assert len(res.audio_pcm) == 640 and res.first_frame_delay_s is not None and not res.error


async def test_render_refuses_long_clip():
    with pytest.raises(ValueError):
        await ob.render(bytes(32000 * 26), 16000, api_key="k", config_id="c", client_factory=FakeClient)
