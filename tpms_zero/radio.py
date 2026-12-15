# SPDX-License-Identifier: GPL-2.0-or-later
"""Přijímač CC1101 přes SPI. Jen příjem: modul neobsahuje žádný vysílací kód.

Čip demoduluje sám a s rychlostí rovnou délce půlbitu plní FIFO holým proudem
bitů (bez hledání synchronizace). Nepotřebujeme tedy měřit hrany na GDO0, což
by Linux u půlbitů po 25–50 µs spolehlivě nestíhal.
"""

import fcntl
import os
import struct
import time

from .decoders import PROFILES

FOSC = 26_000_000

# příkazy a registry CC1101
SRES, SRX, SIDLE, SFRX = 0x30, 0x34, 0x36, 0x3A
IOCFG2, IOCFG0 = 0x00, 0x02
FREQ2 = 0x0D
PARTNUM, VERSION, RSSI, MARCSTATE, RXBYTES = 0x30, 0x31, 0x34, 0x35, 0x3B
FIFO = 0x3F

# Anténní přepínač na M5Stack Cap CC1101: RF_SW0 řídí GPIO14, RF_SW1 je na
# vývodu GDO2 čipu (IOCFG2: 0x2F = trvale 0, 0x6F = trvale 1).
#   315 MHz = (0, 1)   433 MHz = (1, 0)   868/915 MHz = (1, 1)


class RadioError(Exception):
    """Chyba, kterou má vidět uživatel."""


# ───────────────────────────── GPIO (jádro, uAPI v2) ────────────────────────

_GET_LINE = 0xC250B407
_FLAG_OUTPUT = 1 << 3


class OutputLines:
    """Drží GPIO jako výstupy. Přímo přes jádro, bez závislosti na libgpiod."""

    def __init__(self, levels, chip="/dev/gpiochip0"):
        pins = list(levels)
        values = sum(1 << i for i, p in enumerate(pins) if levels[p])
        mask = (1 << len(pins)) - 1
        req = struct.pack("<64I", *(pins + [0] * (64 - len(pins))))
        req += b"tpms-zero".ljust(32, b"\0")
        req += struct.pack("<QI5I", _FLAG_OUTPUT, 1, *[0] * 5)
        req += struct.pack("<IIQQ", 2, 0, values, mask)  # 2 = OUTPUT_VALUES
        req += bytes(9 * 24)
        req += struct.pack("<II5Ii", len(pins), 0, *[0] * 5, 0)
        buf = bytearray(req)
        fd = os.open(chip, os.O_RDWR | os.O_CLOEXEC)
        try:
            fcntl.ioctl(fd, _GET_LINE, buf)
        finally:
            os.close(fd)
        self.fd = struct.unpack_from("<i", buf, 588)[0]

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def _set_rail(name, value):
    """Napájecí větev Zera. Zapisuje, jen když je potřeba změna."""
    path = "/sys/class/leds/%s/brightness" % name
    try:
        with open(path) as f:
            if (f.read().strip() != "0") == bool(value):
                return
        with open(path, "w") as f:
            f.write(str(value))
    except FileNotFoundError:
        return  # jiná verze systému, větev neexistuje
    except PermissionError:
        raise RadioError("Nemám právo zapnout napájení modulu. "
                         "Restartuj Zero po instalaci.")


# ─────────────────────────────── Zapojení modulů ────────────────────────────

# (název, výstupy GPIO, samostatně držený NFC_CS, má anténní přepínač)
HATS = [
    ("M5Stack Cap CC1101", {26: 1, 14: 1}, 22, True),
    ("Pingequa CC1101", {22: 1, 23: 0}, None, False),
]


class CC1101:
    def __init__(self, mhz=433.92):
        self.mhz = mhz
        self.spi = None
        self.lines = []
        self.name = None
        self.version = None
        self.overflows = 0

    # -- připojení --

    def open(self):
        if not os.path.exists("/dev/spidev0.1"):
            raise RadioError("Systém nenabízí /dev/spidev0.1, sběrnice SPI pro modul není zapnutá.")
        try:
            import spidev
        except ImportError:
            raise RadioError("Chybí balík python3-spidev.")
        _set_rail("ext_usb_gpio_fun", 0)
        _set_rail("ext_5v_out", 1)
        denied = False
        for name, levels, nfc_cs, switch in HATS:
            try:
                self.lines.append(OutputLines(self._levels(levels, switch)))
            except PermissionError:
                denied = True
                continue
            except OSError:
                self._release()   # pin drží někdo jiný: tohle zapojení to není
                continue
            if nfc_cs is not None:
                try:              # NFC čip na stejné sběrnici musí mlčet
                    self.lines.append(OutputLines({nfc_cs: 1}))
                except OSError:
                    pass          # drží ho jádro jako CS2, to je v pořádku
            time.sleep(0.2)
            try:
                self.spi = spidev.SpiDev()
                self.spi.open(0, 1)
                self.spi.max_speed_hz = 4_000_000
                self.spi.mode = 0
            except PermissionError:
                denied = True
                self._release()
                continue
            self._strobe(SRES)
            time.sleep(0.01)
            self.version = self._status(VERSION)
            if self._status(PARTNUM) == 0 and self.version in (0x04, 0x14, 0x07, 0x17):
                self.name, self.switch = name, switch
                return self
            self._release()
        if denied:
            raise RadioError("Nemám přístup k SPI nebo GPIO. "
                             "Restartuj Zero po instalaci.")
        raise RadioError("Modul CC1101 neodpovídá. Vypni Zero a zkontroluj, "
                         "jestli je nasazený.")

    def _levels(self, levels, switch):
        if switch and self.mhz < 400:
            return {**levels, 14: 0}
        return levels

    def _release(self):
        if self.spi:
            self.spi.close()
            self.spi = None
        for line in self.lines:
            line.close()
        self.lines = []

    def close(self):
        # 5V větev schválně nevypínáme: s nasazeným modulem by to zaseklo displej.
        if self.spi:
            try:
                self._strobe(SIDLE)
            except OSError:
                pass
        self._release()

    # -- registry --

    def _strobe(self, cmd):
        self.spi.xfer2([cmd])

    def _write(self, reg, *values):
        self.spi.xfer2([reg | (0x40 if len(values) > 1 else 0), *values])

    def _status(self, reg):
        return self.spi.xfer2([reg | 0xC0, 0])[1]

    def alive(self):
        """Odpovídá čip pořád stejně jako při připojení?"""
        return self._status(VERSION) == self.version

    # -- příjem --

    def listen(self, profile):
        self._strobe(SIDLE)
        for reg, value in register_map(profile, self.mhz, self.switch).items():
            self._write(reg, value)
        self._strobe(SFRX)
        self._strobe(SRX)

    def read(self):
        """Vrátí (bajty z FIFO, RSSI v dBm, souvislé?)."""
        rssi = rssi_dbm(self._status(RSSI))
        # Errata CC1101: RXBYTES se může číst uprostřed změny.
        count = self._status(RXBYTES)
        while True:
            again = self._status(RXBYTES)
            if again == count:
                break
            count = again
        if count & 0x80:
            self.overflows += 1
            self._strobe(SIDLE)
            self._strobe(SFRX)
            self._strobe(SRX)
            return b"", rssi, False
        # Errata: FIFO se za příjmu nesmí vyprázdnit úplně.
        n = (count & 0x7F) - 1
        if n <= 0:
            return b"", rssi, True
        return bytes(self.spi.xfer2([FIFO | 0xC0] + [0] * n)[1:]), rssi, True

    def poll_interval(self, profile):
        """FIFO má 64 bajtů; čteme, než se naplní asi ze čtvrtiny."""
        return 16 * 8 * PROFILES[profile][1] / 1e6


def rssi_dbm(raw):
    return (raw - 256 if raw >= 128 else raw) / 2 - 74


def data_rate_registers(baud):
    """Exponent a mantisa pro nejbližší rychlost, kterou čip umí."""
    best = None
    for e in range(16):
        m = round(baud * 2 ** 28 / (FOSC * 2 ** e)) - 256
        if 0 <= m <= 255:
            real = (256 + m) * 2 ** e * FOSC / 2 ** 28
            if best is None or abs(real - baud) < abs(best[2] - baud):
                best = (e, m, real)
    return best


def register_map(profile, mhz, switch=True):
    """Kompletní nastavení čipu pro daný profil."""
    modulation, half_bit, _ = PROFILES[profile]
    fsk = modulation == "FSK"
    e, m, _ = data_rate_registers(1e6 / half_bit)
    word = round(mhz * 1e6 * 65536 / FOSC)
    return {
        IOCFG2: (0x6F if mhz < 400 else 0x2F) if switch else 0x2E,
        IOCFG0: 0x2E,                      # GDO0 nepoužíváme
        0x03: 0x47,                        # FIFOTHR
        0x07: 0x00,                        # PKTCTRL1: žádné adresy ani status
        0x08: 0x02,                        # PKTCTRL0: nekonečný paket do FIFO
        0x0B: 0x06, 0x0C: 0x00,            # mezifrekvence
        FREQ2: word >> 16, 0x0E: word >> 8 & 0xFF, 0x0F: word & 0xFF,
        0x10: 0x60 | e, 0x11: m,           # šířka pásma 270 kHz + rychlost
        0x12: 0x00 if fsk else 0x30,       # 2-FSK / ASK, bez synchronizace
        0x13: 0x00, 0x14: 0x00,
        0x15: 0x45,                        # očekávaný zdvih asi 41 kHz
        0x17: 0x0C, 0x18: 0x18,            # zůstat v příjmu, autokalibrace
        0x19: 0x16 if fsk else 0x14,       # dolaďování kmitočtu jen pro FSK
        0x1A: 0x6E,                        # takt smí ujet o 6 %
        0x1B: 0x07 if fsk else 0x03, 0x1C: 0x40 if fsk else 0x00, 0x1D: 0x91,
        0x21: 0xB6, 0x22: 0x10 if fsk else 0x11,
        0x23: 0xE9, 0x24: 0x2A, 0x25: 0x00, 0x26: 0x1F,
        0x2C: 0x81, 0x2D: 0x35, 0x2E: 0x09,
    }
