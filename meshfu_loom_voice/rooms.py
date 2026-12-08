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
        host = getattr(self.v, "host", None)
        if host is not None and host.server is not None and host.server.destination.hash.hex() == server:
            self.client = LocalClient(host, self.mode, name[:32])    # our own server: joined in this process
            self.client.connect(room, password)
            self.error = self.client.error
            return self.status()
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
                   rooms=[{"id": ch.id, "name": ch.name, "profile": ch.profile, "description": getattr(ch, "description", "") or "",
                           "locked": bool(getattr(ch, "locked", None) if hasattr(ch, "locked") else getattr(ch, "password", None)),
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


PROFILES = ("opus-high", "opus-med", "opus-low", "c2-3200", "c2-2400", "c2-1200", "c2-700")
HOST_DEFAULTS = {"on": False, "name": "", "password": "", "hidden": False, "announce_every_min": 60,
                 "rooms": [{"name": "Lobby", "profile": "opus-med"}]}


class Host:
    """A Partyline server run by this node (off at first): its own identity and address, rooms with a codec each, an
    optional password. Partyline's own clients, Loom and MeshFu join it like any other."""

    def __init__(self, voice, cfg):
        self.v, self.engine, self.RNS = voice, voice.engine, voice.RNS
        self.cfg = dict(HOST_DEFAULTS, **(cfg or {}))
        self.server, self.error, self.running = None, None, True
        threading.Thread(target=self._announcer, daemon=True, name="loom-voice-host").start()

    def _identity(self):
        import os
        p = os.path.join(self.v.loom.data_dir, "partyline_identity")
        if os.path.isfile(p):
            return self.RNS.Identity.from_file(p)
        ident = self.RNS.Identity()
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(ident.get_private_key())
        return ident

    def start(self):
        import os
        if self.server is not None:
            return
        try:
            import partyline.server as ps
        except Exception:
            self.error = "Hosting voice rooms needs Partyline installed beside Loom (pip install partyline)."
            return
        state = os.path.join(self.v.loom.data_dir, "partyline")
        os.makedirs(state, mode=0o700, exist_ok=True)
        c = self.cfg
        config = {"name": c["name"] or (self.engine.settings["name"] or "MeshFu") + " voice", "password": c["password"] or None,
                  "hidden": bool(c["hidden"]), "profile": "opus-med", "rooms": [{"name": r["name"], "profile": r["profile"]} for r in c["rooms"]]}
        try:
            self.server = ps.Server(self._identity(), config, state_dir=state, config_path=os.path.join(state, "server.json"))
            self.error = None
            self.announce()
        except BaseException as e:                          # Partyline raises SystemExit on a bad profile
            self.server, self.error = None, "could not start: %s" % e

    def stop(self):
        s, self.server = self.server, None
        if s is not None:
            try:
                for m in list(s.members.values()):
                    try:
                        m.link.teardown()
                    except Exception:
                        pass
                self.RNS.Transport.deregister_destination(s.destination)
            except Exception:
                pass

    def announce(self):
        if self.server is not None:
            self.server.destination.announce()
            self.last = time.time()

    def _announcer(self):
        self.last = 0
        while self.running:
            time.sleep(15)
            every = int(self.cfg.get("announce_every_min") or 0)
            if self.server is not None and every and time.time() - self.last > every * 60:
                try:
                    self.announce()
                except Exception:
                    pass

    def status(self):
        s = self.server
        out = {"on": bool(self.cfg["on"]), "running": s is not None, "error": self.error,
               "settings": dict(self.cfg, password="", password_set=bool(self.cfg["password"])), "profiles": list(PROFILES)}
        if s is not None:
            with s.lock:
                members = list(s.members.values())
                out.update(address=s.destination.hash.hex(), name=s.name,
                           rooms=[{"id": r.id, "name": r.name, "profile": r.profile,
                                   "people": [getattr(m, "name", "?") for m in members if getattr(getattr(m, "room", None), "id", None) == r.id]}
                                  for r in s.rooms.values()])
        return out

    def set(self, body):
        c = dict(self.cfg)
        if "name" in body:
            c["name"] = str(body["name"] or "").strip()[:32]
        if "password" in body and body["password"] is not None:   # empty: no password; left out: unchanged
            c["password"] = str(body["password"])[:64]
        if "hidden" in body:
            c["hidden"] = bool(body["hidden"])
        if "announce_every_min" in body:
            c["announce_every_min"] = max(0, min(int(body["announce_every_min"]), 24 * 60))
        if "rooms" in body:
            rooms = []
            for r in body["rooms"] or []:
                name = str((r or {}).get("name") or "").strip()[:32]
                prof = (r or {}).get("profile") or "opus-med"
                if not name or prof not in PROFILES:
                    raise self.engine.Error("Each room needs a name and a profile (%s)." % ", ".join(PROFILES))
                rooms.append({"name": name, "profile": prof})
            if not rooms:
                raise self.engine.Error("A server needs at least one room.")
            c["rooms"] = rooms[:16]
        if "on" in body:
            c["on"] = bool(body["on"])
        self.cfg = c
        self.stop()                                          # settings take effect by starting again
        if c["on"]:
            self.start()
        return c


class LocalClient:
    """The host's own user in its own server. Reticulum cannot link a node to a destination in its own process, so
    this joins as Partyline's dial-in callers do (a bridge member): what is said in the room is decoded here and goes
    to the browser; what the browser says is coded with the room's codec and relayed. It answers the same questions
    as Partyline's Client, so the page sees no difference."""

    def __init__(self, host, mode, name):
        import collections
        import numpy as np
        import partyline.common as pcm
        self.np, self.pcm, self.host, self.srv = np, pcm, host, host.server
        self.cfg = type("Cfg", (), {"mode": mode})()
        self.state, self.error, self.muted, self.ptt_down = "connecting", None, False, False
        self.lock = threading.Lock()
        self.events = collections.deque(maxlen=200)
        self.last_heard, self.decoders = {}, {}
        self.member, self.name, self.seq = None, name, 0
        self.pending = np.zeros((0, 1), dtype="float32")
        self.server_hash = self.srv.destination.hash
        self.server_name, self.motd = self.srv.name, self.srv.motd

    # what Rooms.status reads
    @property
    def channels(self):
        return {r.id: r for r in self.srv.rooms.values()}

    @property
    def users(self):
        with self.srv.lock:
            ms = [m for m in self.srv.members.values() if m.admitted]
        return {m.member_id: type("U", (), {"sid": m.member_id, "name": m.name, "room": getattr(m.room, "id", None),
                                             "muted": m.muted, "server_muted": m.server_muted})() for m in ms}

    @property
    def my_sid(self):
        return self.member.member_id if self.member else None

    @property
    def my_room(self):
        return getattr(self.member.room, "id", None) if self.member else None

    @property
    def can_speak_here(self):
        return bool(self.member and self.member.speaker)

    @property
    def ptt_room(self):
        return bool(self.member and self.member.room and self.member.room.ptt)

    @property
    def transmitting(self):
        return bool(self.member) and not self.muted and (self.cfg.mode == "open" or (self.cfg.mode == "ptt" and self.ptt_down))

    def connect(self, room_name=None, password=None):
        room = self.srv.find_room(room_name) if room_name else None
        room = room or self.srv.default_room
        member, err = self.srv.add_bridge_member(self, self.host.engine.identity, self.name, room)
        if err:
            self.state, self.error = "idle", err
            self.events.append(("error", err))
            return
        self.member, self.state = member, "connected"
        self.events.append(("connected",))
        with bridge.BRIDGE.lock:                            # the browser's microphone now feeds this room
            bridge.BRIDGE.source = self

    def find_channel(self, name):
        return self.srv.find_room(name)

    def move(self, room_id, password=None):
        room = self.srv.rooms.get(room_id)
        if room is None or self.member is None:
            return
        reason = self.srv.join(self.member, room, password)
        if reason:
            self.events.append(("denied", room_id, reason))
        else:
            self.srv.broadcast({self.pcm.FIELD_USER: self.member.as_user()})
            self.pending = self.np.zeros((0, 1), dtype="float32")

    def set_transmit(self, down):
        self.ptt_down = bool(down)
        if not down and self.member:
            self.srv.relay_end(self.member)

    def set_mode(self, mode):
        self.cfg.mode = mode

    def set_muted(self, muted):
        self.muted = bool(muted)

    def send_text(self, text):
        if self.member:
            self.srv.text(self.member, text)

    def disconnect(self):
        with bridge.BRIDGE.lock:
            if bridge.BRIDGE.source is self:
                bridge.BRIDGE.source = None
        m, self.member = self.member, None
        if m is not None:
            try:
                self.srv.remove_member(self)
            except Exception:
                pass
        self.state = "idle"

    # the browser's microphone (BRIDGE.source): coded with the room's codec and relayed
    def push_pcm(self, pcm):
        if not self.transmitting:
            return
        m = self.member
        room = m.room if m else None
        if room is None:
            return
        np = self.np
        samples = (np.frombuffer(pcm[:len(pcm) // 2 * 2], dtype=np.int16).astype(np.float32) / 32768.0).reshape(-1, 1)
        self.pending = np.concatenate((self.pending, samples))
        per = 48000 * self.pcm.frame_ms(room.profile) // 1000
        if not hasattr(self, "_codec") or self._codec_profile != room.profile:
            self._codec, self._codec_profile = self.pcm.make_codec(room.profile), room.profile
            self._codec.source = type("E", (), {"samplerate": 48000, "channels": 1})()
            self._codec.sink = None
        while len(self.pending) >= per:
            chunk, self.pending = self.pending[:per], self.pending[per:]
            frame = self.pcm.codec_byte(room.profile) + self._codec.encode(chunk)
            self.seq = (self.seq + 1) & 0xFFFF
            self.srv.relay(m, frame, len(frame), self.seq)

    # what the room says (the server calls these on a bridge member)
    def deliver(self, frame, member_id, sequence=None):
        if type(frame) is not bytes or len(frame) < 2:
            return
        cls = self.pcm.codec_type(frame[0])
        if cls is None:
            return
        dec = self.decoders.get(member_id)
        if dec is None or type(dec) is not cls:
            dec = cls()
            dec.sink = type("E", (), {"samplerate": 48000, "channels": None})()
            dec.source = None
            self.decoders[member_id] = dec
        try:
            samples = self.np.asarray(dec.decode(frame[1:]), dtype="float32")
        except Exception:
            return
        self.last_heard[member_id] = time.time()
        mono = samples if samples.ndim == 1 else samples[:, 0]
        bridge.BRIDGE.listeners.send((self.np.clip(mono, -1, 1) * 32767).astype(self.np.int16).tobytes())

    def deliver_end(self, member_id):
        self.last_heard.pop(member_id, None)

    def hangup(self):                                        # removed by the server (kicked, server stopping)
        self.state = "idle"
        self.member = None
        self.events.append(("closed",))
