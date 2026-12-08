"""A call between two Loom nodes over Reticulum: one calls, the other answers; a tone sent into one node's browser
socket comes out of the other's."""
import asyncio, math, os, struct, sys, time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "meshfu-loom", "tests"))
from test_network import net, wait   # noqa: E402,F401  (net is a fixture)

pytest.importorskip("LXST")
websockets = pytest.importorskip("websockets")


def tone(seconds, hz=440, rate=48000):
    return b"".join(struct.pack("<h", int(12000 * math.sin(2 * math.pi * hz * i / rate))) for i in range(int(seconds * rate)))


def rms(pcm):
    n = len(pcm) // 2
    if not n:
        return 0
    s = struct.unpack("<%dh" % n, pcm[:n * 2])
    return math.sqrt(sum(x * x for x in s) / n)


async def talk(url_a, url_b, seconds=6):
    """Both talk at once (440 Hz one way, 660 Hz the other); returns what each heard."""
    got_a, got_b = bytearray(), bytearray()
    async with websockets.connect(url_a) as a, websockets.connect(url_b) as b:
        async def listen(ws, buf):
            try:
                while True:
                    m = await asyncio.wait_for(ws.recv(), seconds + 5)
                    if isinstance(m, bytes):
                        buf.extend(m)
            except Exception:
                pass
        tasks = [asyncio.create_task(listen(b, got_b)), asyncio.create_task(listen(a, got_a))]
        pa, pb = tone(seconds, 440), tone(seconds, 660)
        step = 960 * 2                                   # 20 ms
        for i in range(0, len(pa), step):
            await a.send(pa[i:i + step])
            await b.send(pb[i:i + step])
            await asyncio.sleep(0.02)
        await asyncio.sleep(3)
        for t in tasks:
            t.cancel()
    return bytes(got_a), bytes(got_b)


def test_a_call_carries_sound(net):
    a = net("Alpha", server=True, transport=True, plugins=["voice"])
    b = net("Bravo", plugins=["voice"])
    sa = a.get("/api/plugins/voice/status")
    assert sa["accept"] == "nobody" and sa["status"] == "idle"            # nobody may call at first
    assert a.http.get("/api/plugins/voice/status", headers={"Authorization": ""}).status_code in (200, 401)
    assert wait(lambda: a.knows(b) and b.knows(a))
    # Bravo takes calls from anyone; Alpha calls
    b.http.put("/api/plugins/voice/settings", json={"accept": "anyone"}).raise_for_status()
    assert a.http.post("/api/plugins/voice/call", json={"peer": "zz"}).status_code == 400
    a.post("/api/plugins/voice/call", {"peer": b.address})
    assert wait(lambda: b.get("/api/plugins/voice/status")["status"] == "ringing", 60), b.get("/api/plugins/voice/status")
    st = b.get("/api/plugins/voice/status")
    assert st["peer"] == a.address and st["name"] == "Alpha"
    b.post("/api/plugins/voice/answer")
    assert wait(lambda: a.get("/api/plugins/voice/status")["status"] == "in call" and b.get("/api/plugins/voice/status")["status"] == "in call", 30)
    assert a.get("/api/plugins/voice/status")["profile"]                  # a codec profile was chosen
    base = lambda n: n.http.base_url.copy_with(scheme="ws", path="/api/plugins/voice/audio", query=b"token=" + n.token.encode())
    heard_a, heard_b = asyncio.run(talk(str(base(a)), str(base(b))))
    for who, got in (("Bravo (answered)", heard_b), ("Alpha (called)", heard_a)):
        assert len(got) > 48000 * 2, "%s's browser got %d bytes" % (who, len(got))      # more than a second of sound
        assert rms(got) > 1000, "%s heard silence (rms %.0f)" % (who, rms(got))
    # without the token the audio socket is refused
    with pytest.raises(Exception):
        asyncio.run(websockets.connect(str(base(a)).split("?")[0]).__aenter__())
    a.post("/api/plugins/voice/hangup")
    assert wait(lambda: b.get("/api/plugins/voice/status")["status"] == "idle", 30)
