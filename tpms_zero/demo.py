# SPDX-License-Identifier: GPL-2.0-or-later
"""Simulovaný přijímač: skládá skutečné rámce a posílá je stejnou cestou."""

import random
import time

from . import decoders as d
from .decoders import PROFILES, WIDE


def manchester(data, bits=None):
    text = "".join(format(v, "08b") for v in data)[:bits]
    return "".join("10" if c == "1" else "01" for c in text)


def renault_frame(sensor, kpa, temp, flags=0x36):
    raw = round(kpa / 0.75)
    b = [flags << 2 | raw >> 8, raw & 0xFF, temp + 30,
         sensor & 0xFF, sensor >> 8 & 0xFF, sensor >> 16, 0xFF, 0xFF]
    b.append(d._crc8(b, 8, 0, 7))
    return "01" * 12 + "0110" + manchester(b)


def citroen_frame(sensor, kpa, temp):
    b = [0xD2, *sensor.to_bytes(4, "big"), 0x01, round(kpa / 1.364), temp + 50, 14]
    x = 0
    for v in b[1:]:
        x ^= v
    return "01" * 14 + "0110" + manchester(b + [x])


def schrader_frame(sensor, kpa, temp):
    b = [0xF7, 0x00 | sensor >> 24, sensor >> 16 & 0xFF, sensor >> 8 & 0xFF,
         sensor & 0xFF, round(kpa / 2.5), temp + 50]
    b.append(d._crc8(b, 7, 0xF0, 0x07))
    b[0] &= 0x3F                # tak začíná rámec ve vzduchu; CRC počítá s 0xF_
    return "1111010101" + manchester(b)


def stretch(half_bits, te, step=25.5):
    """Tentýž rámec, jak ho uvidí rychlejší vzorkování."""
    count = int(len(half_bits) * te / step)
    return "".join(half_bits[int(i * step / te)] for i in range(count))


def pack(half_bits):
    half_bits += "0" * (-len(half_bits) % 8)
    return int(half_bits, 2).to_bytes(len(half_bits) // 8, "big")


class DemoRadio:
    name = "demo"
    tail = None
    overflows = 0

    # (profil, sestavení rámce, ID, tlak kPa, teplota, síla, perioda s)
    SENSORS = [
        ("F52", renault_frame, 0x72A7A4, 231, 19, -52, 5),
        ("F52", renault_frame, 0x72A81C, 228, 20, -55, 6),
        ("F52", renault_frame, 0x72B033, 234, 17, -58, 7),
        ("F52", renault_frame, 0x72B0E1, 183, 16, -60, 6),
        ("F52", citroen_frame, 0x8ADD48D4, 252, 14, -83, 11),
        ("O120", schrader_frame, 0x3A38B2, 240, 12, -88, 13),
    ]

    def __init__(self, seed=None, clock=time.monotonic):
        self.rng = random.Random(seed)
        self.clock = clock
        start = clock()
        self.due = [start + 0.5 + i * 0.7 for i in range(len(self.SENSORS))]

    def listen(self, profile):
        self.profile = profile
        self.last = self.clock()

    def poll_interval(self, profile):
        return 0.03

    def read(self):
        now = self.clock()
        count = int((now - self.last) * 1e6 / PROFILES[self.profile][1] / 8)
        self.last = now
        # Série rámců trvá déle než jedno čtení, proto síla chvíli doznívá.
        rssi = self.tail if self.tail else -98 + self.rng.random() * 3
        self.tail = None
        out = self.rng.randbytes(max(count, 1))
        for i, (profile, build, sensor, kpa, temp, level, period) in enumerate(self.SENSORS):
            heard = profile == self.profile or profile in WIDE.get(self.profile, ())
            if heard and now >= self.due[i]:
                self.due[i] = now + period * self.rng.uniform(0.8, 1.2)
                kpa += self.rng.uniform(-1, 1)
                frame = build(sensor, kpa, temp)
                if profile != self.profile:
                    frame = stretch(frame, PROFILES[profile][1])
                for _ in range(3):
                    out += pack(frame) + self.rng.randbytes(20)
                rssi = self.tail = level + self.rng.uniform(-2, 2)
        return out, rssi, True

    def alive(self):
        return True

    def close(self):
        pass
