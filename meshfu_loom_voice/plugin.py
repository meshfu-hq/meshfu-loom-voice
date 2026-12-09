"""Voice: calls with Sideband, MeshChatX, Columba and rnphone users, through LXST (installed separately; see README).

The node gets an LXST phone on its own identity (destination "lxst.telephony"). The browser is microphone and speaker:
it sends and gets 16-bit mono PCM at 48 kHz over a WebSocket (/api/plugins/voice/audio?token=...).

Who may call starts at nobody (calls out still work). While nobody may call, the phone is not announced either, so
nobody learns that this node takes calls. The codec follows the way to the other phone: Codec2 when that way is slow
(a LoRa radio), Opus otherwise, unless a profile is chosen."""
import asyncio, json, os, threading, time

from fastapi import WebSocket, WebSocketDisconnect

from . import bridge
from .rooms import HOST_DEFAULTS, Host, Rooms
from .voicemail import DEFAULTS as VM_DEFAULTS, Voicemail

PLUGIN = {"requires": ["identity:use", "messages:read", "settings:read", "network:raw"], "id": "voice", "title": "Voice", "needs": ["LXST"], "panel": "voice.html",
          "description": "Calls with Sideband, MeshChatX and Columba users (LXST). LXST is installed separately."}
DEFAULTS = {"accept": "nobody", "profile": "auto", "voicemail": dict(VM_DEFAULTS), "host": dict(HOST_DEFAULTS)}
ACCEPT = ("nobody", "favorites", "anyone")
SLOW_BPS = 20000                         # slower than this somewhere on the way: Codec2
SLOW_CONNECT_S, FAST_CONNECT_S = 30, 10  # how long a call's link may take to come up
PATH_WAIT_S = 20                         # how long to wait for a way to the other phone before choosing


class Voice:
    def __init__(self, loom):
        try:
            import LXST                                                  # noqa: F401
            from LXST.Primitives.Telephony import Profiles, Telephone
        except ImportError:
            raise RuntimeError("LXST isn't installed. In MeshFu, get it under Plugins, Parts to get. Without MeshFu, install it beside Loom (pip install lxst) and restart.")
        self.loom, self.engine, self.RNS = loom, loom.engine, loom.RNS
        self.Profiles, self.Telephone = Profiles, Telephone
        self.path = os.path.join(loom.data_dir, "settings.json")
        self.cfg = dict(DEFAULTS)
        if os.path.isfile(self.path):
            with open(self.path, encoding="utf-8") as fh:
                self.cfg.update({k: v for k, v in json.load(fh).items() if k in DEFAULTS})
        bridge.install()
        self.state = {"status": "idle", "peer": None, "identity": None, "since": None, "profile": None, "muted": False, "text": ""}
        self.lock = threading.Lock()
        self.tel = Telephone(self.engine.identity, allowed=Telephone.ALLOW_NONE)
        if self.cfg["accept"] == "nobody":
            self.tel.last_announce = time.time()                     # its first job would announce: not while closed
        self.tel.set_ringing_callback(self._ringing)
        self.tel.set_established_callback(self._established)
        self.tel.set_ended_callback(lambda ident: self._ended(ident, "ended"))
        self.tel.set_busy_callback(lambda ident: self._ended(ident, "busy"))
        self.tel.set_rejected_callback(lambda ident: self._ended(ident, "rejected"))
        self.running = True
        self._apply_allowed()
        threading.Thread(target=self._loop, daemon=True, name="loom-voice").start()
        r = loom.router
        for path, fn, methods in (("/status", self.status, ["GET"]), ("/settings", self.set, ["PUT"]), ("/call", self.call, ["POST"]),
                                  ("/answer", self.answer, ["POST"]), ("/hangup", self.hangup, ["POST"]), ("/mute", self.mute, ["POST"])):
            r.add_api_route(path, fn, methods=methods)
        r.add_api_websocket_route("/audio", self.audio)
        # voicemail (off at first)
        self.vm = Voicemail(self, self.cfg["voicemail"])

        def vm_view():
            return {"settings": self.vm.cfg, "messages": self.vm.list(), "greeting": "recorded" if self.vm.has_greeting() else "tones"}

        def vm_set(body: dict):
            self.cfg["voicemail"] = self.vm.set(body)
            self._save()
            return vm_view()

        def vm_audio(mid: str):
            from fastapi.responses import FileResponse
            return FileResponse(self.vm.audio(mid), media_type="audio/wav", headers={"Cache-Control": "no-store"})

        def vm_delete(mid: str):
            return self.vm.delete(mid)

        def vm_greeting(body: dict):
            import base64
            data = body.get("wav_b64")
            return self.vm.set_greeting(base64.b64decode(data) if data else None)
        for path, fn, methods in (("/voicemail", vm_view, ["GET"]), ("/voicemail/settings", vm_set, ["PUT"]), ("/voicemail/greeting", vm_greeting, ["PUT"]),
                                  ("/voicemail/{mid}/audio", vm_audio, ["GET"]), ("/voicemail/{mid}", vm_delete, ["DELETE"])):
            r.add_api_route(path, fn, methods=methods)
        # voice rooms (Partyline), when Partyline is installed
        self.rooms = R = Rooms(self)

        def servers():
            return {"servers": R.list_servers()}

        def connect(body: dict):
            return R.connect(body.get("server"), body.get("room"), body.get("password"), body.get("server_password"), body.get("mode"))

        def move(body: dict):
            return R.move(body.get("room"), body.get("password"))

        def talk(body: dict):
            return R.talk(body.get("down"))

        def mode(body: dict):
            return R.set_mode(body.get("mode"))

        def mute(body: dict):
            return R.mute(body.get("muted", True))

        def say(body: dict):
            return R.say(body.get("text"))
        for path, fn, methods in (("/rooms/status", R.status, ["GET"]), ("/rooms/servers", servers, ["GET"]), ("/rooms/connect", connect, ["POST"]),
                                  ("/rooms/leave", R.leave, ["POST"]), ("/rooms/move", move, ["POST"]), ("/rooms/talk", talk, ["POST"]),
                                  ("/rooms/mode", mode, ["PUT"]), ("/rooms/mute", mute, ["POST"]), ("/rooms/say", say, ["POST"])):
            r.add_api_route(path, fn, methods=methods)
        # a voice room server run by this node (off at first)
        self.host = Host(self, self.cfg["host"])
        if self.host.cfg["on"]:
            self.host.start()

        def host_set(body: dict):
            self.cfg["host"] = self.host.set(body)
            self._save()
            return self.host.status()
        r.add_api_route("/rooms/host", self.host.status, methods=["GET"])
        r.add_api_route("/rooms/host", host_set, methods=["PUT"])

    def _save(self):
        tmp = self.path + ".new"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(self.cfg, fh, indent=1)
        os.replace(tmp, self.path)

    # ---- who may call ----------------------------------------------------------------------------------------------
    def _allowed(self):
        who = self.cfg["accept"]
        if who == "anyone":
            return self.Telephone.ALLOW_ALL
        if who == "favorites":
            out = []
            for p in self.engine.store.peers(favorites=True):
                ident = self.RNS.Identity.recall(bytes.fromhex(p["hash"]))
                if ident is not None:
                    out.append(ident.hash)
            return out
        return self.Telephone.ALLOW_NONE

    def _apply_allowed(self):
        self.tel.set_allowed(self._allowed())

    def _loop(self):
        n = 0
        while self.running:
            time.sleep(15)
            n += 1
            if self.cfg["accept"] == "nobody":
                self.tel.last_announce = time.time()                 # not announced while nobody may call
            elif n % 4 == 0:
                self._apply_allowed()                                # favourites change

    # ---- call state -----------------------------------------------------------------------------------------------
    def _who(self, identity):
        if identity is None:
            return None, None
        addr = self.RNS.Destination.hash(identity, "lxmf", "delivery").hex()
        return addr, (self.engine.store.peer(addr) or {}).get("name")

    def _set(self, status, identity=None, text=""):
        addr, name = self._who(identity)
        with self.lock:
            if identity is not None or status == "idle":
                self.state.update(peer=addr, name=name, identity=identity.hash.hex() if identity else None)
            self.state.update(status=status, since=time.time(), text=text)
            if status == "idle":
                self.state.update(profile=None, muted=False)
            view = dict(self.state)
        self.loom.emit("state", view)

    def _ringing(self, identity):
        self._set("ringing", identity, "incoming call")
        self.vm.ringing(identity)

    def _established(self, identity):
        prof = None
        try:
            prof = self.Profiles.profile_name(self.tel.active_profile)
        except Exception:
            pass
        with self.lock:
            self.state["profile"] = prof
        self._set("in call", identity)

    def _ended(self, identity, why):
        self.vm.ended()
        self._set("idle", None, {"ended": "call ended", "busy": "the other phone is busy", "rejected": "call declined"}.get(why, why))

    # ---- API ------------------------------------------------------------------------------------------------------
    def status(self):
        with self.lock:
            v = dict(self.state)
        v.update(accept=self.cfg["accept"], profile_setting=self.cfg["profile"], choices=list(ACCEPT),
                 profiles=["auto"] + [self.Profiles.profile_name(p) for p in self.Profiles.available_profiles()],
                 address=self.engine.address, phone=self.tel.destination.hash.hex(), frames_in=bridge.BRIDGE.frames_in,
                 frames_out=bridge.BRIDGE.frames_out, listeners=len(bridge.BRIDGE.listeners.fns))
        return v

    def _profile_for(self, identity):
        choice = self.cfg["profile"]
        if choice != "auto":
            for p in self.Profiles.available_profiles():
                if self.Profiles.profile_name(p) == choice:
                    return p
        dest = self.RNS.Destination.hash(identity, "lxmf", "delivery")
        if not self.RNS.Transport.has_path(dest):                  # no way known yet: ask, and wait a little for it
            self.RNS.Transport.request_path(dest)
            t = time.time()
            while not self.RNS.Transport.has_path(dest) and time.time() - t < PATH_WAIT_S:
                time.sleep(0.5)
        try:
            rate = self.engine.path_rate(dest, probe=False)         # the first hop, or an open link's measure
            if self.RNS.Transport.hops_to(dest) > 1 and not (getattr(self.engine.router, "direct_links", {}) or {}).get(dest):
                # further than one hop: the first hop says little (a fast link to a RadioHead may lead on to LoRa).
                # Measure the whole way; when that cannot be done, the speed is not known.
                rate = self.engine._probe_rate(dest)
        except Exception as e:
            self.loom.emit("log", {"level": "warning", "text": "voice: path rate not measured: %s" % e})
            rate = None
        with self.lock:
            self.state["path_bps"] = rate                              # what the choice was made on, for the page
        # not measured: take the way as slow. Codec2 on a fast way costs only quality; Opus on LoRa breaks the call
        slow = rate is None or rate < SLOW_BPS
        # LXST gives a call's link 5 s to come up: too short over a few LoRa hops
        self.tel.set_connect_timeout(SLOW_CONNECT_S if slow else FAST_CONNECT_S)
        return self.Profiles.BANDWIDTH_VERY_LOW if slow else self.Profiles.DEFAULT_PROFILE

    def call(self, body: dict):
        """{"peer": a person's address}: calls their phone (the same identity's "lxst.telephony")."""
        peer = str(body.get("peer") or "").strip().lower()
        if len(peer) != 32:
            raise self.engine.Error("Give the person's address (32 hex digits).")
        if self.state["status"] != "idle":
            raise self.engine.Error("There is a call already.")
        if getattr(self, "rooms", None) and self.rooms.client is not None:
            raise self.engine.Error("Leave the voice room first: one conversation at a time.")
        identity = self.RNS.Identity.recall(bytes.fromhex(peer))
        if identity is None:
            self.RNS.Transport.request_path(bytes.fromhex(peer))
            raise self.engine.Error("This person's key is not known yet: wait for their announce, or add their address card.")
        self._set("calling", identity, "finding the way")

        def go():
            try:
                profile = self._profile_for(identity)
                with self.lock:
                    self.state["profile"] = self.Profiles.profile_name(profile)
                self._set("calling", identity, "calling")
                self.tel.call(identity, profile=profile)
            except Exception as e:
                self._set("idle", None, "could not call: %s" % e)
        threading.Thread(target=go, daemon=True).start()
        return self.status()

    def answer(self):
        self.vm.cancel()                                             # answered in person: no voicemail
        ident = self.state.get("identity")
        if self.state["status"] != "ringing" or not ident:
            raise self.engine.Error("Nothing is ringing.")
        identity = self.tel.active_call.get_remote_identity() if self.tel.active_call else None
        if identity is None or not self.tel.answer(identity):
            raise self.engine.Error("The call could not be answered (it may have ended).")
        return self.status()

    def hangup(self):
        self.vm.cancel()
        self.tel.hangup()
        self._set("idle", None, "you hung up")
        return self.status()

    def mute(self, body: dict):
        on = bool(body.get("muted", True))
        self.tel.mute_transmit(on)
        with self.lock:
            self.state["muted"] = on
        return self.status()

    def set(self, body: dict):
        c = dict(self.cfg)
        if "accept" in body:
            if body["accept"] not in ACCEPT:
                raise self.engine.Error("Who may call: nobody, favorites or anyone.")
            c["accept"] = body["accept"]
        if "profile" in body:
            names = ["auto"] + [self.Profiles.profile_name(p) for p in self.Profiles.available_profiles()]
            if body["profile"] not in names:
                raise self.engine.Error("The profile is one of: %s." % ", ".join(names))
            c["profile"] = body["profile"]
        was = self.cfg["accept"]
        self.cfg = c
        self._save()
        self._apply_allowed()
        if was == "nobody" and c["accept"] != "nobody":
            self.tel.announce()                                      # now others can find this phone
        return self.status()

    # ---- the browser's microphone and speaker ---------------------------------------------------------------------
    async def audio(self, ws: WebSocket):
        await ws.accept()
        loop = asyncio.get_running_loop()
        out = asyncio.Queue(maxsize=50)

        def listen(pcm):                                             # from LXST's threads: hand over, never block
            def put():
                if out.full():
                    out.get_nowait()
                out.put_nowait(pcm)
            loop.call_soon_threadsafe(put)
        bridge.BRIDGE.listeners.add(listen)

        async def sender():
            while True:
                await ws.send_bytes(await out.get())
        task = asyncio.create_task(sender())
        try:
            while True:
                msg = await ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                if msg.get("bytes"):
                    bridge.BRIDGE.push(msg["bytes"])
        except WebSocketDisconnect:
            pass
        finally:
            bridge.BRIDGE.listeners.remove(listen)
            task.cancel()

    def stop(self):
        self.running = False
        for part in ("rooms", "host"):
            try:
                getattr(self, part).stop()
            except Exception:
                pass
        try:
            self.vm.cancel()
        except Exception:
            pass
        try:
            self.tel.hangup()
            self.tel.teardown()
        except Exception:
            pass


def setup(loom):
    return Voice(loom)
