#!/usr/bin/env python3
"""USB-mic audio-reactive spectrum visualizer for Raspberry Pi.

Standalone appliance, deployed alongside (not integrated with) `bars` --
see /opt/bars/bars.py on this same Pi for the sibling project. The
framebuffer-write and console-mode handling below is intentionally a
copy of bars.py's approach, not a shared import, since each app is
deployed as its own self-contained directory under /opt: the same
vc4-fkms-v3d / no-flip() / headless-SDL / evdev-keyboard constraints
documented in bars/README.md ("Why it's built this way") apply here
too, since it's the same Pi 3B+ + Bookworm + composite-video setup.
"""
import configparser
import fcntl
import mmap
import os
import re
import select
import selectors
import signal
import socket
import struct
import subprocess
import sys
import time
from colorsys import hsv_to_rgb
from pathlib import Path

import evdev
import numpy as np
from evdev import ecodes

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")

import pygame  # noqa: E402  (must come after SDL env vars are set)

import vizlooks  # noqa: E402

VERSION = "1.19"

BASE_DIR = Path(__file__).resolve().parent
SETTINGS_PATH = BASE_DIR / "settings.ini"
FONT_PATH = BASE_DIR / "VCR_OSD_MONO_1.001.ttf"
SPLASH_PATH = BASE_DIR / "splash.png"  # optional -- see show_splash()
SPLASH_SECONDS = 5.0
LOGO_PATH = BASE_DIR / "metalshop-logo.png"  # ABOUT screen -- see draw_about_screen()
SPLASH_Y_OFFSET = 40  # pixels to shift the splash image up from dead-center
SPLASH_VERSION_FONT_SIZE = 22  # matches CHANNEL 38/JOAN JETT's info-HUD text size
SPLASH_VERSION_GAP = 20  # pixels between the bottom of the splash image and the version text

FRAME_W, FRAME_H = 720, 480
SAMPLE_RATE = 44100
CHUNK = 1024  # ~23ms/frame at 44.1kHz
TARGET_FPS = 30  # NTSC is 29.97fps -- no point rendering faster than that

# Fixed band layout (2026-08-31), replacing the old log-spaced
# low_freq/high_freq/num_bars auto-computation -- these are the exact
# center frequencies requested, not derived. format_freq_label() below
# already renders these correctly as-is (125, 250, 500, 750, 1K, 1K5,
# 2K, 4K, 8K), no label-formatting change needed.
BAND_CENTERS_HZ = (125, 250, 500, 750, 1000, 1500, 2000, 4000, 8000)

BLACK = (0, 0, 0)
WHITE = (255, 255, 255)
ORANGE = (0xFF, 0xA5, 0x00)
TITLE_PREFIX = "SPECTRUM ANALYZER"

# Left/Right-cyclable display skins (2026-09-11) -- see VizApp._rebuild_look_colors()
# for what each one actually draws. Order here is the Left/Right cycle order.
LOOKS = ("hard", "gradient", "color_off", "grey_off", "organ-12", "headlights", "organ-17", "marantz",
         "vu-peak", "spectrum-pro", "scope", "lissajous", "ripple", "spirograph", "mandala", "kaleidoscope",
         "fractal")
# Instrument looks (2026-11-22), drawn entirely in code -- see vizlooks.py.
INSTRUMENT_LOOKS = {
    "spectrum-pro": vizlooks.SpectrumPro,
    "scope": vizlooks.Scope,
    "lissajous": vizlooks.Lissajous,
    "ripple": vizlooks.Ripple,
    "spirograph": vizlooks.Spirograph,
    "mandala": vizlooks.Mandala,
    "kaleidoscope": vizlooks.Kaleidoscope,
    "fractal": vizlooks.Fractal,
}
OFF_GREY = (51, 51, 51)  # flat 20%-grey, used as the "off" segment color for 3 of the 4 looks
HARD_GREEN = (0, 200, 0)
HARD_YELLOW = (230, 200, 0)
HARD_RED = (210, 30, 30)

# Lamp-show looks -- full-frame artwork layers ("lamps"), each driven by one
# frequency group and flashed on its beats (see LampShow), added together on
# black (plus an optional always-on background) like overlapping lights. Band
# groups split BAND_CENTERS_HZ by center frequency: each lamp takes every
# band below its Hz limit not already claimed by an earlier lamp. Optional
# per-show keys: "warm"/"cool" override LAMP_WARM/LAMP_COOL, "hold" switches
# the lamps to triggered flashes (see LampShow.render()), "warm_dim" tints
# a dimming lamp toward orange/red like a cooling filament (LAMP_WARM_DIM),
# and "underscan" shrinks all the show's art around the frame center.
#   organ-12 (2026-10-14): a 1970s Radio Shack-style color organ.
#     Bass (125/250) -> red, mids (500-2K) -> green, treble (4K/8K) -> blue.
#     V2 art (2026-10-15): photographed lamps behind diamond-pattern glass,
#     rendered on black like organ-17, with held flashes + warm glow-out
#     at a pace halfway between V1's quick flashes and organ-17's.
#   headlights (2026-10-14): a 4x4 grid of sealed-beam headlights, always shown
#     dark (background), each of four patterns lighting its own 4 of the 16.
#     Bass (125/250) -> diagonal, low mids (500/750) -> anti-diagonal, high
#     mids (1K-2K) -> left/right pairs, treble (4K/8K) -> top/bottom pairs.
#     Triggered flashes held at full with a slow warm glow-out, since lamps
#     that just followed the beat read as flicker and rarely hit full. Lamp
#     art is the FLARE renders (lens flare haze across the whole frame,
#     rendered on black), so like ORGAN-12 every lamp is a full-frame add.
#   organ-17 (2026-10-14): a 17-lamp color organ behind diamond-pattern glass,
#     four colors rendered on black and added together. Same band split as
#     headlights: bass -> red (5 lamps), low mids -> orange, high mids ->
#     green, treble -> blue (4 each). Same held flashes + warm glow-out as
#     headlights -- ORGAN-12's quick flashes read as flicker here.
LAMP_SHOWS = {
    "organ-12": {
        "dir": "organ12",
        "lamps": (  # (artwork file, Hz limit for this lamp's band group)
            ("ORGAN-12-Red.png", 400),
            ("ORGAN-12-Green.png", 3000),
            ("ORGAN-12-Blue.png", float("inf")),
        ),
        # Same held incandescent timing as organ-17 (2026-10-22: the
        # halfway-quicker 0.8/0.25/hold 4 still read as a bit flickery).
        "warm": 0.6,
        "cool": 0.15,
        "hold": 8,
        "warm_dim": True,
    },
    "headlights": {
        "dir": "headlights",
        "background": "BACKGROUND.png",
        "lamps": (
            ("PATTERN1.png", 400),
            ("PATTERN2.png", 900),
            ("PATTERN3.png", 3000),
            ("PATTERN4.png", float("inf")),
        ),
        "warm": 0.6,
        "cool": 0.15,
        "hold": 8,
        "warm_dim": True,
        "underscan": 0.95,
    },
    "organ-17": {
        "dir": "organ17",
        "lamps": (
            ("ORGAN-17-Red.png", 400),
            ("ORGAN-17-Orange.png", 900),
            ("ORGAN-17-Green.png", 3000),
            ("ORGAN-17-Blue.png", float("inf")),
        ),
        "warm": 0.6,
        "cool": 0.15,
        "hold": 8,
        "warm_dim": True,
    },
}
# Beat response (2026-10-14): a lamp lights on how far its group jumps above
# its own recent average, measured in that group's own recent standard
# deviations -- not on raw level. With music playing, raw level (post
# auto-gain, on a dB scale) sits near the top constantly and barely moves:
# recorded on P1, the treble group's whole swing was a std of ~0.02 out of
# 0..1, so neither raw level nor a fixed-size jump threshold ever let the
# lamps go dark. Tuned offline against ~28s of recorded music: each lamp is
# fully dark ~25% of the time and hits full ~2x/sec.
LAMP_BASELINE_BLEND = 0.05  # per-frame blend of the running mean/variance (~1s memory at ~24fps)
LAMP_MIN_STD = 0.01  # floor on the deviation, so silence/steady hum can't read as beats
LAMP_BEAT_ON = 0.9  # deviations above average where a lamp starts to light...
LAMP_BEAT_FULL = 1.5  # ...and where it's at full brightness
# Incandescent-style lag: filaments flash on instantly and glow out over a few frames.
LAMP_WARM = 1.0  # per-frame blend toward a brighter target
LAMP_COOL = 0.35  # per-frame blend toward a dimmer target
LAMP_HOLD_TRIGGER = 1.2  # "hold" shows: deviations above average that fire a flash
LAMP_HOLD_REARM = 0.15  # "hold" shows: brightness a lamp must cool below before firing again
LAMP_STEPS = 24  # brightness levels per lamp, each cached as a pre-dimmed copy (~1.4MB full-frame)
# Per-channel exponents on brightness for "warm_dim" shows: red dims linearly,
# green and blue faster, so a half-lit lamp reads orange and a nearly-out one
# deep red, while full brightness is untouched.
LAMP_WARM_DIM = (1.0, 1.6, 2.6)

# Needle-meter looks (see VUMeter) -- a fixed scale, one needle rotating
# about a pivot hidden under a black bezel layer, all from the user's PSD
# layers exported 1:1 at 720x480.
#   marantz (2026-10-23): a Marantz receiver's VU meter. Needle art is the
#     vertical (0 degree) needle; "pivot" is the bottom of its line, under
#     the bezel. "marks" maps printed dB marks to needle angles (degrees
#     clockwise from vertical), measured off the art -- the scale's ticks
#     aren't exactly radial to the pivot, so these are where the needle
#     crosses each tick's middle. "rest"/"pin" are the stop pins: rest just
#     left of -20 (silence), pin just past +6.
#   vu-peak (2026-10-23): a green/red L-LEVEL VU meter (-20..+3) with a PEAK
#     lamp. Optional "peak" art (full-frame, glow included) is drawn over the
#     bezel whenever the needle is in the red (0 VU and up), held for
#     VU_PEAK_HOLD after it drops back so a short kick still reads as a flash.
VU_METERS = {
    "marantz": {
        "dir": "marantz",
        "scale": "SCALE.png",
        "needle": "NEEDLE.png",
        "bezel": "BEZEL.png",
        "pivot": (364, 458),
        "hidden_radius": 100,  # needle this close to the pivot is always under the bezel (top edge y=350)
        "marks": ((-20, -43.5), (-10, -33.0), (-7, -24.0), (-5, -15.25), (-3, -1.25),
                  (-1, 10.75), (0, 15.75), (1, 21.75), (2, 28.25), (6, 43.6)),
        "rest": -47.5,
        "pin": 46.5,
    },
    "vu-peak": {
        "dir": "vupeak",
        "scale": "SCALE.png",
        "needle": "NEEDLE.png",
        "bezel": "BEZEL.png",
        "peak": "PEAK.png",
        "pivot": (355.5, 464),  # 5px needle, so its center line falls mid-pixel
        "hidden_radius": 120,  # bezel top edge y=337
        "marks": ((-20, -36.6), (-10, -25.35), (-7, -17.75), (-5, -10.1), (-3, -2.35), (-2, 3.45),
                  (-1, 9.25), (0, 16.1), (1, 24.65), (2, 32.85), (3, 40.75)),
        "rest": -39.5,
        "pin": 43.5,
    },
}
# The needle reads the analyzer's mid-band level (see SpectrumAnalyzer.update)
# relative to VU_ZERO_DB, and moves like a real meter movement: a damped
# spring driven by linear signal amplitude (0 VU = deflection 1.0), so it
# rises in ~0.3s, overshoots a touch and bounces with the beat instead of
# tracking every 23ms chunk.
# Tuned on P1 (2026-10-23) against music through PRODUCTION's amp: only the
# 250Hz-1K5 bands, untilted -- they sat ~20dB above the silent room, while
# the fans' 2K/4K hum (which treble_boost lifts) left only ~6dB of swing.
# Fixed reference rather than auto-gain: at normal volume the auto-gain sits
# parked at noise_gate_db, so it only steps in (pulling the needle back) once
# the music is loud enough to move it.
VU_LOW_HZ, VU_HIGH_HZ = 200, 1700  # band centers inside this range drive the needle
VU_ZERO_DB = -33.0  # mid-band level (dBFS, pre-gain) that reads 0 VU -- P1's normal listening level
VU_GATE_DB = -20.0  # VU reading power-subtracted as room noise, so silence rests on the pin
VU_NATURAL_HZ = 3.2  # spring stiffness -- higher swings faster
VU_DAMPING = 0.65  # damping ratio -- below 1 overshoots (a real VU is ~0.8)
VU_SUBSTEP = 0.004  # physics step, seconds
# Motion blur (2026-10-23): white light added over the wedge the needle swept
# through in the last VU_SMEAR_FRAMES frames, strongest right behind the
# needle and fading to nothing -- a continuous smear, interpolated between
# frame positions (faded needle copies at whole-frame angles read as a fan
# of separate lines on fast swings). Nothing when the needle is still.
VU_SMEAR_FRAMES = 3
VU_SMEAR_OPACITY = 0.5  # right behind the needle
VU_PEAK_HOLD = 0.2  # seconds a PEAK lamp stays lit after the needle leaves the red

POWER_OPTIONS = ["NO", "YES", "RESTART"]
MOUSE_MOVE_THRESHOLD = 12  # cumulative REL_X/REL_Y units before it counts as one direction press

# See menu.py -- Home exits with this so menu.py's launch_app() knows to
# hand off to Health Monitor instead of redrawing its own app list.
EXIT_GOTO_HOME = 42

KDSETMODE = 0x4B3A
KD_TEXT = 0x00
KD_GRAPHICS = 0x01
FBIO_WAITFORVSYNC = 0x40044620  # _IOW('F', 0x20, __u32)

ATTACK = 0.6   # blend factor toward a rising target (fast rise)
DECAY = 0.08   # blend factor toward a falling target (slower fall, less flicker)


def load_settings():
    parser = configparser.ConfigParser()
    parser["vizmic"] = {
        "device": "default",
        "sensitivity": "30",
        "low_freq": "50",
        "high_freq": "12000",
        "treble_boost": "12",
        "underscan_scale": "0.8",
        "bar_height_scale": "1.0",
        "bar_gap": "14",
        "led_height": "10",
        "led_gap": "4",
        "min_rungs": "1",
        "noise_gate_db": "-20",
        "bass_cut_db": "16",
        "squelch_db": "10",
        "gain_bias": "0.0",
        "band_offsets": "0,0,0,0,0,0,0,0,0",
        "look": LOOKS[0],
        "auto_level": "on",
        "silence_db": "-56.5",
        "auto_span_db": "30",
        "room_noise": "",
    }
    parser.read(SETTINGS_PATH)
    section = parser["vizmic"]
    band_offsets = [float(x) for x in section.get("band_offsets").split(",")]
    if len(band_offsets) != len(BAND_CENTERS_HZ):
        print(
            f"band_offsets has {len(band_offsets)} values, expected {len(BAND_CENTERS_HZ)} "
            "-- ignoring, using 0 for all bands.",
            file=sys.stderr,
        )
        band_offsets = [0.0] * len(BAND_CENTERS_HZ)
    room_noise = [float(x) for x in section.get("room_noise").split(",") if x.strip()]
    if len(room_noise) != len(BAND_CENTERS_HZ):
        room_noise = None  # not learned yet (or the band layout changed) -- see SpectrumAnalyzer
    look = section.get("look")
    if look not in LOOKS:
        print(f"Unknown look '{look}' in settings.ini -- falling back to '{LOOKS[0]}'.", file=sys.stderr)
        look = LOOKS[0]
    return {
        "device": section.get("device"),
        "look": look,
        "gain_bias": section.getfloat("gain_bias"),
        "sensitivity": section.getfloat("sensitivity"),
        "underscan_scale": section.getfloat("underscan_scale"),
        "bar_height_scale": section.getfloat("bar_height_scale"),
        "min_rungs": section.getint("min_rungs"),
        "noise_gate_db": section.getfloat("noise_gate_db"),
        "low_freq": section.getfloat("low_freq"),
        "high_freq": section.getfloat("high_freq"),
        "treble_boost": section.getfloat("treble_boost"),
        "bass_cut_db": section.getfloat("bass_cut_db"),
        "squelch_db": section.getfloat("squelch_db"),
        "band_offsets": band_offsets,
        "auto_level": section.getboolean("auto_level"),
        "silence_db": section.getfloat("silence_db"),
        "auto_span_db": section.getfloat("auto_span_db"),
        "room_noise": room_noise,
        "bar_gap": section.getint("bar_gap"),
        "led_height": section.getint("led_height"),
        "led_gap": section.getint("led_gap"),
    }


def save_setting(section, key, value):
    # Deliberately doesn't use configparser's own .write() -- it discards
    # every comment in the file on rewrite, and settings.ini's comments
    # are the actual documentation for each option. This is a surgical
    # text edit instead: replace key's existing line in place if it's
    # already there, otherwise append it right after the section header
    # (creating the section too, if the file doesn't have it yet at
    # all). Every other line, comment or not, is left byte-identical.
    # Duplicated from bars.py rather than shared, matching this
    # project's no-shared-library convention.
    text = SETTINGS_PATH.read_text() if SETTINGS_PATH.exists() else ""
    lines = text.splitlines(keepends=True)
    section_header = f"[{section}]"
    key_re = re.compile(rf"^\s*{re.escape(key)}\s*=")
    in_section = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped == section_header:
            in_section = True
            continue
        if in_section and stripped.startswith("[") and stripped != section_header:
            lines.insert(i, f"{key} = {value}\n")
            SETTINGS_PATH.write_text("".join(lines))
            return
        if in_section and key_re.match(line):
            lines[i] = f"{key} = {value}\n"
            SETTINGS_PATH.write_text("".join(lines))
            return
    if in_section:
        lines.append(f"{key} = {value}\n")
    else:
        if lines and not lines[-1].endswith("\n"):
            lines.append("\n")
        lines.append(f"\n{section_header}\n{key} = {value}\n")
    SETTINGS_PATH.write_text("".join(lines))


def splitter_screen():
    """SPLITTER (2026-11-28): on a Pi 5's second HDMI port, STRINGS sets
    SPLITTER_SCREEN to a JSON (path/width/height/bpp/stride) describing the
    shared-memory screen to draw into instead of /dev/fb0. None otherwise."""
    path = os.environ.get("SPLITTER_SCREEN")
    if not path:
        return None
    import json
    return json.loads(Path(path).read_text())


class FrameBuffer:
    """Direct writer for /dev/fb0, bypassing DRM page-flips entirely.

    Copied from bars.py -- see that file's module docstring for why
    flip()-based rendering doesn't work on this hardware/driver combo.
    """

    def __init__(self, dev="/dev/fb0"):
        split = splitter_screen()
        if split:
            dev = split["path"]
            self.width, self.height, self.bpp = split["width"], split["height"], split["bpp"]
        else:
            sys_dir = Path("/sys/class/graphics") / Path(dev).name
            self.width, self.height = (int(x) for x in (sys_dir / "virtual_size").read_text().split(","))
            self.bpp = int((sys_dir / "bits_per_pixel").read_text())
        self.stride = split["stride"] if split else int((sys_dir / "stride").read_text())
        self.bypp = self.bpp // 8
        self.row_bytes = self.width * self.bypp
        size = self.stride * self.height
        self.fd = os.open(dev, os.O_RDWR)
        self.mm = mmap.mmap(self.fd, size, mmap.MAP_SHARED, mmap.PROT_WRITE | mmap.PROT_READ)
        if self.bpp not in (16, 32):
            raise RuntimeError(f"Unsupported framebuffer depth: {self.bpp}bpp")
        self.rgb565 = None  # built on first write -- see write_surface()
        self.boxed = None  # pillarboxed frame for 4:3 looks on wide screens -- see write_surface()
        # Vsync (2026-10-14): writing mid-scanout showed as horizontal tearing
        # -- top of the field old frame, bottom new -- glaring on ORGAN-12's
        # full-screen flashes. Waiting for vblank first and then writing (the
        # whole-frame copy measured ~0.9ms on a Pi 3B, far quicker than the
        # beam's ~16.7ms trip down the field) keeps every write ahead of the
        # beam. Falls back to unsynced writes if the driver lacks the ioctl.
        self.vsync = True

    def write_surface(self, surface, pillarbox=False):
        if pillarbox and self.width * 3 > self.height * 4:
            # 4:3 picture, black side bars (2026-11-22, HIDEF) -- never stretched
            inner_w = round(self.height * 4 / 3)
            if self.boxed is None:
                self.boxed = pygame.Surface((self.width, self.height))
            self.boxed.fill(BLACK)
            pygame.transform.scale(surface, (inner_w, self.height),
                                   self.boxed.subsurface(((self.width - inner_w) // 2, 0, inner_w, self.height)))
            surface = self.boxed
        elif surface.get_size() != (self.width, self.height):
            surface = pygame.transform.scale(surface, (self.width, self.height))
        if self.bpp == 16:
            # SDL's own blit into an RGB565 surface (2026-10-14) -- bit-identical
            # to the old numpy >>3/>>2 packing, but ~4ms/frame instead of ~32ms
            # on a Pi 3B, which was most of the 30fps frame budget on its own.
            if self.rgb565 is None:
                self.rgb565 = pygame.Surface((self.width, self.height), 0, 16)
            self.rgb565.blit(surface, (0, 0))
            raw = self.rgb565.get_buffer().raw
        else:
            arr = pygame.surfarray.pixels3d(surface).transpose(1, 0, 2)  # (H, W, RGB) uint8
            alpha = np.zeros((self.height, self.width, 1), dtype=np.uint8)
            raw = np.concatenate([arr[:, :, ::-1], alpha], axis=2).astype(np.uint8).tobytes()

        if self.vsync:
            try:
                fcntl.ioctl(self.fd, FBIO_WAITFORVSYNC, struct.pack("I", 0))
            except OSError as exc:
                print(f"FBIO_WAITFORVSYNC unavailable ({exc}) -- writing unsynced.", file=sys.stderr)
                self.vsync = False
        if self.stride == self.row_bytes:
            self.mm.seek(0)
            self.mm.write(raw)
        else:
            for y in range(self.height):
                self.mm.seek(y * self.stride)
                self.mm.write(raw[y * self.row_bytes : (y + 1) * self.row_bytes])

    def close(self):
        self.mm.close()
        os.close(self.fd)


def show_splash(fb):
    """Blocking splash shown once at launch, before the app's real
    content appears -- copied from bars.py (see that file's version for
    the full rationale), same no-shared-library convention as the rest
    of this file's duplicated FrameBuffer/find_keyboard_devices code.
    Shown at the source image's own native resolution, centered on
    black -- deliberately NOT scaled to fill the frame (user's explicit
    call, 2026-08-18); a larger-than-frame image would just get cropped
    to the center, not shrunk to fit."""
    if not SPLASH_PATH.exists():
        return
    try:
        img = pygame.image.load(str(SPLASH_PATH)).convert()
    except (pygame.error, OSError) as exc:
        print(f"Splash load failed: {exc}", file=sys.stderr)
        return
    canvas = pygame.Surface((FRAME_W, FRAME_H))
    canvas.fill(BLACK)
    img_w, img_h = img.get_size()
    img_x = (FRAME_W - img_w) // 2
    img_y = (FRAME_H - img_h) // 2 - SPLASH_Y_OFFSET
    canvas.blit(img, (img_x, img_y))

    # Version number underneath -- same font, size, color and centering
    # as the CHANNEL 38/JOAN JETT splash version readout.
    version_font = pygame.font.Font(str(FONT_PATH), SPLASH_VERSION_FONT_SIZE)
    version_surf = version_font.render(f"VERSION {VERSION}", True, ORANGE)
    canvas.blit(version_surf, ((FRAME_W - version_surf.get_width()) // 2,
                                img_y + img_h + SPLASH_VERSION_GAP))

    fb.write_surface(canvas)
    time.sleep(SPLASH_SECONDS)


# ABOUT screen (2026-09-22, fleet-wide -- same layout in every app except
# WX, duplicated per this codebase's no-shared-library convention). BACK
# toggles it from the app's home level. Title top center, settings in the
# middle, METAL SHOP logo bottom center. The logo is square-pixel art, so
# it's stretched horizontally by 720/640 to look right on the CRT's
# narrower-than-square 720x480 pixels.
ABOUT_MARGIN_Y = 48  # keeps title/logo inside the CRT's visible area
ABOUT_LINE_GAP = 8
ABOUT_COLUMN_GAP = 16
ABOUT_YELLOW = (0xFF, 0xFF, 0x00)  # the changeable value, same as TV DINNER's ABOUT
ABOUT_AUTO_LEVEL_ROW = 1  # LEFT/RIGHT flips it -- see VizApp._build_about()
LOGO_X_STRETCH = 720 / 640


def load_about_logo():
    try:
        img = pygame.image.load(str(LOGO_PATH)).convert_alpha()
    except (pygame.error, OSError) as exc:
        print(f"Logo load failed: {exc}", file=sys.stderr)
        return None
    w, h = img.get_size()
    return pygame.transform.smoothscale(img, (round(w * LOGO_X_STRETCH), h))


def draw_about_screen(canvas, title_font, body_font, logo, title, rows, selected=None):
    """`rows` is a list of (label, value) -- labels right-aligned in an
    orange column, values left-aligned in white beside them, the block
    centered in the space between the title and the logo. A row with an
    empty label continues the previous row's value column. Row `selected`
    (an index, optional) is a setting LEFT/RIGHT can change: its value is
    drawn in yellow between < > arrows."""
    frame_w, frame_h = canvas.get_size()
    canvas.fill(BLACK)
    title_surf = title_font.render(title, True, ORANGE)
    canvas.blit(title_surf, ((frame_w - title_surf.get_width()) // 2, ABOUT_MARGIN_Y))
    top = ABOUT_MARGIN_Y + title_surf.get_height()
    bottom = frame_h - ABOUT_MARGIN_Y
    if logo is not None:
        bottom -= logo.get_height()
        canvas.blit(logo, ((frame_w - logo.get_width()) // 2, bottom))
    if not rows:
        return
    label_surfs = [body_font.render(label, True, ORANGE) if label else None for label, _ in rows]
    value_surfs = [body_font.render(f"< {value} >", True, ABOUT_YELLOW) if i == selected
                   else body_font.render(str(value), True, WHITE)
                   for i, (_, value) in enumerate(rows)]
    label_w = max((l.get_width() for l in label_surfs if l), default=0)
    value_w = max(v.get_width() for v in value_surfs)
    line_h = body_font.get_linesize() + ABOUT_LINE_GAP
    x0 = (frame_w - (label_w + ABOUT_COLUMN_GAP + value_w)) // 2
    y = top + (bottom - top - line_h * len(rows)) // 2
    for label_surf, value_surf in zip(label_surfs, value_surfs):
        if label_surf:
            canvas.blit(label_surf, (x0 + label_w - label_surf.get_width(), y))
        canvas.blit(value_surf, (x0 + label_w + ABOUT_COLUMN_GAP, y))
        y += line_h


def find_keyboard_devices():
    devices = []
    # SPLITTER screen N (2026-11-28): STRINGS_INPUT names the one relay
    # keyboard that screen's STRINGS types into -- read only that, and grab
    # it so the app on the other HDMI port never sees those keys.
    only = os.environ.get("STRINGS_INPUT")
    for path in evdev.list_devices():
        dev = evdev.InputDevice(path)
        if only:
            if dev.name == only:
                try:
                    dev.grab()
                except OSError:
                    pass
                devices.append(dev)
            continue
        if dev.capabilities().get(ecodes.EV_KEY):
            devices.append(dev)
    if not devices:
        # Puppets in the McBrain fleet run unattended, with no keyboard/
        # remote physically attached -- STRINGS launches this app
        # headless. An empty device list here just means the evdev
        # selector loop below never has anything to read, so the app
        # runs its normal render loop forever with no input reactivity,
        # rather than refusing to start. Production/dev use with a real
        # remote attached is unaffected.
        print("No keyboard input device found -- running headless/unattended.", file=sys.stderr)
    return devices


def format_freq_label(hz):
    """3-character-ish frequency label: 57, 134, 400, 1K, 2K2, 6K3, 16K."""
    if hz < 1000:
        return str(round(hz))
    k = round(hz / 1000, 1)
    whole = int(k)
    tenth = round((k - whole) * 10)
    if tenth == 10:  # rounding carried over, e.g. 1.95 -> 2.0
        whole += 1
        tenth = 0
    return f"{whole}K{tenth}" if tenth else f"{whole}K"


class MicCapture:
    """Raw PCM capture via `arecord`, not a Python ALSA binding.

    Debian Bookworm's python3-alsaaudio package (0.8.4) crashes on
    PCM.read() under Python 3.10+ ("PY_SSIZE_T_CLEAN macro must be
    defined") -- a known upstream bug fixed only in 0.9.0, which isn't
    what apt ships. Shelling out to `arecord` (already present via
    alsa-utils) sidesteps the broken binding entirely.
    """

    def __init__(self, device):
        self.chunk_bytes = CHUNK * 2  # S16_LE mono: 2 bytes/sample
        self.proc = subprocess.Popen(
            [
                "arecord",
                "-D",
                device,
                "-f",
                "S16_LE",
                "-r",
                str(SAMPLE_RATE),
                "-c",
                "1",
                "-t",
                "raw",
                # Without these, ALSA picked a 500ms buffer / 125ms period
                # for this USB mic by default (confirmed via
                # /proc/asound/.../hw_params on a running capture) -- fine
                # for glitch-free playback, but it meant a hand clap took
                # about that long to show up on screen. A period close to
                # our own CHUNK size keeps arecord handing us audio in
                # small enough pieces to stay responsive.
                "--period-size",
                str(CHUNK),
                "--buffer-size",
                str(CHUNK * 4),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

    def read_chunk(self):
        # BufferedReader.read(n) blocks until n bytes are available or EOF,
        # so this returns a full chunk (or a short one only once arecord
        # has actually died).
        data = self.proc.stdout.read(self.chunk_bytes)
        if len(data) < self.chunk_bytes:
            return None
        # If we fell behind real-time even briefly (a slow frame, startup
        # jitter), stale chunks queue up in the pipe -- draining down to
        # whatever's most recently available keeps that from turning into
        # a persistent, growing lag between real sound and the display.
        while select.select([self.proc.stdout], [], [], 0)[0]:
            newer = self.proc.stdout.read(self.chunk_bytes)
            if len(newer) < self.chunk_bytes:
                break
            data = newer
        return np.frombuffer(data, dtype=np.int16).astype(np.float64)

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.kill()


# Shared fleet mic (2026-11-07): `device = net:mp` in settings.ini reads the
# gooseneck on MP over UDP from micserver.py instead of a local USB mic.
# The puppets can't resolve "mp" by name, so short names map here (MP's
# address is a Deco DHCP reservation); anything else is used as given.
NET_MIC_PORT = 8440
NET_MIC_HOSTS = {"mp": "192.168.68.77"}
NET_MIC_MAGIC = b"LDN1"
NET_MIC_HELLO_SEC = 1.0  # heartbeat; micserver drops listeners silent for 5 s


class NetCapture:
    """Same read_chunk()/close() interface as MicCapture, fed by
    micserver.py's UDP stream. read_chunk() returns the newest CHUNK
    samples (skipping any backlog, like MicCapture's pipe draining), or an
    EMPTY array if the stream has stalled for about two frames -- run()
    then holds the analyzer still and fades the display, rather than
    feeding it digital silence that would drag the learned room noise
    down to nothing. It never returns None, so a missing MP doesn't quit
    the app; it just goes dark until the stream comes back."""

    def __init__(self, device):
        host, _, port = device[len("net:"):].partition(":")
        self.addr = (NET_MIC_HOSTS.get(host.lower(), host), int(port or NET_MIC_PORT))
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("", 0))
        self.sock.setblocking(False)
        self.chunk_bytes = CHUNK * 2
        self.buf = bytearray()
        self.fresh = 0  # bytes arrived since the last chunk handed out
        self.last_hello = 0.0

    def _hello(self, now):
        if now - self.last_hello >= NET_MIC_HELLO_SEC:
            self.last_hello = now
            try:
                self.sock.sendto(b"LOUD", self.addr)
            except OSError:
                pass  # no route yet (WiFi still coming up) -- retry next second

    def read_chunk(self):
        deadline = time.monotonic() + 2 * CHUNK / SAMPLE_RATE
        while True:
            now = time.monotonic()
            self._hello(now)
            while True:
                try:
                    data = self.sock.recv(2048)
                except (BlockingIOError, InterruptedError):
                    break
                except OSError:
                    break
                if data.startswith(NET_MIC_MAGIC):
                    self.buf += data[8:]
                    self.fresh += len(data) - 8
            if len(self.buf) > self.chunk_bytes * 4:
                del self.buf[: len(self.buf) - self.chunk_bytes * 4]
            if self.fresh >= self.chunk_bytes:
                self.fresh = 0
                return np.frombuffer(bytes(self.buf[-self.chunk_bytes:]), dtype=np.int16).astype(np.float64)
            if now >= deadline:
                return np.empty(0)
            select.select([self.sock], [], [], deadline - now)

    def close(self):
        self.sock.close()


def open_capture(device):
    return NetCapture(device) if device.lower().startswith("net:") else MicCapture(device)


FLOOR_DB = -60  # dynamic range mapped onto the bar height, in dB below full scale
TARGET_HEADROOM_DB = -4  # auto-gain aims for recent peaks to sit this far below clipping
PEAK_DECAY_DB_PER_SEC = 8  # how fast the peak-hold backs off once things get quieter
GAIN_BLEND = 0.03  # per-frame blend toward the target gain (~1s settle time at 23ms/frame)

# Auto level (2026-10-26, settings.ini auto_level, on by default): the display
# fills to whatever volume the music is at, for looks rather than measurement.
# The gated auto-gain above (auto_level = off) never boosted past
# noise_gate_db's floor, so at normal listening volume it sat at a fixed gain
# and quieter music just drew shorter bars. Here a peak tracker follows the
# music all the way down, and silence is handled separately: below
# silence_db (mid-band, like the needles) the gain holds where the music left
# it, each band's room noise is learned, and the display goes dark.
AUTO_ATTACK = 0.3  # per-frame blend of the peak tracker toward a louder frame
AUTO_RELEASE_DB_PER_SEC = 3  # how fast it backs off once the music gets quieter
AUTO_MIN_GAIN = -20  # floor on the auto-level's gain (a very hot mic gets cut, not just un-boosted)
AUTO_MAX_GAIN = 60  # ceiling -- silence_db, not sensitivity, is what keeps it off the room noise
AUTO_MIN_SPAN_DB = 10  # a band's display range never narrows below this -- if its noise is loud, it tops out higher
SILENCE_HOLD_SEC = 2.5  # input below silence_db this long counts as silence (gaps between beats don't)
SILENCE_SMOOTH = 0.15  # per-frame blend of the mid-band level silence_db is checked against (~150ms)
NOISE_BLEND = 0.02  # per-frame blend of each band's learned room noise, during silence (~1s)
NOISE_FALL = 0.05  # ...and toward any quieter moment, music or not (so it's never stuck too high)
NOISE_SAVE_SEC = 3.0  # silence this long re-saves the learned room noise to settings.ini
NOISE_MARGIN_DB = 4  # a band reads 0 until it's this far above its learned room noise
VU_AUTO_PEAK_DB = -1.0  # VU reading the mid-band's recent peaks land on, with auto_level on
AUTO_BAR_FILL = 0.7  # the bar looks read level/this (peaks clip) -- lamps and needles use the unstretched level


class SpectrumAnalyzer:
    """Turns raw mic chunks into a smoothed, log-binned bar spectrum.

    Levels are computed on a dB scale (like a VU meter), not a raw
    log1p(magnitude)*gain scaling -- the latter was tried first and
    turned out to saturate almost every band to full height across a
    60dB range of realistic input levels (confirmed with synthetic
    tones from -10dBFS to -70dBFS), because a linear gain on top of a
    logarithm compresses far too aggressively to give usable dynamics.

    Gain is auto-adjusted rather than fixed: a peak-hold envelope (fast
    attack, slow decay -- like a VU meter's peak light) tracks the
    loudest recent input, and gain is continuously retargeted so that
    peak sits at TARGET_HEADROOM_DB, blended in gradually to avoid
    audible/visible gain pumping. This is what keeps loud passages from
    pegging every bar at full height without needing a manual sensitivity
    tweak -- added for running headless, with no keyboard to press
    Up/Down. `max_gain` (from settings.ini, fixed -- no longer
    Up/Down-adjustable, see `gain_bias` below) is a ceiling the
    auto-gain's own computed target never exceeds: during real silence
    the peak-hold decays and the target gain formula alone would climb
    without bound chasing a peak that isn't there, endlessly amplifying
    mic self-noise/room hiss.

    `gain_bias` is what Up/Down actually adjusts now (previously they
    adjusted `max_gain` directly, but since that only ever acts as a
    ceiling, raising or lowering it had no visible effect except near
    total silence -- the auto-computed target sits well under the
    ceiling at any normal input level, so the ceiling was essentially
    never the binding constraint, and Up/Down looked broken). `gain_bias`
    is instead added on top of the auto-gain's target unconditionally,
    so it's always audible/visible regardless of input level, while
    auto-gain still does the actual loudness-tracking work underneath it.

    `noise_gate_db` is a second, distinct floor: the peak-hold envelope
    never reads below it, even from an actual quiet-frame measurement.
    Without this, a "quiet room" isn't actually constant -- mic
    self-noise/room hiss still wobbles slightly from frame to frame, the
    peak-hold's fast attack chases every little upward wobble, gain
    then eases back down and recovers on each one, and the *net effect*
    is bars visibly breathing/pumping even with nothing real happening
    (this was reported after `min_rungs` shipped: still "quite a bit of
    bar movement" with the room and AC both quiet -- the floor on
    displayed rungs doesn't stop the underlying gain from moving). With
    noise_gate_db, gain settles at a fixed value once the input is
    below it and simply stops reacting, instead of continuously
    resettling around a moving target.

    `squelch_db` addresses a separate, per-band version of the same
    problem: even with gain rock-stable, ~60dB is mapped across
    ~20-something rungs, so each rung is only a couple dB wide -- normal
    statistical variance in the FFT magnitude estimate (present in any
    real signal, silence included) is enough to cross several rung
    boundaries on its own, independent of anything the shared gain is
    doing. Bass in particular tends to carry more of this variance
    (real low-frequency rumble, and 1/f-ish mic self-noise). Below
    squelch_db (a dead zone at the bottom of each band's own range,
    applied after gain), a band reads as exactly 0 -- combined with
    min_rungs' floor at render time, that's a rock-stable single
    division rather than jitter across a few. Above it, the band is
    fully reactive, remapped to still use the full display range rather
    than losing headroom to the dead zone.
    """

    def __init__(
        self,
        sensitivity,
        low_freq,
        high_freq,
        treble_boost=0.0,
        noise_gate_db=-40.0,
        bass_cut_db=0.0,
        squelch_db=0.0,
        gain_bias=0.0,
        band_offsets=None,
        auto_level=False,
        silence_db=-56.5,
        auto_span_db=30.0,
        room_noise=None,
    ):
        num_bars = len(BAND_CENTERS_HZ)
        self.num_bars = num_bars
        self.max_gain = sensitivity
        self.gain = sensitivity
        # Manual offset, Up/Down-adjustable -- see class docstring.
        # Initializes from whatever was last live-tuned (settings.ini's
        # gain_bias, see handle_keycode/save_setting) rather than always
        # starting back at 0.0.
        self.gain_bias = gain_bias
        self.noise_gate_db = noise_gate_db
        self.peak_hold_db = noise_gate_db
        self.squelch_db = squelch_db
        self.peak_decay_per_frame = PEAK_DECAY_DB_PER_SEC * CHUNK / SAMPLE_RATE
        self.window = np.hanning(CHUNK)
        self.last_samples = None
        # Music skews toward bass/mid energy, so a flat dB scale makes the
        # spectrum trail off toward the right -- treble_boost ramps in extra
        # dB by the last band to compensate, bass_cut_db cuts the bottom
        # band to match. A simple linear ramp over band *index* (not exact
        # octave spacing -- BAND_CENTERS_HZ isn't perfectly uniform in log
        # terms, e.g. 750Hz/1500Hz break the octave pattern) is still a
        # fine approximation for this purpose.
        #
        # This same tilt now feeds the auto-gain's peak tracking too (see
        # update()), not just the display -- it wasn't always this way.
        # The auto-gain's gain is one shared value, computed as
        # TARGET_HEADROOM_DB minus whatever it thinks the peak is; earlier,
        # peak tracking used a *separate*, bass_cut-less version of this
        # tilt, on the theory that if bass_cut_db were part of the peak
        # calculation too, cutting the loudest band's tilt would just make
        # gain rise to compensate -- canceling the cut out exactly, with
        # bass's own displayed height not budging (confirmed in testing at
        # the time). That was true, but it meant gain was always sized to
        # protect *uncut* bass from clipping, which -- once bass actually
        # is cut for display -- left every band capped well short of
        # TARGET_HEADROOM_DB even at max volume (reported as "the chart
        # only reaches 2/3 of the screen"). The fix: now that
        # noise_gate_db alone reliably holds gain steady in a quiet room
        # (confirmed separately), the cancellation only ever mattered for
        # *loud* signals anyway -- so tracking the same cut tilt as
        # display is strictly better: whichever band ends up tallest after
        # EQ is the one gain now targets at TARGET_HEADROOM_DB, cut bands
        # included.
        # band_offsets (2026-09-02): per-mic hardware calibration, layered on
        # top of the shared musical tilt rather than replacing it -- cheap
        # USB electret capsules vary unit-to-unit above ~1kHz (measured via a
        # tone sweep across real hardware, see loudness repo's calibration/),
        # not correctable by a straight-line tilt since the deviation isn't
        # monotonic (e.g. one mic reads weak specifically at 4kHz but fine at
        # 2kHz and 8kHz). Defaults to all-zero (load_settings() guarantees a
        # 9-length list), so a puppet with no calibration data behaves
        # identically to before this feature existed.
        self.band_offsets = np.array(band_offsets or [0.0] * num_bars)
        self.tilt_db = np.linspace(-bass_cut_db, treble_boost, num_bars) + self.band_offsets
        # Reference magnitude: approximately what a full-scale (0dBFS)
        # sine produces after this window, so magnitude/reference is a
        # fraction of full scale and 20*log10(...) is dBFS.
        self.reference = 32767 * np.sum(self.window) / 2
        self.freqs = np.fft.rfftfreq(CHUNK, d=1 / SAMPLE_RATE)
        # Band boundaries: geometric mean of each pair of adjacent fixed
        # centers for the 8 internal edges (standard graphic-EQ convention
        # for turning named centers into ranges), with low_freq/high_freq
        # (still settings.ini-configurable) bounding the outermost edge of
        # the bottom (125) and top (8K) bands.
        centers = np.array(BAND_CENTERS_HZ, dtype=float)
        inner_edges = np.sqrt(centers[:-1] * centers[1:])
        edges = np.concatenate(([low_freq], inner_edges, [high_freq]))
        # Per band: which FFT bins fall in [edges[i], edges[i+1]), with the
        # fixed center frequency itself as an interpolation fallback for
        # when there are none. With a 1024-sample FFT at 44.1kHz, bins are
        # ~43Hz apart, so a narrow band (e.g. 125's ~50-177Hz range) can
        # still contain zero bins -- interpolation patches those. It's a
        # fallback rather than the default for every band, though: sampling
        # a single point at a *wide* high-frequency band's center missed
        # off-center narrowband content entirely in testing (an 8kHz tone
        # landed well outside the FFT window's main lobe when sampled this
        # way, and read as near-silent) -- real bin-averaging is correct
        # wherever there are bins to average.
        self.band_masks = [(self.freqs >= edges[i]) & (self.freqs < edges[i + 1]) for i in range(num_bars)]
        self.band_centers = centers
        self.displayed = np.zeros(num_bars)
        self.raw_levels = np.zeros(num_bars)
        self.vu_bands = (centers >= VU_LOW_HZ) & (centers <= VU_HIGH_HZ)
        self.midband_db = FLOOR_DB
        self.silence_db = silence_db
        self.auto_span_db = auto_span_db
        self.auto_release_per_frame = AUTO_RELEASE_DB_PER_SEC * CHUNK / SAMPLE_RATE
        self.silence_hold_frames = SILENCE_HOLD_SEC * SAMPLE_RATE / CHUNK
        # Each band's room noise, post-tilt (fans, hiss): settled on during
        # silence, and pulled down toward any quieter moment in between.
        # Saved to settings.ini room_noise after each long enough silence
        # (VizApp watches room_noise_changed), so a restart mid-song still
        # knows the fans' 2K/4K hum is hum. Without a saved one, it starts
        # from the first frame heard.
        self.noise_db = None if room_noise is None else np.array(room_noise)
        self.band_smooth_db = None
        self.noise_save_frames = NOISE_SAVE_SEC * SAMPLE_RATE / CHUNK
        self.room_noise_changed = False
        self.set_auto_level(auto_level)

    def set_auto_level(self, on):
        """Switches between the auto level and the gated auto-gain (see
        AUTO_ATTACK), starting either one's tracking fresh."""
        self.auto_level = on
        self.gain = self.max_gain
        self.peak_hold_db = self.noise_gate_db
        self.auto_peak_db = TARGET_HEADROOM_DB - self.max_gain
        self.mid_peak_db = self.silence_db
        self.mid_smooth_db = self.silence_db
        self.quiet_frames = 0

    def _track_peak(self, peak_db, frame_db):
        if frame_db > peak_db:
            return peak_db + (frame_db - peak_db) * AUTO_ATTACK
        return peak_db - self.auto_release_per_frame

    def update(self, samples):
        magnitudes = np.abs(np.fft.rfft(samples * self.window))
        interpolated = np.interp(self.band_centers, self.freqs, magnitudes)
        raw = np.array(
            [
                magnitudes[mask].mean() if mask.any() else interpolated[i]
                for i, mask in enumerate(self.band_masks)
            ]
        )
        raw_db = 20 * np.log10(raw / self.reference + 1e-9)
        # tilt_db (treble_boost, bass_cut_db -- see __init__) is a fixed
        # per-band adjustment, not something gain should have to fight:
        # track the peak *after* tilt, so gain targets whichever band is
        # actually tallest post-EQ, not the pre-EQ raw signal.
        tilted_db = raw_db + self.tilt_db
        # Mid-band level, calibrated but untilted -- what the needles read,
        # and what auto_level tells music from silence by.
        mid_db = (raw_db + self.band_offsets)[self.vu_bands]
        mid_level = 10 * np.log10(np.sum(10 ** (mid_db / 10)))
        if self.auto_level:
            targets = self._auto_level_targets(tilted_db, mid_level)
            bar_targets = np.minimum(targets / AUTO_BAR_FILL, 1.0)
        else:
            targets = bar_targets = self._gated_targets(tilted_db, mid_level)
        rising = bar_targets > self.displayed
        blend = np.where(rising, ATTACK, DECAY)
        self.displayed += (bar_targets - self.displayed) * blend
        self.raw_levels = targets  # unsmoothed, for LampShow's beat detection
        self.last_samples = samples  # the waveform itself, for the scope looks
        return self.displayed

    def _auto_level_targets(self, tilted_db, mid_level):
        """auto_level = on: see AUTO_ATTACK."""
        if self.band_smooth_db is None:
            self.band_smooth_db = tilted_db.copy()
            if self.noise_db is None:
                self.noise_db = tilted_db.copy()
        self.band_smooth_db += (tilted_db - self.band_smooth_db) * SILENCE_SMOOTH
        self.mid_smooth_db += (mid_level - self.mid_smooth_db) * SILENCE_SMOOTH
        quieter = self.band_smooth_db < self.noise_db
        self.noise_db[quieter] += (self.band_smooth_db[quieter] - self.noise_db[quieter]) * NOISE_FALL
        if self.mid_smooth_db > self.silence_db:
            if self.quiet_frames > self.noise_save_frames:
                self.room_noise_changed = True
            self.quiet_frames = 0
        else:
            self.quiet_frames += 1
        if self.quiet_frames > self.silence_hold_frames:
            self.noise_db += (self.band_smooth_db - self.noise_db) * NOISE_BLEND
            self.midband_db = FLOOR_DB
            return np.zeros(self.num_bars)
        # Gain follows the loudest band that's actually above its own room
        # noise -- at low volume the fans' steady 2K/4K hum can be the
        # loudest band outright, and would otherwise set the gain.
        heard = tilted_db > self.noise_db + NOISE_MARGIN_DB
        frame_peak = tilted_db[heard].max() if heard.any() else -np.inf
        self.auto_peak_db = self._track_peak(self.auto_peak_db, frame_peak)
        self.mid_peak_db = self._track_peak(self.mid_peak_db, mid_level)
        self.gain = np.clip(TARGET_HEADROOM_DB - self.auto_peak_db, AUTO_MIN_GAIN, AUTO_MAX_GAIN) + self.gain_bias
        db = tilted_db + self.gain
        # Each band spans auto_span_db up to 0dB, its bottom raised to clear
        # that band's own room noise -- a band whose noise sits near the
        # top reads dark unless it's this loud, rather than lit by the hum.
        bottom = np.maximum(TARGET_HEADROOM_DB - self.auto_span_db, self.noise_db + self.gain + NOISE_MARGIN_DB)
        top = np.maximum(0.0, bottom + AUTO_MIN_SPAN_DB)
        # The needle: recent mid-band peaks land on VU_AUTO_PEAK_DB.
        self.midband_db = mid_level - self.mid_peak_db + VU_ZERO_DB + VU_AUTO_PEAK_DB
        return np.clip((db - bottom) / (top - bottom), 0.0, 1.0)

    def _gated_targets(self, tilted_db, mid_level):
        """auto_level = off: the original gated auto-gain, see the class docstring."""
        # Clamp what this frame can *report* to the peak-hold, not just
        # what the peak-hold decays to -- otherwise a quiet frame that's
        # still above the true (lower) FLOOR_DB, but below the gate,
        # would still yank the peak-hold upward on its own.
        frame_peak = max(tilted_db.max(), self.noise_gate_db)
        self.peak_hold_db = max(frame_peak, self.peak_hold_db - self.peak_decay_per_frame)
        target_gain = np.clip(TARGET_HEADROOM_DB - self.peak_hold_db, 0.0, self.max_gain) + self.gain_bias
        self.gain += (target_gain - self.gain) * GAIN_BLEND

        db = tilted_db + self.gain
        # Dead zone: below squelch_threshold reads as exactly 0 (small FFT
        # variance can't cross rung boundaries there), above it the
        # remaining range up to 0dB is remapped to the full 0..1 display
        # range rather than losing headroom to the dead zone.
        squelch_threshold = FLOOR_DB + self.squelch_db
        targets = np.where(
            db < squelch_threshold,
            0.0,
            np.clip((db - squelch_threshold) / (-FLOOR_DB - self.squelch_db), 0.0, 1.0),
        )
        # VUMeter's level: the VU_LOW/HIGH_HZ bands power-summed, calibrated
        # but untilted, plus however far the auto-gain has backed off from
        # its noise-gate resting point (zero until the music gets loud).
        # gain_bias is left out -- it's tuned per puppet for the bars.
        backoff = min(0.0, self.gain - self.gain_bias - (TARGET_HEADROOM_DB - self.noise_gate_db))
        self.midband_db = mid_level + backoff
        return targets


class LampShow:
    """One lamp-show look (see LAMP_SHOWS): loads its artwork once at
    startup and renders a frame from the analyzer's unsmoothed levels.

    Each lamp flashes on its group's beats -- how far the loudest band in
    the group jumps above its own ~1s running average, in units of its own
    running standard deviation -- then goes fully dark between them (see
    LAMP_BEAT_ON/FULL). A warm-up/cool-down lag (LAMP_WARM/COOL, or the
    show's own "warm"/"cool") keeps the flashes smooth like incandescent
    bulbs rather than strobing. Raw levels, not the displayed ones, since
    the bars' DECAY smoothing would smear the gaps between beats.

    Each lamp is premultiplied onto black and added to the frame. Brightness
    is quantized to LAMP_STEPS levels, each a pre-dimmed copy of the lamp
    built (with a BLEND_MULT fill, optionally warm-tinted) the first time
    it's needed -- so a frame is just plain/BLEND_ADD blits (~14ms on a
    Pi 3B for ORGAN-12's three full-frame lamps), where dimming on the fly
    measured ~22ms *per lamp*. Missing artwork leaves `ok` False and the
    look drops out of the cycle."""

    def __init__(self, name, spec, band_centers):
        self.name = name
        self.warm = spec.get("warm", LAMP_WARM)
        self.cool = spec.get("cool", LAMP_COOL)
        self.hold = spec.get("hold", 0)
        self.warm_dim = spec.get("warm_dim", False)
        self.underscan = spec.get("underscan", 1.0)
        self.background = None
        self.cache = []  # per lamp, {step: pre-dimmed frame}
        self.groups = []
        n = len(spec["lamps"])
        self.brightness = np.zeros(n)
        self.baseline = np.zeros(n)
        self.var = np.full(n, LAMP_MIN_STD ** 2)
        self.hold_left = np.zeros(n, dtype=int)
        art_dir = BASE_DIR / spec["dir"]
        centers = np.array(band_centers)
        lower = 0
        try:
            if spec.get("background"):
                self.background = self._load(art_dir / spec["background"])
            for filename, upper in spec["lamps"]:
                art = self._load_alpha(art_dir / filename)
                layer = pygame.Surface((FRAME_W, FRAME_H))
                layer.fill(BLACK)
                layer.blit(art, (0, 0))
                self.cache.append({LAMP_STEPS: layer})
                self.groups.append(np.flatnonzero((centers >= lower) & (centers < upper)))
                lower = upper
            self.ok = True
        except (pygame.error, OSError) as exc:
            print(f"{name} artwork load failed ({exc}) -- dropping that look.", file=sys.stderr)
            self.ok = False

    def _load_alpha(self, path):
        """Loads art at frame size, shrunk by `underscan` around the center
        onto a transparent frame-sized surface."""
        art = pygame.image.load(str(path)).convert_alpha()
        w, h = round(FRAME_W * self.underscan), round(FRAME_H * self.underscan)
        if art.get_size() != (w, h):
            art = pygame.transform.smoothscale(art, (w, h))
        if (w, h) == (FRAME_W, FRAME_H):
            return art
        framed = pygame.Surface((FRAME_W, FRAME_H), pygame.SRCALPHA)
        framed.blit(art, ((FRAME_W - w) // 2, (FRAME_H - h) // 2))
        return framed

    def _load(self, path):
        frame = pygame.Surface((FRAME_W, FRAME_H))
        frame.fill(BLACK)
        frame.blit(self._load_alpha(path), (0, 0))
        return frame

    def _dimmed(self, lamp, step):
        cache = self.cache[lamp]
        if step not in cache:
            level = step / LAMP_STEPS
            exps = LAMP_WARM_DIM if self.warm_dim else (1.0, 1.0, 1.0)
            tint = tuple(round(255 * level ** e) for e in exps)
            dimmed = cache[LAMP_STEPS].copy()
            dimmed.fill(tint, special_flags=pygame.BLEND_MULT)
            cache[step] = dimmed
        return cache[step]

    def render(self, canvas, raw):
        """Expects canvas already filled black."""
        first = self.background is None
        if not first:
            canvas.blit(self.background, (0, 0))
        for i, group in enumerate(self.groups):
            level = float(raw[group].max()) if group.size else 0.0
            excess = level - self.baseline[i]
            self.baseline[i] += excess * LAMP_BASELINE_BLEND
            self.var[i] += (excess * excess - self.var[i]) * LAMP_BASELINE_BLEND
            z = excess / max(np.sqrt(self.var[i]), LAMP_MIN_STD)
            if self.hold:
                # Triggered (2026-10-14, HEADLIGHTS): a beat past LAMP_HOLD_TRIGGER
                # drives the lamp to full and holds it there for `hold` frames,
                # then it glows out -- and can't fire again until it's cooled
                # below LAMP_HOLD_REARM, which caps the flash rate at something
                # an incandescent could plausibly do. Tuned offline against
                # recorded music: each pattern hits full ~1x/sec, dark between.
                if z >= LAMP_HOLD_TRIGGER and not self.hold_left[i] and self.brightness[i] < LAMP_HOLD_REARM:
                    self.hold_left[i] = self.hold
                target = 1.0 if self.hold_left[i] else 0.0
                self.hold_left[i] = max(0, self.hold_left[i] - 1)
            else:
                target = min(1.0, max(0.0, (z - LAMP_BEAT_ON) / (LAMP_BEAT_FULL - LAMP_BEAT_ON)))
            rate = self.warm if target > self.brightness[i] else self.cool
            self.brightness[i] += (target - self.brightness[i]) * rate
            step = min(LAMP_STEPS, int(round(self.brightness[i] * LAMP_STEPS)))
            if step <= 0:
                continue
            flags = 0 if first else pygame.BLEND_ADD
            first = False
            canvas.blit(self._dimmed(i, step), (0, 0), special_flags=flags)


class VUMeter:
    """One needle-meter look (see VU_METERS): scale, needle and bezel art
    loaded once, then each frame is the scale, the needle rotated about its
    pivot, and the bezel over the pivot.

    The needle is a damped spring (VU_NATURAL_HZ/VU_DAMPING) in linear
    deflection, driven by the analyzer's mid-band level as an amplitude --
    like a real meter movement, so drops between beats are smoothed the way
    a VU's are instead of reading every quiet 23ms chunk as a plunge in dB.
    Deflection maps to dB, then to the printed marks' angles; below -20 it
    runs linearly down to the rest pin at zero. Missing artwork leaves `ok`
    False and the look drops out of the cycle."""

    def __init__(self, name, spec, analyzer):
        self.name = name
        self.analyzer = analyzer
        self.pivot = spec["pivot"]
        self.mark_db = np.array([m[0] for m in spec["marks"]], dtype=float)
        self.mark_angle = np.array([m[1] for m in spec["marks"]], dtype=float)
        self.rest = spec["rest"]
        self.pin = spec["pin"]
        # Past the last mark, extend the last segment's slope up to the pin.
        self.top_slope = (self.mark_angle[-1] - self.mark_angle[-2]) / (self.mark_db[-1] - self.mark_db[-2])
        self.max_deflection = 10 ** ((self.mark_db[-1] + (self.pin - self.mark_angle[-1]) / self.top_slope) / 20)
        self.deflection = 0.0
        self.velocity = 0.0
        self.last_time = None
        self.trail_angles = []  # needle angle 1, 2, ... frames ago, VU_SMEAR_FRAMES at most
        art_dir = BASE_DIR / spec["dir"]
        try:
            self.scale = pygame.Surface((FRAME_W, FRAME_H))
            self.scale.fill(BLACK)
            self.scale.blit(pygame.image.load(str(art_dir / spec["scale"])).convert_alpha(), (0, 0))
            bezel = pygame.image.load(str(art_dir / spec["bezel"])).convert_alpha()
            # Just the bezel's painted area -- a full-frame alpha blit costs
            # several ms on a Pi 3B+ for nothing.
            self.bezel_rect = bezel.get_bounding_rect()
            self.bezel = bezel.subsurface(self.bezel_rect).copy()
            needle = pygame.image.load(str(art_dir / spec["needle"])).convert_alpha()
            # Only the part of the needle that can ever clear the bezel is
            # rotated (rotozoom's cost grows with the rotated bounding box);
            # it's placed by its own center, `mid_radius` from the pivot
            # along the needle.
            w, h = needle.get_size()
            visible = h - spec["hidden_radius"]
            self.needle = needle.subsurface((0, 0, w, visible)).copy()
            self.mid_radius = h - visible / 2
            self._build_sweep_area(spec["hidden_radius"], h)
            self.peak = None
            if spec.get("peak"):
                peak = pygame.image.load(str(art_dir / spec["peak"])).convert_alpha()
                self.peak_rect = peak.get_bounding_rect()
                self.peak = peak.subsurface(self.peak_rect).copy()
            self.peak_until = 0.0
            self.ok = True
        except (pygame.error, OSError) as exc:
            print(f"{name} artwork load failed ({exc}) -- dropping that look.", file=sys.stderr)
            self.ok = False

    def _angle(self, deflection):
        floor = 10 ** (self.mark_db[0] / 20)
        if deflection <= floor:
            return self.rest + (self.mark_angle[0] - self.rest) * deflection / floor
        db = 20 * np.log10(deflection)
        if db > self.mark_db[-1]:
            return min(self.pin, self.mark_angle[-1] + (db - self.mark_db[-1]) * self.top_slope)
        return float(np.interp(db, self.mark_db, self.mark_angle))

    def _build_sweep_area(self, inner, outer):
        """Every frame pixel the needle can sweep over (between `inner` and
        `outer` radius, between the stop pins), sorted by its angle from
        the pivot -- so the pixels between any two needle angles are one
        contiguous slice (np.searchsorted), and a frame's smear only ever
        touches what the needle actually crossed."""
        px, py = self.pivot  # may be fractional -- pixel centers are measured from it
        ys, xs = np.mgrid[max(0, int(py - outer - 1)):int(np.ceil(py)),
                          max(0, int(px - outer - 1)):min(FRAME_W, int(px + outer + 2))]
        dx, dy = xs + 0.5 - px, py - (ys + 0.5)
        radius = np.hypot(dx, dy)
        theta = np.degrees(np.arctan2(dx, dy))  # clockwise from vertical, like the needle
        keep = (radius >= inner) & (radius <= outer) & (theta >= self.rest - 1) & (theta <= self.pin + 1)
        order = np.argsort(theta[keep], kind="stable")
        self.sweep_theta = theta[keep][order].astype(np.float32)
        sweep_x, sweep_y = xs[keep][order], ys[keep][order]
        # The smear is drawn into a gray 32-bit buffer covering the sweep
        # area (shared with a Surface, no copying) and added onto the frame
        # with one BLEND_ADD blit of just the swept rectangle -- writing the
        # frame's RGB pixels from numpy cost ~4x as much, and an 8-bit
        # palette source made the ADD blit 4x slower. Over the meter's black
        # face adding gray is the same as fading to white.
        self.smear_origin = (int(sweep_x.min()), int(sweep_y.min()))
        w = int(sweep_x.max()) - self.smear_origin[0] + 1
        h = int(sweep_y.max()) - self.smear_origin[1] + 1
        self.sweep_rx = (sweep_x - self.smear_origin[0]).astype(np.intp)
        self.sweep_ry = (sweep_y - self.smear_origin[1]).astype(np.intp)
        self.sweep_flat = self.sweep_ry * w + self.sweep_rx
        self.smear_buf = np.zeros((h, w), dtype=np.uint32)  # gray * 0x010101 per pixel
        self.smear_surf = pygame.image.frombuffer(self.smear_buf, (w, h), "RGBX")

    def _smear(self, canvas, angles):
        """`angles`: the needle now, then 1, 2, ... frames ago."""
        flat = self.smear_buf.reshape(-1)
        first, last = len(self.sweep_theta), 0
        for k in range(len(angles) - 1):
            start, end = angles[k], angles[k + 1]
            if abs(end - start) < 0.05:
                continue
            # float32 bounds: a Python float would make numpy convert the
            # whole array to float64 on every call (~1ms each).
            s = np.searchsorted(self.sweep_theta, np.float32(min(start, end)))
            e = np.searchsorted(self.sweep_theta, np.float32(max(start, end)))
            if s >= e:
                continue
            age = k + (self.sweep_theta[s:e] - start) / (end - start)  # frames since the needle crossed
            level = (255 * VU_SMEAR_OPACITY * (1 - age / VU_SMEAR_FRAMES)).astype(np.uint32) * 0x010101
            idx = self.sweep_flat[s:e]
            flat[idx] = np.maximum(flat[idx], level)  # a reversal crosses some pixels twice
            first, last = min(first, s), max(last, e)
        if first >= last:
            return
        rx, ry = self.sweep_rx[first:last], self.sweep_ry[first:last]
        area = pygame.Rect(int(rx.min()), int(ry.min()), int(rx.max() - rx.min()) + 1, int(ry.max() - ry.min()) + 1)
        canvas.blit(self.smear_surf, (self.smear_origin[0] + area.x, self.smear_origin[1] + area.y),
                    area, special_flags=pygame.BLEND_ADD)
        flat[self.sweep_flat[first:last]] = 0

    def _blit_needle(self, canvas, needle, angle):
        rotated = pygame.transform.rotozoom(needle, -angle, 1.0)
        t = np.radians(angle)
        center = (self.pivot[0] + self.mid_radius * np.sin(t), self.pivot[1] - self.mid_radius * np.cos(t))
        canvas.blit(rotated, rotated.get_rect(center=(round(center[0]), round(center[1]))))

    def render(self, canvas, raw):
        """`raw` is unused (LampShow's signature) -- reads the analyzer's
        mid-band level instead."""
        now = time.monotonic()
        elapsed = 0.0 if self.last_time is None else min(now - self.last_time, 0.1)
        self.last_time = now
        power = 10 ** ((self.analyzer.midband_db - VU_ZERO_DB) / 10) - 10 ** (VU_GATE_DB / 10)
        drive = np.sqrt(max(0.0, power))
        omega = 2 * np.pi * VU_NATURAL_HZ
        steps = int(np.ceil(elapsed / VU_SUBSTEP))
        for _ in range(steps):
            dt = elapsed / steps
            self.velocity += (omega * omega * (drive - self.deflection)
                              - 2 * VU_DAMPING * omega * self.velocity) * dt
            self.deflection += self.velocity * dt
            # Stop pins: the needle thuds against them rather than bouncing.
            if self.deflection < 0.0:
                self.deflection, self.velocity = 0.0, 0.0
            elif self.deflection > self.max_deflection:
                self.deflection, self.velocity = self.max_deflection, 0.0
        canvas.blit(self.scale, (0, 0))
        angle = self._angle(self.deflection)
        self._smear(canvas, [angle] + self.trail_angles)
        self._blit_needle(canvas, self.needle, angle)
        canvas.blit(self.bezel, self.bezel_rect)
        if self.peak is not None:
            if self.deflection >= 1.0:  # 0 VU, where the red starts
                self.peak_until = now + VU_PEAK_HOLD
            if now < self.peak_until:
                canvas.blit(self.peak, self.peak_rect)
        self.trail_angles = [angle] + self.trail_angles[:VU_SMEAR_FRAMES - 1]


class VizApp:
    def __init__(self):
        settings = load_settings()
        self.settings = settings
        self._quit_requested = False
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

        pygame.init()
        pygame.display.set_mode((FRAME_W, FRAME_H))  # headless (dummy driver)
        self.clock = pygame.time.Clock()

        self.fb = FrameBuffer()

        self.mic = open_capture(settings["device"])

        self.analyzer = SpectrumAnalyzer(
            settings["sensitivity"],
            settings["low_freq"],
            settings["high_freq"],
            settings["treble_boost"],
            settings["noise_gate_db"],
            settings["bass_cut_db"],
            settings["squelch_db"],
            settings["gain_bias"],
            settings["band_offsets"],
            settings["auto_level"],
            settings["silence_db"],
            settings["auto_span_db"],
            settings["room_noise"],
        )
        self.num_bars = self.analyzer.num_bars
        self.draw_w = int(FRAME_W * settings["underscan_scale"])
        # bar_height_scale shrinks only the bar area vertically, on top of
        # underscan_scale -- offset_y (top/bottom margin, used to size and
        # place the title and legend) is derived from the result, so this
        # grows both margins for breathing room without touching font sizes
        # or the horizontal layout.
        self.draw_h = int(FRAME_H * settings["underscan_scale"] * settings["bar_height_scale"])
        self.offset_x = (FRAME_W - self.draw_w) // 2
        self.offset_y = (FRAME_H - self.draw_h) // 2
        self.bar_gap = settings["bar_gap"]
        self.bar_w = self.draw_w / self.num_bars
        self.led_height = settings["led_height"]
        self.led_pitch = settings["led_height"] + settings["led_gap"]
        # LED-matrix-style display: each column is a fixed grid of lit/unlit
        # segments (rungs), not one continuously-scaled rectangle.
        self.total_rungs = max(1, self.draw_h // self.led_pitch)
        self.min_rungs = settings["min_rungs"]

        self.look = settings["look"]
        self.look_index = LOOKS.index(self.look)
        self._rebuild_look_colors()
        # Full-frame artwork looks, lamp shows and needle meters alike --
        # each has .ok and .render(canvas, raw).
        self.art_looks = {name: LampShow(name, spec, self.analyzer.band_centers)
                          for name, spec in LAMP_SHOWS.items()}
        self.art_looks.update({name: VUMeter(name, spec, self.analyzer)
                               for name, spec in VU_METERS.items()})
        self.art_looks.update({name: cls(self.analyzer, FONT_PATH) for name, cls in INSTRUMENT_LOOKS.items()})
        if self.look in self.art_looks and not self.art_looks[self.look].ok:
            self.look_index = 0
            self.look = LOOKS[0]
            self._rebuild_look_colors()

        self.legend_surfaces, self.legend_y, self.legend_font = self._build_legend()
        self.title_surface, self.title_x, self.title_y = self._build_title(self.legend_font)

        self.osd_font = pygame.font.Font(str(FONT_PATH), 36)
        self.option_font = pygame.font.Font(str(FONT_PATH), 32)
        self.about_body_font = pygame.font.Font(str(FONT_PATH), 26)
        self.about_logo = load_about_logo()
        self.about_canvas = None  # built once per BACK press -- see toggle_about()
        self.power_dialog_active = False
        self.power_dialog_selection = 0  # index into POWER_OPTIONS, defaults to NO
        self.pending_power_action = None  # None, "shutdown", or "restart"
        self.pending_exit_code = 0  # 0 or EXIT_GOTO_HOME
        self._rel_accum = {"x": 0, "y": 0}

        self.kbd_devices = find_keyboard_devices()
        self.selector = selectors.DefaultSelector()
        for dev in self.kbd_devices:
            self.selector.register(dev, selectors.EVENT_READ)
            # Exclusive grab (EVIOCGRAB): neither bars.py nor anything else
            # reading raw evdev sees these keys while vizmic runs. Without
            # this, both apps read every keystroke independently and both
            # write to the shared /dev/fb0 -- observed as bars.py's SMPTE
            # pattern flashing on screen for one frame on every Up/Down
            # press when it was left running in the background.
            try:
                dev.grab()
            except OSError as exc:
                print(f"Couldn't grab {dev.path} exclusively: {exc}", file=sys.stderr)

        # Same console-graphics-mode dance as bars.py -- keeps the kernel's
        # text-console layer (cursor, leftover text) from drawing over our
        # framebuffer writes. Paired with the KD_TEXT restore in run().
        self.tty_fd = None
        self.console_graphics_mode = False
        try:
            self.tty_fd = os.open("/dev/tty", os.O_RDWR)
            fcntl.ioctl(self.tty_fd, KDSETMODE, KD_GRAPHICS)
            self.console_graphics_mode = True
        except OSError as exc:
            print(f"Console graphics mode not available: {exc}", file=sys.stderr)

        show_splash(self.fb)

    @staticmethod
    def _fit_font(texts, available_w, available_h, max_size=32, min_size=6):
        """Largest VCR OSD font size at which every string in `texts` fits
        within available_w x available_h. Falls back to min_size if even
        that doesn't fit (better a clipped label than a crash)."""
        for size in range(max_size, min_size - 1, -1):
            candidate = pygame.font.Font(str(FONT_PATH), size)
            widest = max(candidate.size(text)[0] for text in texts)
            if widest <= available_w and candidate.get_height() <= available_h:
                return candidate
        return pygame.font.Font(str(FONT_PATH), min_size)

    def _build_legend(self):
        """Pre-render one frequency-label surface per band, sized to fit
        within a bar column -- static per band (unless the look changes,
        see cycle_look()), so this doesn't re-render text every frame.
        Label color follows the active look: orange for the two
        amplitude-banded looks (hard/gradient), per-band rainbow hue --
        matching the on-LED color for that column -- for the two
        constant-hue-per-column looks (color_off/grey_off).
        """
        labels = [format_freq_label(hz) for hz in self.analyzer.band_centers]
        available_w = self.bar_w - self.bar_gap
        available_h = self.offset_y - 4  # small padding before the frame edge
        font = self._fit_font(labels, available_w, available_h)

        surfaces = []
        for i, label in enumerate(labels):
            color = self.col_on[i] if self.col_on is not None else ORANGE
            surf = font.render(label, True, color)
            x = self.offset_x + int(i * self.bar_w) + (int(self.bar_w - self.bar_gap) - surf.get_width()) // 2
            surfaces.append((surf, x))
        legend_y = self.offset_y + self.draw_h + 4
        return surfaces, legend_y, font

    def _rebuild_look_colors(self):
        """Precomputes the on/off LED colors for the active look, once
        (at startup and again whenever cycle_look() changes it) rather
        than re-deriving them every frame in render()'s hot loop.

        The hard/gradient looks color each rung by its absolute vertical
        position (row_on/row_off, same for every column -- a fixed VU-
        meter-style banding, so a shorter bar's top rungs read as
        whatever color sits at that height, not stretched to always end
        in red). The color_off/grey_off looks instead color each column
        by a constant per-band rainbow hue (col_on/col_off, same for
        every rung in that column) -- only one of the two pairs is set,
        the other is left None so render() knows which mode it's in.
        """
        total = self.total_rungs
        if self.look in ("hard", "gradient"):
            self.row_on = []
            for rung in range(total):
                frac = rung / max(1, total - 1)  # 0 at bottom rung, 1 at top rung
                if self.look == "hard":
                    if frac < 0.5:
                        color = HARD_GREEN
                    elif frac < 0.75:
                        color = HARD_YELLOW
                    else:
                        color = HARD_RED
                else:
                    hue = (1.0 - frac) / 3.0  # green (bottom) -> yellow -> red (top)
                    color = tuple(int(c * 255) for c in hsv_to_rgb(hue, 1.0, 1.0))
                self.row_on.append(color)
            self.row_off = [OFF_GREY] * total
            self.col_on = None
            self.col_off = None
        elif self.look in LAMP_SHOWS or self.look in VU_METERS or self.look in INSTRUMENT_LOOKS:
            self.row_on = self.row_off = self.col_on = self.col_off = None  # see LampShow/VUMeter
        else:
            self.col_on = []
            self.col_off = []
            for i in range(self.num_bars):
                hue = i / self.num_bars
                on = tuple(int(c * 255) for c in hsv_to_rgb(hue, 0.85, 1.0))
                self.col_on.append(on)
                if self.look == "color_off":
                    self.col_off.append(tuple(int(c * 0.2) for c in on))
                else:
                    self.col_off.append(OFF_GREY)
            self.row_on = None
            self.row_off = None

    def cycle_look(self, direction):
        self.look_index = (self.look_index + direction) % len(LOOKS)
        while LOOKS[self.look_index] in self.art_looks and not self.art_looks[LOOKS[self.look_index]].ok:
            self.look_index = (self.look_index + direction) % len(LOOKS)
        self.look = LOOKS[self.look_index]
        print(f"look: {self.look}", file=sys.stderr)
        save_setting("vizmic", "look", self.look)
        self._rebuild_look_colors()
        self.legend_surfaces, self.legend_y, self.legend_font = self._build_legend()

    def _build_title(self, legend_font):
        """Pre-render the title bar, centered in the top margin above the
        bars, at the same point size as the legend labels. Falls back to
        an independently fit size only if the legend's size doesn't
        actually fit up there (narrow underscan margins, tiny num_bars
        making for a big legend font, etc.). Includes the live gain_bias
        readout (2026-08-31), so this isn't just called once at startup
        like the legend -- handle_keycode's Up/Down handlers call this
        again after changing gain_bias, to keep the header in sync."""
        title_text = f"{TITLE_PREFIX} - GAIN {self.analyzer.gain_bias:+.0f} DB"
        available_w = self.draw_w
        available_h = self.offset_y - 8
        font = legend_font
        if font.size(title_text)[0] > available_w or font.get_height() > available_h:
            font = self._fit_font([title_text], available_w, available_h)
        surf = font.render(title_text, True, ORANGE)
        x = self.offset_x + (self.draw_w - surf.get_width()) // 2
        y = (self.offset_y - surf.get_height()) // 2
        return surf, x, y

    def _handle_signal(self, signum, frame):
        self._quit_requested = True

    def toggle_about(self):
        """BACK (2026-09-22) -- shows/hides the ABOUT screen instead of
        quitting. Built once per toggle rather than every frame, since
        its contents can't change while it's up (Up/Down gain changes
        are ignored then). The mic keeps being read underneath so the
        analyzer's auto-gain stays settled."""
        if self.about_canvas is not None:
            self.about_canvas = None
            return
        self._build_about()

    def _build_about(self):
        s = self.settings
        if self.analyzer.auto_level:
            level_rows = [("SILENCE", f"{s['silence_db']:g} DB"),
                          ("SPAN", f"{s['auto_span_db']:g} DB")]
        else:
            level_rows = [("SQUELCH", f"{s['squelch_db']:g} DB"),
                          ("NOISE GATE", f"{s['noise_gate_db']:g} DB")]
        canvas = pygame.Surface((FRAME_W, FRAME_H))
        draw_about_screen(canvas, self.osd_font, self.about_body_font, self.about_logo,
                          f"LOUDNESS {VERSION}", [
                              ("LOOK", self.look.upper().replace("_", " ")),
                              ("AUTO LEVEL", "ON" if self.analyzer.auto_level else "OFF"),
                              ("GAIN BIAS", f"{self.analyzer.gain_bias:+.1f} DB"),
                              *level_rows,
                              ("RANGE", f"{s['low_freq']:g}-{s['high_freq']:g} HZ"),
                              ("MIC", s["device"].upper()),
                          ], selected=ABOUT_AUTO_LEVEL_ROW)
        self.about_canvas = canvas

    def toggle_auto_level(self):
        """LEFT/RIGHT on the ABOUT screen (2026-10-26)."""
        self.analyzer.set_auto_level(not self.analyzer.auto_level)
        print(f"auto_level: {'on' if self.analyzer.auto_level else 'off'}", file=sys.stderr)
        save_setting("vizmic", "auto_level", "on" if self.analyzer.auto_level else "off")
        self._build_about()

    def handle_keycode(self, code):
        # Home is distinct from Menu/Q/Esc -- see menu.py's
        # launch_app() and bars.py's handle_keycode for the full rationale
        # (Home skips the App Menu and jumps straight to Health Monitor).
        # Back toggles ABOUT instead of quitting (2026-09-22); while it's
        # up, only Back/Home/Power/Q/Esc/Menu do anything, plus Left/Right
        # to flip AUTO LEVEL.
        if self.power_dialog_active:
            return self.handle_power_dialog_keycode(code)
        if code in (ecodes.KEY_HOMEPAGE, ecodes.KEY_HOME):
            return "quit_home"
        elif code in (ecodes.KEY_Q, ecodes.KEY_ESC, ecodes.KEY_COMPOSE):
            return "quit"
        elif code == ecodes.KEY_BACK:
            self.toggle_about()
        elif code == ecodes.KEY_POWER:
            self.power_dialog_active = True
            self.power_dialog_selection = 0
        elif self.about_canvas is not None:
            if code in (ecodes.KEY_LEFT, ecodes.KEY_RIGHT):
                self.toggle_auto_level()
            return None
        elif code == ecodes.KEY_UP:
            self.analyzer.gain_bias += 3.0
            print(f"gain_bias: {self.analyzer.gain_bias:+.0f}dB", file=sys.stderr)
            save_setting("vizmic", "gain_bias", self.analyzer.gain_bias)
            self.title_surface, self.title_x, self.title_y = self._build_title(self.legend_font)
        elif code == ecodes.KEY_DOWN:
            self.analyzer.gain_bias -= 3.0
            print(f"gain_bias: {self.analyzer.gain_bias:+.0f}dB", file=sys.stderr)
            save_setting("vizmic", "gain_bias", self.analyzer.gain_bias)
            self.title_surface, self.title_x, self.title_y = self._build_title(self.legend_font)
        elif code == ecodes.KEY_LEFT:
            self.cycle_look(-1)
        elif code == ecodes.KEY_RIGHT:
            self.cycle_look(1)

    def handle_power_dialog_keycode(self, code):
        if code in (ecodes.KEY_LEFT, ecodes.KEY_UP):
            self.power_dialog_selection = (self.power_dialog_selection - 1) % len(POWER_OPTIONS)
        elif code in (ecodes.KEY_RIGHT, ecodes.KEY_DOWN):
            self.power_dialog_selection = (self.power_dialog_selection + 1) % len(POWER_OPTIONS)
        elif code in (ecodes.KEY_ENTER, ecodes.KEY_KPENTER, ecodes.BTN_LEFT, ecodes.BTN_MOUSE):
            choice = POWER_OPTIONS[self.power_dialog_selection]
            if choice == "NO":
                self.power_dialog_active = False
            else:
                return "shutdown" if choice == "YES" else "restart"
        elif code in (ecodes.KEY_ESC, ecodes.KEY_BACK, ecodes.KEY_POWER):
            self.power_dialog_active = False

    def handle_rel_event(self, code, value):
        """Translates the remote's air-mouse-mode movement into the same
        discrete direction presses its keyboard-mode D-pad sends, so
        navigation works no matter which mode the remote happens to be in."""
        if code == ecodes.REL_X:
            axis = "x"
        elif code == ecodes.REL_Y:
            axis = "y"
        else:
            return None
        self._rel_accum[axis] += value
        accum = self._rel_accum[axis]
        if abs(accum) < MOUSE_MOVE_THRESHOLD:
            return None
        self._rel_accum[axis] = 0
        if axis == "x":
            synthetic = ecodes.KEY_RIGHT if accum > 0 else ecodes.KEY_LEFT
        else:
            synthetic = ecodes.KEY_DOWN if accum > 0 else ecodes.KEY_UP
        return self.handle_keycode(synthetic)

    def draw_power_dialog(self, canvas):
        lines = ["ARE YOU SURE YOU WANT", "TO SHUT DOWN?"]
        line_surfs = [self.osd_font.render(line, True, WHITE) for line in lines]
        option_surfs = [
            self.option_font.render(opt, True, BLACK if i == self.power_dialog_selection else ORANGE)
            for i, opt in enumerate(POWER_OPTIONS)
        ]

        pad_x, pad_y, gap = 40, 24, 40
        options_w = sum(s.get_width() for s in option_surfs) + gap * (len(option_surfs) - 1)
        content_w = max(max(s.get_width() for s in line_surfs), options_w)
        content_h = (sum(s.get_height() for s in line_surfs) + 10 * (len(line_surfs) - 1)
                     + 30 + option_surfs[0].get_height())

        box = pygame.Surface((content_w + pad_x * 2, content_h + pad_y * 2))
        box.fill(BLACK)
        pygame.draw.rect(box, ORANGE, box.get_rect(), 3)

        y = pad_y
        for surf in line_surfs:
            box.blit(surf, ((box.get_width() - surf.get_width()) // 2, y))
            y += surf.get_height() + 10
        y += 20

        x = (box.get_width() - options_w) // 2
        for i, surf in enumerate(option_surfs):
            if i == self.power_dialog_selection:
                highlight = pygame.Rect(x - 10, y - 6, surf.get_width() + 20, surf.get_height() + 12)
                pygame.draw.rect(box, ORANGE, highlight)
            box.blit(surf, (x, y))
            x += surf.get_width() + gap

        canvas.blit(box, ((FRAME_W - box.get_width()) // 2, (FRAME_H - box.get_height()) // 2))

    def render(self, levels):
        if self.about_canvas is not None:
            canvas = self.about_canvas.copy()
            if self.power_dialog_active:
                self.draw_power_dialog(canvas)
            self.fb.write_surface(canvas)
            return
        canvas = pygame.Surface((FRAME_W, FRAME_H))
        canvas.fill(BLACK)
        if self.look in self.art_looks:
            look = self.art_looks[self.look]
            look.render(canvas, self.analyzer.raw_levels)
            if self.power_dialog_active:
                self.draw_power_dialog(canvas)
            self.fb.write_surface(canvas, pillarbox=getattr(look, "pillarbox", False))
            return
        canvas.blit(self.title_surface, (self.title_x, self.title_y))
        for i, level in enumerate(levels):
            lit_rungs = max(self.min_rungs, int(level * self.total_rungs))
            x = self.offset_x + int(i * self.bar_w)
            for rung in range(self.total_rungs):
                lit = rung < lit_rungs
                if self.row_on is not None:
                    color = self.row_on[rung] if lit else self.row_off[rung]
                else:
                    color = self.col_on[i] if lit else self.col_off[i]
                y = self.offset_y + self.draw_h - rung * self.led_pitch - self.led_height
                pygame.draw.rect(canvas, color, (x, y, int(self.bar_w - self.bar_gap), self.led_height))
        for surf, x in self.legend_surfaces:
            canvas.blit(surf, (x, self.legend_y))
        if self.power_dialog_active:
            self.draw_power_dialog(canvas)
        self.fb.write_surface(canvas)

    def run(self):
        try:
            running = True
            while running and not self._quit_requested:
                for key, _ in self.selector.select(timeout=0):
                    device = key.fileobj
                    for event in device.read():
                        if event.type == ecodes.EV_KEY and event.value == 1:  # 1 == key down
                            result = self.handle_keycode(event.code)
                        elif event.type == ecodes.EV_REL:
                            result = self.handle_rel_event(event.code, event.value)
                        else:
                            continue
                        if result == "quit":
                            running = False
                        elif result == "quit_home":
                            running = False
                            self.pending_exit_code = EXIT_GOTO_HOME
                        elif result in ("shutdown", "restart"):
                            self.pending_power_action = result
                            running = False
                if not running:
                    break

                samples = self.mic.read_chunk()
                if samples is None:
                    sys.exit("Lost the mic capture stream (arecord exited) -- check `device` in settings.ini")
                if samples.size == 0:
                    # Network mic stalled (NetCapture): hold the analyzer
                    # still and let the display fall dark.
                    self.analyzer.displayed *= 0.85
                    self.analyzer.raw_levels = np.zeros(len(self.analyzer.displayed))
                    self.analyzer.midband_db = FLOOR_DB
                    self.analyzer.last_samples = None
                    levels = self.analyzer.displayed
                else:
                    levels = self.analyzer.update(samples)
                if self.analyzer.room_noise_changed:
                    self.analyzer.room_noise_changed = False
                    save_setting("vizmic", "room_noise",
                                 ",".join(f"{x:.1f}" for x in self.analyzer.noise_db))
                self.render(levels)
                self.clock.tick(TARGET_FPS)
        finally:
            for dev in self.kbd_devices:
                try:
                    dev.ungrab()
                except OSError:
                    pass
            self.mic.close()
            self.fb.close()
            if self.console_graphics_mode:
                fcntl.ioctl(self.tty_fd, KDSETMODE, KD_TEXT)
                os.write(self.tty_fd, b"\033[2J\033[H")  # clear screen, home cursor
            if self.tty_fd is not None:
                os.close(self.tty_fd)
            pygame.quit()

        if self.pending_power_action == "shutdown":
            subprocess.run(["sudo", "shutdown", "-h", "now"])
        elif self.pending_power_action == "restart":
            subprocess.run(["sudo", "shutdown", "-r", "now"])

        sys.exit(self.pending_exit_code)


def main():
    VizApp().run()


if __name__ == "__main__":
    main()
