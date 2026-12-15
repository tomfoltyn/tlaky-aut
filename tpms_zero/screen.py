# SPDX-License-Identifier: GPL-2.0-or-later
"""Displej (framebuffer RGB565) a klávesnice (evdev) Cardputeru Zero."""

import fcntl
import glob
import math
import mmap
import os
import select
import shutil
import struct
import subprocess
import tempfile
import wave

WIDTH, HEIGHT = 320, 170


def to_rgb565(image):
    import numpy as np
    a = np.asarray(image, dtype=np.uint16)
    return ((a[..., 0] >> 3 << 11) | (a[..., 1] >> 2 << 5) | a[..., 2] >> 3).astype("<u2")


class Framebuffer:
    def __init__(self, device=None):
        device = device or os.environ.get("APPLAUNCH_LINUX_FBDEV_DEVICE") or self._find()
        fd = os.open(device, os.O_RDWR)
        try:
            var = bytearray(160)
            fcntl.ioctl(fd, 0x4600, var)           # FBIOGET_VSCREENINFO
            self.w, self.h = struct.unpack_from("2I", var, 0)
            self.bpp = struct.unpack_from("I", var, 24)[0]
            fix = bytearray(80)
            fcntl.ioctl(fd, 0x4602, fix)           # FBIOGET_FSCREENINFO
            size = struct.unpack_from("I", fix, 24)[0]
            self.stride = struct.unpack_from("I", fix, 48)[0]
            if self.bpp != 16:
                raise OSError("displej má %d bitů na bod, čekal jsem 16" % self.bpp)
            self.mem = mmap.mmap(fd, size)
            self.shown = None
        finally:
            os.close(fd)

    @staticmethod
    def _find():
        """Displej Zera; fb0 může být HDMI, proto podle rozměru."""
        for path in sorted(glob.glob("/sys/class/graphics/fb*")):
            try:
                with open(path + "/virtual_size") as f:
                    if f.read().strip() == "%d,%d" % (WIDTH, HEIGHT):
                        return "/dev/" + os.path.basename(path)
            except OSError:
                pass
        return "/dev/fb0"

    def show(self, image):
        data = to_rgb565(image)
        h, w = min(self.h, data.shape[0]), min(self.w, data.shape[1])
        # Jen změněné řádky: přenos na displej ruší rádio na stejné sběrnici.
        for y in range(h):
            if self.shown is not None and (data[y] == self.shown[y]).all():
                continue
            start = y * self.stride
            self.mem[start:start + w * 2] = data[y, :w].tobytes()
        self.shown = data


# Bez Fn posílají šipkové klávesy písmena, proto se F/X/Z/C berou jako šipky.
ARROWS = {"f": "up", "x": "down", "z": "left", "c": "right"}


class Keyboard:
    def __init__(self):
        from evdev import InputDevice, ecodes, list_devices
        self.codes = ecodes
        self.devices = []
        self.shift = False
        for path in list_devices():
            device = InputDevice(path)
            caps = device.capabilities()
            keys = caps.get(ecodes.EV_KEY, [])
            if ecodes.KEY_ESC in keys and ecodes.KEY_A in keys and ecodes.EV_REL not in caps:
                self.devices.append(device)
            else:
                device.close()
        if not self.devices:
            raise OSError("nenašel jsem klávesnici")

    def wait(self, timeout):
        """Vrací seznam stisků: 'up', 'enter', 'esc', 'backspace' nebo znak."""
        ready, _, _ = select.select(self.devices, [], [], timeout)
        out = []
        for device in ready:
            for event in device.read():
                if event.type != self.codes.EV_KEY:
                    continue
                name = self.codes.KEY[event.code] if event.code in self.codes.KEY else ""
                names = name if isinstance(name, (list, tuple)) else [name]
                if any(n in ("KEY_LEFTSHIFT", "KEY_RIGHTSHIFT") for n in names):
                    self.shift = event.value != 0
                elif event.value:
                    key = translate(names[0], self.shift)
                    if key:
                        out.append(key)
        return out


def translate(name, shift=False):
    name = name.replace("KEY_", "").lower()
    special = {"up": "up", "down": "down", "left": "left", "right": "right",
               "enter": "enter", "kpenter": "enter", "esc": "esc",
               "backspace": "backspace", "space": " ", "minus": "-", "dot": ".",
               "delete": "backspace"}
    if name in special:
        return special[name]
    if len(name) == 1:
        return name.upper() if shift else name
    return None


class Beeper:
    """Dvojité pípnutí přes aplay. Když zvuk nejde, nic se neděje."""

    def __init__(self):
        self.player = shutil.which("aplay")
        self.file = None

    def beep(self):
        if not self.player:
            return
        if not self.file:
            rate = 22050
            samples = bytearray()
            for i in range(int(rate * 0.45)):
                t = i / rate
                on = t < 0.15 or 0.25 < t < 0.40
                samples += struct.pack("<h", int(14000 * math.sin(2 * math.pi * 1760 * t)) if on else 0)
            fd, self.file = tempfile.mkstemp(suffix=".wav")
            os.close(fd)
            with wave.open(self.file, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(rate)
                w.writeframes(bytes(samples))
        subprocess.Popen([self.player, "-q", self.file],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def close(self):
        if self.file:
            os.unlink(self.file)
