"""Voice rooms: Partyline servers (group voice on LXST, https://github.com/RFnexus/partyline, Unlicense), joined with
the browser as microphone and speaker, as calls are. Partyline is installed separately (pip install partyline); with
it missing the rooms say so and calls still work.

Partyline's client opens its sound through the names LineSource and LineSink in its own module; they are pointed at
the browser stand-ins, as LXST's Telephony ones are. Push to talk is the start (as Partyline's own); "vox" sends when
someone speaks, "open" all the time."""
import threading, time

from . import bridge

MODES = ("ptt", "vox", "open")


class Rooms:
    receive_path_responses = False

    def __init__(self, voice):
        self.v, self.engine, self.RNS = voice, voice.engine, voice.RNS
        self.client, self.servers, self.lock = None, {}, threading.Lock()
        self.mode, self.error = "ptt", None
        try:
            import LXST
            import partyline.client as pc
            import partyline.common as pcm
        except Exception as e:
            self.available, self.why = False, "Voice rooms need Partyline installed beside Loom (pip install partyline): %s" % e.__class__.__name__
            return
        self.available, self.why, self.pc, self.pcm = True, None, pc, pcm
        source, sink = bridge.make_classes()
        pc.LineSource, pc.LineSink = source, sink                # Partyline's sound: the browser
        self.aspect_filter = "%s.%s" % (LXST.APP_NAME, pcm.ASPECT)
        self.RNS.Transport.register_announce_handler(self)
        self.seen = 0
        threading.Thread(target=self._events, daemon=True, name="loom-voice-rooms").start()

    # ---- servers heard
    def received_announce(self, destination_hash, announced_identity, app_data):
        info = self.pcm.unpack_announce(app_data) if app_data else None
        if not info or info["flags"] & self.pcm.ANNOUNCE_HIDDEN:
            return
        hops = self.RNS.Transport.hops_to(destination_hash)
        with self.lock:
            self.servers[destination_hash.hex()] = dict(info, hash=destination_hash.hex(), hops=hops if hops < 128 else None, t=time.time(),
                                                        password=bool(info["flags"] & self.pcm.ANNOUNCE_PASSWORD),
                                                        allowlist=bool(info["flags"] & self.pcm.ANNOUNCE_ALLOWLIST))

    def list_servers(self):
        with self.lock:
            return sorted(self.servers.values(), key=lambda s: -s["t"])

    # ---- the room client
    def _need(self):
        if not self.available:
            raise self.engine.Error(self.why)

    def connect(self, server, room=None, password=None, server_password=None, mode=None):
        self._need()
        server = str(server or "").strip().lower()
        if len(server) != 32:
            raise self.engine.Error("Give the server's address (32 hex digits).")
        if self.v.state["status"] != "idle":
            raise self.engine.Error("Hang up the call first: one conversation at a time.")
        if mode is not None:
            if mode not in MODES:
                raise self.engine.Error("The mode is ptt (push to talk), vox (when you speak) or open.")
            self.mode = mode
        self.leave()
        name = self.engine.settings["name"] or "MeshFu"
        self.client = self.pc.Client(self.pc.Config(mode=self.mode), self.engine.identity, name[:32])
        self.client.connect(bytes.fromhex(server), room=room or None, password=password or None, server_password=server_password or None)
        self.error = None
        return self.status()

    def leave(self):
        c, self.client = self.client, None
        if c is not None:
            try:
                c.disconnect()
            except Exception:
                pass
        return self.status() if self.available else {"available": False}

    def move(self, room, password=None):
        c = self._client()
        ch = c.find_channel(str(room or ""))
        if ch is None:
            raise self.engine.Error("No room called %s on this server." % room)
        c.move(ch.id, password or None)
        return self.status()

    def talk(self, down):
        self._client().set_transmit(bool(down))
        return {"transmitting": self._client().transmitting}

    def set_mode(self, mode):
        if mode not in MODES:
            raise self.engine.Error("The mode is ptt (push to talk), vox (when you speak) or open.")
        self.mode = mode
        if self.client:
            self.client.set_mode(mode)
        return self.status()

    def mute(self, muted):
        self._client().set_muted(bool(muted))
        return self.status()

    def say(self, text):
        text = str(text or "").strip()[:500]
        if text:
            self._client().send_text(text)
        return {"ok": True}

    def _client(self):
        self._need()
        if self.client is None:
            raise self.engine.Error("Not in a room. Join one first.")
        return self.client

    def status(self):
        if not self.available:
            return {"available": False, "why": self.why}
        c = self.client
        out = {"available": True, "mode": self.mode, "error": self.error, "state": "idle", "servers": len(self.servers)}
        if c is None:
            return out
        with c.lock:
            channels = list(c.channels.values())
            users = list(c.users.values())
        now = time.time()
        out.update(state=c.state, server=c.server_hash.hex() if c.server_hash else None, server_name=c.server_name, motd=c.motd,
                   room=c.my_room, can_speak=c.can_speak_here, ptt_room=c.ptt_room, muted=c.muted, transmitting=c.transmitting,
                   error=c.error or self.error,
                   rooms=[{"id": ch.id, "name": ch.name, "profile": ch.profile, "description": ch.description, "locked": ch.locked,
                           "people": sum(1 for u in users if u.room == ch.id)} for ch in channels],
                   people=[{"id": u.sid, "name": u.name, "room": u.room, "muted": bool(u.muted or u.server_muted), "me": u.sid == c.my_sid,
                            "talking": now - c.last_heard.get(u.sid, 0) < 0.8} for u in users])
        return out

    def _events(self):
        """Partyline's events, passed on to the page (who joined, who talks, text, errors)."""
        while True:
            time.sleep(0.25)
            c = self.client
            if c is None:
                continue
            got = []
            while c.events:
                try:
                    got.append(c.events.popleft())
                except IndexError:
                    break
            for ev in got:
                kind = ev[0] if ev else "?"
                if kind == "error":
                    self.error = str(ev[1])[:200] if len(ev) > 1 else "error"
                text = None
                if kind == "text" and len(ev) > 2:
                    sender = c.users.get(ev[1])
                    text = {"from": getattr(sender, "name", None) or str(ev[1]), "text": str(ev[2])[:500]}
                self.v.loom.emit("room", {"event": kind, "text": text, "status": self.status()})

    def stop(self):
        self.leave()
        if self.available:
            try:
                self.RNS.Transport.deregister_announce_handler(self)
            except Exception:
                pass
