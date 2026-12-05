"""
aula_music — make the AULA F75 lighting follow the music playing on this computer.

How it works (reverse-engineered from the vendor driver's "Music" page, CMusicDlg):
  * the keyboard goes to LED mode 21 (custom / self-define);
  * the PC records what's playing (here: the PulseAudio/PipeWire monitor of the
    default output, via `parec`), finds the beat and the level of each frequency band,
    and draws an effect;
  * every frame is streamed with dongle command 0x88 ("SetRealData"). It is live data:
    not stored in the keyboard's flash, and the keyboard sends no reply.
      flag 2, data [R,G,B]                    -> whole board one colour ([0,0,0] = dark)
      flag 1, data [R,G,B,n,k1..kn][R,G,B,n,..] -> a full frame; keys not listed go dark.
                                                 One message per frame, at most 200 bytes.
    Key numbers are the same slots as the key map (PHYS in aula_f75.py).

Desktop only: it refuses to start, and stops, while Steam Deck Game Mode is running.
Standard library only. CPU use is small, and drops further when nothing is playing.
"""
import array
import colorsys
import math
import os
import random
import shutil
import subprocess
import threading
import time

import aula_f75 as A

CMD_REAL = 0x88
FLAG_KEYS, FLAG_ALL = 1, 2
MAX_MSG = 200

RATE = 11025          # Hz; enough for the beat and a 16-band spectrum
WIN = 512             # samples analysed per frame (~46 ms)
NBANDS = 16

EFFECTS = {
    "pulse":  ("Beat pulse",    "The whole keyboard flashes on every beat"),
    "bars":   ("Spectrum bars", "Bass on the left, treble on the right"),
    "ripple": ("Beat ripples",  "Rings of light spread out on each beat"),
    "glow":   ("Mood glow",     "Colour and brightness follow the sound"),
}
PER_KEY = {"bars", "ripple"}

# ------------------------------------------------------------------ key positions
# Same geometry as app/web/src/lib/layout.js (75% layout, key units): (name, width) per row.
_ROWS = [
    (0.0, [("esc", 1), 0.5, ("f1", 1), ("f2", 1), ("f3", 1), ("f4", 1), 0.5, ("f5", 1), ("f6", 1), ("f7", 1),
           ("f8", 1), 0.5, ("f9", 1), ("f10", 1), ("f11", 1), ("f12", 1)]),
    (1.25, [("grave", 1)] + [(c, 1) for c in "1234567890"] + [("minus", 1), ("equal", 1), ("backspace", 2),
                                                              ("delete", 1)]),
    (2.25, [("tab", 1.5)] + [(c, 1) for c in "qwertyuiop"] + [("lbracket", 1), ("rbracket", 1),
                                                              ("backslash", 1.5), ("pgup", 1)]),
    (3.25, [("capslock", 1.75)] + [(c, 1) for c in "asdfghjkl"] + [("semicolon", 1), ("quote", 1),
                                                                   ("enter", 2.25), ("pgdn", 1)]),
    (4.25, [("lshift", 2.25)] + [(c, 1) for c in "zxcvbnm"] + [("comma", 1), ("period", 1), ("slash", 1),
                                                               ("rshift", 1.75), ("up", 1), ("end", 1)]),
    (5.25, [("lctrl", 1.25), ("lwin", 1.25), ("lalt", 1.25), ("space", 6.25), ("fn", 1.25), ("rctrl", 1.25),
            0.5, ("left", 1), ("down", 1), ("right", 1)]),
]


def key_positions():
    """{slot: (x, y, row)} with x, y in 0..1 (key centres) and row 0 (F-row) .. 5 (bottom)."""
    pos = {}
    for row, (y, items) in enumerate(_ROWS):
        x = 0.0
        for it in items:
            if isinstance(it, float):
                x += it
                continue
            name, w = it
            if name in A.PHYS:
                pos[A.PHYS[name]] = ((x + w / 2) / 16.0, (y + 0.5) / 6.25, row)
            x += w
    return pos


SLOT_NAME = {v: k for k, v in A.PHYS.items()}


# ------------------------------------------------------------------ desktop / Game Mode
def game_mode_running():
    """True while Steam Deck Game Mode (gamescope-session) is active."""
    if not shutil.which("systemctl"):
        return False
    r = subprocess.run(["systemctl", "--user", "-q", "is-active", "gamescope-session.service",
                        "gamescope-session.target"], capture_output=True)
    return r.returncode == 0


def default_sink():
    if not shutil.which("pactl"):
        return None
    r = subprocess.run(["pactl", "get-default-sink"], capture_output=True, text=True)
    return r.stdout.strip() or None


# ------------------------------------------------------------------ analysis
class Analyzer:
    """Band levels (auto-gained, 0..1), loudness, beat detection and a BPM estimate."""

    def __init__(self):
        lo, hi = 45.0, 5000.0
        self.freqs = [lo * (hi / lo) ** (i / (NBANDS - 1)) for i in range(NBANDS)]
        self.coefs = [2 * math.cos(2 * math.pi * round(f * WIN / RATE) / WIN) for f in self.freqs]
        self.hann = [0.5 - 0.5 * math.cos(2 * math.pi * i / (WIN - 1)) for i in range(WIN)]
        self.peak = [1e-4] * NBANDS
        self.loud_peak = 1e-3
        self.bass_avg = 0.0
        self.bass_var = 0.0
        self.last_beat = 0.0
        self.beats = []
        self.bpm = 0.0
        self.sensitivity = 5

    def feed(self, s, now):
        """s: WIN floats in -1..1. Returns dict(level, bands, beat, bpm)."""
        w = [a * b for a, b in zip(s, self.hann)]
        raw = []
        for c in self.coefs:                       # Goertzel per band
            s1 = s2 = 0.0
            for x in w:
                s0 = x + c * s1 - s2
                s2 = s1
                s1 = s0
            raw.append(math.sqrt(max(0.0, s1 * s1 + s2 * s2 - c * s1 * s2)))
        bands = []
        for i, v in enumerate(raw):                # per-band auto gain with slow release
            self.peak[i] = max(v, self.peak[i] * 0.997, 1e-4)
            bands.append(min(1.0, v / self.peak[i]) ** 1.4)
        rms = math.sqrt(sum(x * x for x in s) / len(s))
        self.loud_peak = max(rms, self.loud_peak * 0.999, 1e-3)
        level = min(1.0, rms / self.loud_peak)

        # beat: bass energy jumps above its recent average (sensitivity 0..10 lowers the bar)
        bass = raw[0] + raw[1] + raw[2] + raw[3]
        k = 2.4 - 0.18 * self.sensitivity
        std = math.sqrt(max(self.bass_var, 1e-12))
        beat = (bass > self.bass_avg + k * std and bass > self.bass_avg * 1.15
                and now - self.last_beat > 0.27 and rms > 0.003)
        a = 0.06
        d = bass - self.bass_avg
        self.bass_avg += a * d
        self.bass_var = (1 - a) * (self.bass_var + a * d * d)
        if beat:
            self._beat(now)
        if now - self.last_beat > 4:
            self.bpm = 0.0
        return {"level": level, "bands": bands, "beat": beat, "bpm": self.bpm, "rms": rms}

    def _beat(self, now):
        self.last_beat = now
        self.beats = [t for t in self.beats if now - t < 10] + [now]
        iv = sorted(b - a for a, b in zip(self.beats, self.beats[1:]) if 0.25 < b - a < 2.0)
        if len(iv) < 3:
            return
        bpm = 60.0 / iv[len(iv) // 2]
        while bpm < 75:
            bpm *= 2
        while bpm > 180:
            bpm /= 2
        self.bpm = bpm if not self.bpm or abs(bpm - self.bpm) > 12 else self.bpm * 0.8 + bpm * 0.2


# ------------------------------------------------------------------ effects
def _hex(c):
    return "%02x%02x%02x" % tuple(c)


def _rgb(hexstr):
    return tuple(int(hexstr[i:i + 2], 16) for i in (0, 2, 4))


class Renderer:
    """Draws one frame from the analysis. Returns ("all", rgb) or ("keys", {slot: rgb})."""

    def __init__(self):
        self.pos = key_positions()
        self.env = 0.0
        self.hue = random.random()
        self.bars = [0.0] * NBANDS
        self.glow = 0.0
        self.ghue = 0.0
        self.rings = []

    def frame(self, fx, a, cfg, dt):
        smooth = cfg["smooth"] / 10.0                         # 0 snappy .. 1 smooth
        bright = cfg["brightness"] / 9.0
        fixed = _rgb(cfg["color"]) if cfg.get("color") else None
        if a["beat"]:
            self.hue = (self.hue + 0.13 + random.random() * 0.06) % 1.0

        def col(h, v):
            if fixed:
                return tuple(int(c * v * bright) for c in fixed)
            return tuple(int(c * 255 * v * bright) for c in colorsys.hsv_to_rgb(h % 1.0, 1, 1))

        if fx == "pulse":
            self.env = 1.0 if a["beat"] else self.env * (0.70 + 0.25 * smooth) ** (dt * 30)
            return "all", col(self.hue, max(self.env, 0.12 * a["level"]))

        if fx == "glow":
            b = a["bands"]
            cen = sum(i * v for i, v in enumerate(b)) / max(1e-6, sum(b)) / (NBANDS - 1)
            k = 1 - (0.75 + 0.22 * smooth) ** (dt * 30)
            self.glow += (a["level"] - self.glow) * k
            self.ghue += ((0.0 + 0.7 * cen) - self.ghue) * k * 0.5
            return "all", col(self.ghue, 0.08 + 0.92 * self.glow)

        if fx == "bars":
            rel = (0.80 + 0.17 * smooth) ** (dt * 30)
            for i, v in enumerate(a["bands"]):
                self.bars[i] = v if v > self.bars[i] else self.bars[i] * rel
            out = {}
            for slot, (x, y, row) in self.pos.items():
                band = min(NBANDS - 1, int(x * NBANDS))
                h = self.bars[band] * a["level"] ** 0.3
                height = (5 - row + 0.5) / 6.0                 # bottom row lights first
                if h >= height:
                    out[slot] = col(x * 0.8 if not fixed else 0, 0.35 + 0.65 * min(1, h))
            return "keys", out

        if fx == "ripple":
            if a["beat"]:
                cx, cy = (0.5, 0.55) if random.random() < 0.5 else (random.random(), random.random())
                self.rings.append([cx, cy, 0.0, self.hue])
                self.rings = self.rings[-6:]
            speed = 1.6 - 0.8 * smooth
            out = {}
            for r in self.rings:
                r[2] += dt * speed
            self.rings = [r for r in self.rings if r[2] < 1.4]
            for slot, (x, y, row) in self.pos.items():
                best, hue = 0.0, 0.0
                for cx, cy, rad, h in self.rings:
                    d = math.hypot(x - cx, (y - cy) * 0.4)
                    v = max(0.0, 1 - abs(d - rad) / 0.09) * (1 - rad / 1.4)
                    if v > best:
                        best, hue = v, h
                v = max(best, 0.10 * a["level"])
                if v > 0.04:
                    out[slot] = col(hue if best else self.hue, v)
            return "keys", out
        raise ValueError(f"unknown effect {fx!r}")


def pack_keys(colors):
    """{slot: rgb} -> one flag-1 message (<= 200 bytes), merging similar colours if needed."""
    lit = {k: c for k, c in colors.items() if sum(c) > 12}
    for step in (16, 32, 64, 128):
        groups = {}
        for k, c in lit.items():
            q = tuple(min(255, int(round(v / step) * step)) for v in c)
            groups.setdefault(q, []).append(k)
        if 4 * len(groups) + len(lit) <= MAX_MSG:
            break
    msg = bytearray()
    for c, keys in groups.items():
        msg += bytes([c[0], c[1], c[2], len(keys)] + keys)
    return bytes(msg[:MAX_MSG])


# ------------------------------------------------------------------ the engine
class MusicSync:
    """Runs capture -> analysis -> effect -> keyboard in a background thread.

    run(fn) must call fn(dev) with exclusive access to the keyboard (the app passes its
    with_device; the command line passes a plain call).
    """

    DEFAULTS = {"effect": "pulse", "sensitivity": 5, "smooth": 5, "brightness": 9, "color": None}

    def __init__(self, run):
        self.run = run
        self.cfg = dict(self.DEFAULTS)
        self.thread = None
        self.stop_evt = threading.Event()
        self.proc = None
        self.prev_mode = None
        self.error = ""
        self.stats = {"bpm": 0.0, "level": 0.0, "beat": 0.0, "frame": None, "silent": True, "fps": 0.0}
        self._lock = threading.Lock()

    # -- public
    @property
    def running(self):
        return bool(self.thread and self.thread.is_alive())

    def configure(self, **kw):
        for k, v in kw.items():
            if k == "effect":
                if v not in EFFECTS:
                    raise ValueError(f"unknown effect {v!r}")
                self.cfg[k] = v
            elif k in ("sensitivity", "smooth"):
                self.cfg[k] = max(0, min(10, int(v)))
            elif k == "brightness":
                self.cfg[k] = max(1, min(9, int(v)))
            elif k == "color":
                v = (v or "").lstrip("#").lower()
                if v and (len(v) != 6 or any(ch not in "0123456789abcdef" for ch in v)):
                    raise ValueError("color must be rrggbb")
                self.cfg[k] = v or None

    def start(self, **kw):
        with self._lock:
            self.configure(**kw)
            if self.running:
                return
            if game_mode_running():
                raise A.DeviceError("Music sync only runs in Desktop Mode (Game Mode is running).")
            if not shutil.which("parec"):
                raise A.DeviceError("Music sync needs `parec` (PulseAudio or PipeWire-Pulse) to hear the sound.")
            dev_kind = self.run(lambda d: d.kind)
            if dev_kind != A.Dongle.kind:
                raise A.DeviceError("Music sync works over the 2.4 GHz receiver for now (not the USB cable).")

            def enter(d):
                led = bytearray(d.get_led())
                A.check_led(led)
                self.prev_mode = led[0x0A] if led[0x0A] != A.CUSTOM else (self.prev_mode or 1)
                led[0x0A] = A.CUSTOM
                d.set_led(bytes(led))
            self.run(enter)
            self.error = ""
            self.stop_evt.clear()
            self.thread = threading.Thread(target=self._loop, name="aula-music", daemon=True)
            self.thread.start()

    def stop(self, restore=True):
        with self._lock:
            self.stop_evt.set()
            t = self.thread
            if t and t is not threading.current_thread():
                t.join(3)
            self._close_capture()
            self.thread = None
            if restore and self.prev_mode is not None:
                prev, self.prev_mode = self.prev_mode, None

                def leave(d):
                    led = bytearray(d.get_led())
                    A.check_led(led)
                    if led[0x0A] == A.CUSTOM:
                        led[0x0A] = prev
                        d.set_led(bytes(led))
                try:
                    self.run(leave)
                except Exception as e:  # keyboard asleep / unplugged: it keeps the custom mode
                    self.error = f"Couldn't restore the previous lighting: {e}"
            self.stats.update(frame=None, bpm=0.0, level=0.0, silent=True)

    def status(self):
        st = dict(self.stats)
        fr = st.pop("frame")
        if fr and fr[0] == "all":
            st["frame"] = {"all": _hex(fr[1])}
        elif fr:
            st["frame"] = {"keys": {SLOT_NAME[k]: _hex(c) for k, c in fr[1].items() if k in SLOT_NAME}}
        else:
            st["frame"] = None
        return dict(st, running=self.running, error=self.error, settings=dict(self.cfg),
                    effects=[{"id": k, "name": v[0], "hint": v[1]} for k, v in EFFECTS.items()])

    # -- internals
    def _open_capture(self):
        self._close_capture()
        self.sink = default_sink()
        self.proc = subprocess.Popen(
            ["parec", "--raw", "--format=s16le", f"--rate={RATE}", "--channels=1", "--latency-msec=30",
             "--device=@DEFAULT_MONITOR@", "--client-name=AULA F75 music sync",
             "--stream-name=Keyboard lighting"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)

    def _close_capture(self):
        p, self.proc = self.proc, None
        if p:
            p.terminate()
            try:
                p.wait(2)
            except subprocess.TimeoutExpired:
                p.kill()

    def _send(self, kind, data):
        def go(d):
            with A.device_lock():
                if kind == "all":
                    msg, flag = bytes(data), FLAG_ALL
                else:
                    msg, flag = pack_keys(data), FLAG_KEYS
                    if not msg:
                        msg, flag = b"\0\0\0", FLAG_ALL
                n = (len(msg) + 13) // 14
                for i in range(n):
                    c = msg[i * 14:(i + 1) * 14]
                    os.write(d.fd, d._pkt(CMD_REAL, n, i, (flag << 4) | len(c), c))
                d._drain()
        self.run(go)

    def _loop(self):
        an, rd = Analyzer(), Renderer()
        buf = array.array("h", bytes(2 * WIN))
        last_check = time.time()
        quiet_since = None
        last_frame, sent_dark = 0.0, False
        frames, fps_t0 = 0, time.time()
        try:
            self._open_capture()
            fd = self.proc.stdout.fileno()
            while not self.stop_evt.is_set():
                fx = self.cfg["effect"]
                fps = 24 if fx in PER_KEY else 30
                hop = RATE // fps
                data = b""
                while len(data) < 2 * hop:
                    chunk = os.read(fd, 2 * hop - len(data))
                    if not chunk:
                        raise A.DeviceError("The sound recorder stopped (parec exited).")
                    data += chunk
                new = array.array("h")
                new.frombytes(data)
                buf = buf[len(new):] + new if len(new) < WIN else new[-WIN:]
                now = time.time()

                if now - last_check > 8:               # Game Mode / output-device checks, cheap and rare
                    last_check = now
                    if game_mode_running():
                        self.error = "Stopped: Game Mode started."
                        break
                    if default_sink() != self.sink:   # you switched speakers/headphones: follow it
                        self._open_capture()
                        fd = self.proc.stdout.fileno()
                        continue

                peak = max(abs(min(new)), abs(max(new)))
                if peak < 40:                          # silence: go dark once, then just listen
                    quiet_since = quiet_since or now
                    if now - quiet_since > 1.5:
                        if not sent_dark:
                            self._send("all", (0, 0, 0))
                            sent_dark = True
                        self.stats.update(silent=True, level=0.0, frame=None,
                                          bpm=0.0 if now - an.last_beat > 4 else an.bpm)
                        continue
                else:
                    quiet_since, sent_dark = None, False

                an.sensitivity = self.cfg["sensitivity"]
                a = an.feed([x / 32768.0 for x in buf], now)
                dt = min(0.1, now - last_frame) if last_frame else 1 / fps
                last_frame = now
                frame = rd.frame(fx, a, self.cfg, dt)
                self._send(*frame)
                frames += 1
                if now - fps_t0 >= 2:
                    self.stats["fps"] = frames / (now - fps_t0)
                    frames, fps_t0 = 0, now
                self.stats.update(bpm=round(a["bpm"]), level=round(a["level"], 3), silent=False, frame=frame)
                if a["beat"]:
                    self.stats["beat"] = now
        except (A.DeviceError, OSError) as e:
            self.error = str(e)
        finally:
            self._close_capture()
            if self.stop_evt.is_set() is False:
                threading.Thread(target=self.stop, daemon=True).start()   # ended on its own: restore lighting


# ------------------------------------------------------------------ command line
def cli(dev, a):
    import signal
    sync = MusicSync(lambda fn: fn(dev))
    try:
        sync.start(effect=a.effect, sensitivity=a.sensitivity, smooth=a.smooth,
                   brightness=a.brightness, color=a.color)
    except A.DeviceError as e:
        raise SystemExit(str(e))
    print(f"Music sync: {EFFECTS[a.effect][0]}. Play something; press Ctrl+C to stop.")
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    try:
        while sync.running and not stop.is_set():
            st = sync.status()
            bpm = f"{st['bpm']:3d} BPM" if st["bpm"] else "  - BPM"
            meter = "#" * int(st["level"] * 20)
            print(f"\r{bpm}  {meter:<20}  {'(silence)' if st['silent'] else '         '}", end="", flush=True)
            stop.wait(0.25)
    except KeyboardInterrupt:
        pass
    print()
    err = sync.error
    sync.stop()
    if err:
        print(err)
    print("Stopped; previous lighting restored." if not sync.error else sync.error)
