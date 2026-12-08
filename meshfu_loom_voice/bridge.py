"""Browser audio for LXST calls.

LXST's Telephone opens the computer's own microphone and speaker (its LineSource and LineSink). A server has neither,
and the person talking sits at a browser. So, as MeshChatX does (its approach, 0BSD; see NOTICE), the names LineSource
and LineSink in LXST's Telephony module are pointed at the two classes below. LXST's own files are not changed.

BrowserSource takes 16-bit mono PCM at 48 kHz from the browser (any chunk size), cuts it into frames of the call's
frame time and hands them to the call's transmit mixer. BrowserSink gets the received audio and passes it on to every
browser listening, as 16-bit mono PCM at 48 kHz."""
import threading, time

import numpy as np

SAMPLERATE = 48000
MAX_CHUNK = 256 * 1024                 # one message from a browser: well over a second of audio is refused


class Listeners:
    """The browsers listening: each a function taking PCM bytes (it must not block)."""

    def __init__(self):
        self.lock, self.fns = threading.Lock(), set()

    def add(self, fn):
        with self.lock:
            self.fns.add(fn)

    def remove(self, fn):
        with self.lock:
            self.fns.discard(fn)

    def send(self, pcm):
        with self.lock:
            fns = list(self.fns)
        for fn in fns:
            try:
                fn(pcm)
            except Exception:
                pass


class Bridge:
    """What the stand-ins share: the microphone now in use (frames from browsers go there) and who listens."""

    def __init__(self):
        self.listeners = Listeners()
        self.source = None
        self.lock = threading.Lock()
        self.frames_in = self.frames_out = 0

    def push(self, pcm):
        """PCM from a browser's microphone."""
        if not pcm or len(pcm) > MAX_CHUNK:
            return False
        with self.lock:
            src = self.source
        if src is None:
            return False
        src.push_pcm(pcm)
        return True


BRIDGE = Bridge()


def make_classes():
    """The two stand-ins, built on LXST's own base classes (imported here, so this module loads without LXST)."""
    from LXST.Codecs import Raw
    from LXST.Sinks import LocalSink
    from LXST.Sources import LocalSource

    class BrowserSource(LocalSource):
        """In place of LineSource: the browser is the microphone."""

        def __init__(self, preferred_device=None, target_frame_ms=80, codec=None, sink=None, filters=None, gain=0.0, ease_in=0.0, skip=0.0, **_):
            self.preferred_device = preferred_device
            self.target_frame_ms = target_frame_ms or 80
            self.codec = codec if codec is not None else Raw()
            self.sink = sink
            self.samplerate, self.channels, self.bitdepth = SAMPLERATE, 1, 16
            self.samples_per_frame = int(SAMPLERATE * self.target_frame_ms / 1000)
            self.pending = np.zeros((0, 1), dtype=np.float32)
            self.lock = threading.Lock()
            self.should_run = False

        def start(self):
            self.should_run = True
            with BRIDGE.lock:
                BRIDGE.source = self

        def stop(self):
            self.should_run = False
            with BRIDGE.lock:
                if BRIDGE.source is self:
                    BRIDGE.source = None

        def can_receive(self, from_source=None):
            return True

        def handle_frame(self, frame, source=None):
            pass

        def push_pcm(self, pcm):
            if not self.should_run or self.sink is None:
                return
            samples = (np.frombuffer(pcm[:len(pcm) // 2 * 2], dtype=np.int16).astype(np.float32) / 32768.0).reshape(-1, 1)
            with self.lock:
                self.pending = np.concatenate((self.pending, samples))
                frames = []
                while len(self.pending) >= self.samples_per_frame:
                    frames.append(self.pending[:self.samples_per_frame])
                    self.pending = self.pending[self.samples_per_frame:]
            for f in frames:
                if self.sink.can_receive(from_source=self):
                    self.sink.handle_frame(self.codec.encode(f), self)
                    BRIDGE.frames_in += 1

    class BrowserSink(LocalSink):
        """In place of LineSink: whatever would be played goes to the browsers listening."""
        MAX_FRAMES = 6

        def __init__(self, preferred_device=None, autodigest=True, low_latency=False, **_):
            self.preferred_device = preferred_device
            self.autodigest, self.low_latency = autodigest, low_latency
            self.autostart_min, self.buffer_max_height = 1, self.MAX_FRAMES - 3
            self.streaming, self.should_run = False, False
            self.samplerate, self.channels = SAMPLERATE, 1
            self._hw_frame_time = None

        def start(self):
            self.should_run = True

        def stop(self):
            self.should_run = False

        def wait_for_frames(self):
            pass

        def enable_low_latency(self):
            self.low_latency = True

        # A sound card takes sound only as fast as it plays it, and some senders (Partyline's playout) push as fast as
        # they are let. So this sink keeps a clock: it takes frames while it is less than AHEAD_S ahead of real time.
        AHEAD_S = 0.15

        def _ahead(self):
            return getattr(self, "_play_until", 0.0) - time.monotonic()

        def can_receive(self, from_source=None):
            return self._ahead() < self.AHEAD_S

        def handle_frame(self, frame, source=None):
            try:
                if hasattr(frame, "astype"):
                    mono = frame if frame.ndim == 1 else frame.mean(axis=1)
                    pcm = (np.clip(mono, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()
                else:
                    pcm = bytes(frame)
                now = time.monotonic()
                self._play_until = max(getattr(self, "_play_until", 0.0), now) + len(pcm) / 2 / SAMPLERATE
                BRIDGE.frames_out += 1
                BRIDGE.listeners.send(pcm)
                ahead = self._play_until - now
                if ahead > 2 * self.AHEAD_S:                     # a sender that does not ask first: hold it back
                    time.sleep(ahead - self.AHEAD_S)
            except Exception:
                pass

    return BrowserSource, BrowserSink


_installed = None


def install():
    """Point LXST's Telephony at the browser stand-ins (once). Returns True when done now or before."""
    global _installed
    if _installed:
        return True
    import LXST.Primitives.Telephony as T
    source, sink = make_classes()
    _installed = (T.LineSource, T.LineSink)
    T.LineSource, T.LineSink = source, sink
    return True
