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


def test_a_partyline_room(net, tmp_path):
    """Two Loom nodes in a room of a real Partyline server (its own Reticulum, on the test network): one talks with
    push to talk held, the other hears it; the server is found by its announce."""
    import shutil, subprocess
    pytest.importorskip("partyline")
    server_bin = shutil.which("partyline-server") or os.path.join(os.path.dirname(sys.executable), "partyline-server")
    a = net("Alpha", server=True, transport=True, plugins=["voice"])
    b = net("Bravo", plugins=["voice"])
    cfg = tmp_path / "pl-rns"
    cfg.mkdir()
    (cfg / "config").write_text("[reticulum]\n  enable_transport = No\n  share_instance = No\n[logging]\n  loglevel = 2\n[interfaces]\n"
                                "  [[Hub]]\n    type = TCPClientInterface\n    enabled = yes\n    target_host = 127.0.0.1\n    target_port = %d\n" % net.hub_port)
    srv = subprocess.Popen([server_bin, "--configdir", str(cfg), "--statedir", str(tmp_path / "pl-state"), "--name", "Test party",
                            "--room", "Lobby:opus-med", "--announce-interval", "1"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        assert a.get("/api/plugins/voice/rooms/status")["available"]
        servers = wait(lambda: [s for s in b.get("/api/plugins/voice/rooms/servers")["servers"] if s["name"] == "Test party"], 90)
        hub = servers[0]["hash"]
        for n in (a, b):
            n.post("/api/plugins/voice/rooms/connect", {"server": hub, "room": "Lobby"})
        def in_lobby(n):
            st = n.get("/api/plugins/voice/rooms/status")
            lobby = [r for r in st.get("rooms", []) if r["name"] == "Lobby"]
            return st.get("state") == "connected" and lobby and st.get("room") == lobby[0]["id"] and lobby[0]["people"] >= 2
        assert wait(lambda: in_lobby(a) and in_lobby(b), 60), (a.get("/api/plugins/voice/rooms/status"), b.get("/api/plugins/voice/rooms/status"))
        names = {p["name"] for p in a.get("/api/plugins/voice/rooms/status")["people"]}
        assert {"Alpha", "Bravo"} <= names
        a.post("/api/plugins/voice/rooms/talk", {"down": True})              # push to talk, held
        base = lambda n: n.http.base_url.copy_with(scheme="ws", path="/api/plugins/voice/audio", query=b"token=" + n.token.encode())
        heard_a, heard_b = asyncio.run(talk(str(base(a)), str(base(b))))
        a.post("/api/plugins/voice/rooms/talk", {"down": False})
        assert len(heard_b) > 48000 * 2 and rms(heard_b) > 1000, "Bravo heard %d bytes, rms %.0f" % (len(heard_b), rms(heard_b))
        # while in a room no call can start, and leaving works
        assert a.http.post("/api/plugins/voice/call", json={"peer": b.address}).status_code == 400
        a.post("/api/plugins/voice/rooms/leave")
        assert a.get("/api/plugins/voice/rooms/status")["state"] == "idle"
    finally:
        srv.terminate()
        try:
            srv.wait(10)
        except Exception:
            srv.kill()


def test_voicemail(net):
    a = net("Alpha", server=True, transport=True, plugins=["voice"])
    b = net("Bravo", plugins=["voice"])
    assert b.get("/api/plugins/voice/voicemail")["settings"]["on"] is False            # off at first
    assert wait(lambda: a.knows(b) and b.knows(a))
    b.http.put("/api/plugins/voice/settings", json={"accept": "anyone"}).raise_for_status()
    b.http.put("/api/plugins/voice/voicemail/settings", json={"on": True, "after_s": 5, "max_s": 15}).raise_for_status()
    a.post("/api/plugins/voice/call", {"peer": b.address})
    assert wait(lambda: b.get("/api/plugins/voice/status")["status"] == "ringing", 60)
    assert wait(lambda: b.get("/api/plugins/voice/status")["status"] == "voicemail", 20)     # nobody answered: voicemail did
    assert wait(lambda: a.get("/api/plugins/voice/status")["status"] == "in call", 20)
    base = lambda n: n.http.base_url.copy_with(scheme="ws", path="/api/plugins/voice/audio", query=b"token=" + n.token.encode())

    async def leave_message():
        heard = bytearray()
        async with websockets.connect(str(base(a))) as ws:
            async def listen():
                try:
                    while True:
                        m = await asyncio.wait_for(ws.recv(), 10)
                        if isinstance(m, bytes):
                            heard.extend(m)
                except Exception:
                    pass
            t = asyncio.create_task(listen())
            await asyncio.sleep(2)                                    # the greeting
            pcm = tone(4, 500)
            for i in range(0, len(pcm), 1920):
                await ws.send(pcm[i:i + 1920]); await asyncio.sleep(0.02)
            await asyncio.sleep(1)
            t.cancel()
        return bytes(heard)
    heard = asyncio.run(leave_message())
    assert rms(heard) > 300, "Alpha did not hear the greeting (rms %.0f)" % rms(heard)
    a.post("/api/plugins/voice/hangup")
    msgs = wait(lambda: b.get("/api/plugins/voice/voicemail")["messages"], 30)
    m = msgs[0]
    assert m["from"] == a.address and m["name"] == "Alpha" and m["seconds"] >= 2 and m["heard"] is False
    wav = b.http.get("/api/plugins/voice/voicemail/%s/audio" % m["id"])
    assert wav.status_code == 200 and wav.content[:4] == b"RIFF" and rms(wav.content[44:]) > 1000
    assert b.get("/api/plugins/voice/voicemail")["messages"][0]["heard"] is True
    assert b.http.get("/api/plugins/voice/voicemail/../../settings/audio").status_code in (404, 400)
    b.http.delete("/api/plugins/voice/voicemail/%s" % m["id"]).raise_for_status()
    assert b.get("/api/plugins/voice/voicemail")["messages"] == []


def test_hosting_a_voice_room_server(net):
    pytest.importorskip("partyline")
    a = net("Alpha", server=True, transport=True, plugins=["voice"])
    b = net("Bravo", plugins=["voice"])
    h = a.get("/api/plugins/voice/rooms/host")
    assert h["on"] is False and h["running"] is False                                  # off at first
    assert a.http.put("/api/plugins/voice/rooms/host", json={"rooms": [{"name": "X", "profile": "nope"}]}).status_code == 400
    h = a.http.put("/api/plugins/voice/rooms/host", json={"on": True, "name": "Alpha net", "announce_every_min": 1,
                                                          "rooms": [{"name": "Lobby", "profile": "opus-med"}, {"name": "Slow", "profile": "c2-1200"}]}).json()
    assert h["running"] and len(h["address"]) == 32 and [r["name"] for r in h["rooms"]] == ["Lobby", "Slow"]
    srv = wait(lambda: [s for s in b.get("/api/plugins/voice/rooms/servers")["servers"] if s["name"] == "Alpha net"], 90)
    assert srv[0]["hash"] == h["address"]
    b.post("/api/plugins/voice/rooms/connect", {"server": h["address"], "room": "Lobby"})
    a.post("/api/plugins/voice/rooms/connect", {"server": h["address"], "room": "Lobby"})       # the host's own user joins too
    ok = wait(lambda: sorted(a.get("/api/plugins/voice/rooms/host")["rooms"][0]["people"]) == ["Alpha", "Bravo"], 60)
    if not ok:
        import json as _j
        print("HOST", _j.dumps(a.get("/api/plugins/voice/rooms/host").get("rooms")))
        for n in (a, b):
            st = n.get("/api/plugins/voice/rooms/status")
            print(n.name, {k: st.get(k) for k in ("state", "room", "error", "server_name")}, [(p["name"], p["room"]) for p in st.get("people", [])])
    assert ok
    a.post("/api/plugins/voice/rooms/talk", {"down": True})
    heard_a, heard_b = asyncio.run(talk(str(a.http.base_url.copy_with(scheme="ws", path="/api/plugins/voice/audio", query=b"token=" + a.token.encode())),
                                        str(b.http.base_url.copy_with(scheme="ws", path="/api/plugins/voice/audio", query=b"token=" + b.token.encode()))))
    a.post("/api/plugins/voice/rooms/talk", {"down": False})
    assert rms(heard_b) > 1000, "Bravo heard rms %.0f" % rms(heard_b)
    a.http.put("/api/plugins/voice/rooms/host", json={"on": False}).raise_for_status()
    assert a.get("/api/plugins/voice/rooms/host")["running"] is False
