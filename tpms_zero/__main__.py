# SPDX-License-Identifier: GPL-2.0-or-later
"""Spuštění: aplikace na displeji, nebo diagnostika v terminálu."""

import argparse
import signal
import sys
import time

from . import __version__


def run_app(demo):
    from .scanner import Scanner
    from .screen import Beeper, Framebuffer, Keyboard
    from .store import Store
    from .ui import App

    screen, keyboard, beeper = Framebuffer(), Keyboard(), Beeper()
    app = App(Store(), lambda source, mhz, keys: Scanner(source, mhz, keys), beeper)
    if demo:
        app.start_radio(demo=True)

    def stop(*_):
        app.running = False
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    last, dirty = 0.0, True
    try:
        while app.running:
            for key in keyboard.wait(0.1):
                app.key(key)
                dirty = True
                if not app.running:
                    break
            dirty |= app.tick()
            now = time.monotonic()
            # Displej sdílí SPI s rádiem, proto se překresluje jen při změně
            # a jednou za sekundu kvůli stáří údajů.
            if app.running and (dirty or now - last >= 1):
                screen.show(app.draw())
                last, dirty = now, False
    finally:
        app.store.save()
        app.scanner.stop()
        beeper.close()


def diagnose(mhz, seconds):
    """Ověří modul a poslouchá. Výstup se dá poslat dál, když něco nejde."""
    from .radio import CC1101, RadioError
    from .scanner import Scanner
    print("TPMS Zero", __version__)
    try:
        radio = CC1101(mhz).open()
    except RadioError as exc:
        print("CHYBA:", exc)
        return 1
    print("Modul: %s, verze čipu 0x%02X" % (radio.name, radio.version))
    for profile in ("FW", "OW"):
        radio.listen(profile)
        start, total, top = time.monotonic(), 0, -130
        while time.monotonic() - start < 1:
            time.sleep(radio.poll_interval(profile))
            data, rssi, _ = radio.read()
            total, top = total + len(data), max(top, rssi)
        from .decoders import PROFILES
        want = 1e6 / PROFILES[profile][1] / 8
        print("%-5s %5d B/s (má být asi %d), RSSI max %.0f dBm, přetečení %d"
              % (profile, total, want, top, radio.overflows))
    radio.close()
    print("Poslouchám %d s…" % seconds)
    scanner, end = Scanner("cc1101", mhz), time.monotonic() + seconds
    try:
        while time.monotonic() < end:
            time.sleep(0.2)
            for event in scanner.poll():
                if event[0] == "hit":
                    h = event[1]
                    print("%-18s %-9s %.2f bar  %s °C  %.0f dBm"
                          % (h["model"], h["id_hex"], h["pressure_bar"], h["temp_c"], h["rssi"]))
                elif event[0] == "signal":
                    print("silný signál %.0f dBm, %d ms, %s" % (event[2], event[3], event[1]))
                elif event[0] == "error":
                    print("CHYBA:", event[1])
                    return 1
    except KeyboardInterrupt:
        pass
    finally:
        scanner.stop()
    return 0


def main():
    p = argparse.ArgumentParser(prog="tpms-zero", description="Tlak v pneumatikách na Cardputeru Zero")
    p.add_argument("--demo", action="store_true", help="simulovaná data, bez rádia")
    p.add_argument("--diag", action="store_true", help="ověřit modul a vypisovat senzory do terminálu")
    p.add_argument("--sekundy", type=int, default=120, help="délka poslechu pro --diag")
    p.add_argument("--mhz", type=float, default=433.92)
    p.add_argument("--dekoduj", metavar="SOUBOR", help="rozebrat uložený záznam")
    p.add_argument("--version", action="version", version=__version__)
    args = p.parse_args()
    if args.dekoduj:
        from .scanner import decode_recording
        for line, h in decode_recording(args.dekoduj):
            print("řádek %d: %s %s %.2f bar %s °C" % (
                line, h["model"], h["id_hex"], h["pressure_bar"], h["temp_c"]))
        return 0
    if args.diag:
        return diagnose(args.mhz, args.sekundy)
    try:
        return run_app(args.demo)
    except Exception:
        # Z menu Zera není vidět terminál, proto i do souboru.
        import os
        import traceback
        from .store import Store
        path = os.path.join(os.path.dirname(Store().path), "chyba.log")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as f:
            f.write(time.strftime("%F %T ") + __version__ + "\n" + traceback.format_exc() + "\n")
        raise


if __name__ == "__main__":
    sys.exit(main())
