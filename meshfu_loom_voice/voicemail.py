"""Voicemail: off at first. When on, a call that rings unanswered for a while is answered by the node: a greeting
plays (a recorded one, or two short tones), then what the caller says is kept as a WAV file, up to a limit. Messages
are listed, played and deleted on the page; their files are readable by this node's owner only."""
import json, math, os, re, struct, threading, time, wave

from . import bridge

DEFAULTS = {"on": False, "after_s": 25, "max_s": 60}
ID = re.compile(r"^[0-9]{10,13}-[0-9a-f]{8}$")
RATE = 48000


def tones():
    """Two short tones, as a greeting when none was recorded."""
    out = bytearray()
    for hz, ms in ((660, 250), (0, 120), (880, 350)):
        n = int(RATE * ms / 1000)
        for i in range(n):
            env = min(1.0, i / 480, (n - i) / 480)
            out += struct.pack("<h", int(9000 * env * math.sin(2 * math.pi * hz * i / RATE)) if hz else 0)
    return bytes(out)


class Voicemail:
    def __init__(self, voice, cfg):
        self.v = voice
        self.cfg = dict(DEFAULTS, **(cfg or {}))
        self.dir = os.path.join(voice.loom.data_dir, "voicemail")
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        self.timer, self.session = None, None
        self.lock = threading.Lock()

    # ---- called by the phone
    def ringing(self, identity):
        if not self.cfg["on"]:
            return
        self.cancel()
        self.timer = threading.Timer(max(5, int(self.cfg["after_s"])), self._answer, args=(identity,))
        self.timer.daemon = True
        self.timer.start()

    def ended(self):
        self.cancel()
        self._finish()

    def cancel(self):
        t, self.timer = self.timer, None
        if t is not None:
            t.cancel()

    # ---- a message
    def _answer(self, identity):
        v = self.v
        if v.state["status"] != "ringing":
            return
        addr, name = v._who(identity)
        sid = "%d-%s" % (int(time.time() * 1000), (addr or "0" * 32)[:8])
        s = {"id": sid, "from": addr, "name": name, "t": time.time(), "pcm": bytearray(), "recording": False}
        with self.lock:
            self.session = s

        def listen(pcm):
            if s["recording"] and len(s["pcm"]) < RATE * 2 * int(self.cfg["max_s"]):
                s["pcm"].extend(pcm)
        s["listen"] = listen
        bridge.BRIDGE.listeners.add(listen)
        try:
            remote = v.tel.active_call.get_remote_identity() if v.tel.active_call else None
            if remote is None or not v.tel.answer(remote):
                raise RuntimeError("not answered")
        except Exception:
            self._finish(keep=False)
            return
        v._set("voicemail", identity, "taking a message")
        threading.Thread(target=self._run, args=(s,), daemon=True, name="loom-voicemail").start()

    def _greeting(self):
        p = os.path.join(self.dir, "greeting.wav")
        if os.path.isfile(p):
            try:
                with wave.open(p, "rb") as w:
                    if w.getnchannels() == 1 and w.getsampwidth() == 2 and w.getframerate() == RATE:
                        return w.readframes(w.getnframes())
            except Exception:
                pass
        return tones()

    def _run(self, s):
        time.sleep(0.5)
        g = self._greeting()
        step = int(RATE * 0.02) * 2                                       # 20 ms
        for i in range(0, len(g), step):                                  # at the pace it is spoken
            if self.session is not s:
                return
            bridge.BRIDGE.push(g[i:i + step])
            time.sleep(0.02)
        s["recording"] = True
        end = time.time() + int(self.cfg["max_s"])
        while self.session is s and time.time() < end and self.v.state["status"] == "voicemail":
            time.sleep(0.25)
        if self.session is s:
            try:
                self.v.tel.hangup()
            except Exception:
                pass
            self.v._set("idle", None, "message taken")
            self._finish()

    def _finish(self, keep=True):
        with self.lock:
            s, self.session = self.session, None
        if s is None:
            return
        bridge.BRIDGE.listeners.remove(s.get("listen"))
        if not keep or len(s["pcm"]) < RATE * 2 // 2:                    # under half a second: nothing said
            return
        path = os.path.join(self.dir, s["id"] + ".wav")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh, wave.open(fh, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(bytes(s["pcm"]))
        meta = {"id": s["id"], "from": s["from"], "name": s["name"], "t": s["t"], "seconds": round(len(s["pcm"]) / 2 / RATE, 1), "heard": False}
        fd = os.open(os.path.join(self.dir, s["id"] + ".json"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(meta, fh)
        self.v.loom.emit("voicemail", meta)

    # ---- the page
    def list(self):
        out = []
        for n in sorted(os.listdir(self.dir), reverse=True):
            if n.endswith(".json") and ID.match(n[:-5]):
                try:
                    with open(os.path.join(self.dir, n), encoding="utf-8") as fh:
                        out.append(json.load(fh))
                except Exception:
                    pass
        return out

    def _id(self, mid):
        if not ID.match(str(mid or "")):
            raise self.v.engine.Error("No such message.", status=404)
        return os.path.join(self.dir, str(mid))

    def audio(self, mid):
        p = self._id(mid) + ".wav"
        if not os.path.isfile(p):
            raise self.v.engine.Error("No such message.", status=404)
        meta = p[:-4] + ".json"
        try:
            with open(meta, encoding="utf-8") as fh:
                m = json.load(fh)
            if not m.get("heard"):
                m["heard"] = True
                with open(meta, "w", encoding="utf-8") as fh:
                    json.dump(m, fh)
        except Exception:
            pass
        return p

    def delete(self, mid):
        base = self._id(mid)
        for ext in (".wav", ".json"):
            try:
                os.remove(base + ext)
            except FileNotFoundError:
                pass
        return {"ok": True}

    def set_greeting(self, wav_bytes):
        """A WAV of 16-bit mono sound at 48 kHz, up to 30 seconds; empty: back to the tones."""
        p = os.path.join(self.dir, "greeting.wav")
        if not wav_bytes:
            try:
                os.remove(p)
            except FileNotFoundError:
                pass
            return {"greeting": "tones"}
        import io
        try:
            with wave.open(io.BytesIO(wav_bytes), "rb") as w:
                ok = w.getnchannels() == 1 and w.getsampwidth() == 2 and w.getframerate() == RATE and w.getnframes() <= RATE * 30
        except Exception:
            ok = False
        if not ok:
            raise self.v.engine.Error("The greeting must be a WAV file of 16-bit mono sound at 48 kHz, up to 30 seconds.")
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(wav_bytes)
        return {"greeting": "recorded"}

    def has_greeting(self):
        return os.path.isfile(os.path.join(self.dir, "greeting.wav"))

    def set(self, body):
        c = dict(self.cfg)
        if "on" in body:
            c["on"] = bool(body["on"])
        if "after_s" in body:
            c["after_s"] = max(5, min(int(body["after_s"]), 55))       # before LXST's own ring time runs out
        if "max_s" in body:
            c["max_s"] = max(10, min(int(body["max_s"]), 300))
        self.cfg = c
        return c
