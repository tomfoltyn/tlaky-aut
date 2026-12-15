"""Testy bez hardwaru: python3 -m unittest discover -s tests"""
import json
import os
import queue
import random
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from tpms_zero import decoders, demo, radio, scanner, store, ui  # noqa: E402


def noise(rng, n):
    return bytes(rng.getrandbits(1) for _ in range(n))


def bits(text):
    return bytes(int(c) for c in text)


class Decoding(unittest.TestCase):
    cases = [
        ("renault", demo.renault_frame, 0x72A7A4, 231, 19),
        ("citroen", demo.citroen_frame, 0x8ADD48D4, 252.3, 14),
        ("schrader", demo.schrader_frame, 0x3A38B2, 240, 12),
    ]

    def test_frames_in_noise(self):
        rng = random.Random(1)
        for key, build, sensor, kpa, temp in self.cases:
            for _ in range(30):
                stream = noise(rng, rng.randrange(400)) + bits(build(sensor, kpa, temp)) + noise(rng, 300)
                hits = [h for h in decoders.decode(stream, [key]) if h["id"] == sensor]
                self.assertEqual(len(hits), 1, key)
                self.assertAlmostEqual(hits[0]["pressure_kpa"], kpa, delta=1.3)
                self.assertEqual(hits[0]["temp_c"], temp)

    def test_inverted_fsk(self):
        frame = bits(demo.renault_frame(5, 200, 20)).translate(decoders._INVERT)
        self.assertEqual(decoders.decode(frame + bytes(50), ["renault"])[0]["id"], 5)

    def test_damaged_frame_is_rejected(self):
        frame = demo.renault_frame(0x72A7A4, 231, 19)
        at = 60
        bad = frame[:at] + ("10" if frame[at:at + 2] == "01" else "01") + frame[at + 2:]
        self.assertEqual(decoders.decode(bits(bad) + bytes(50), ["renault"]), [])

    def test_noise_gives_nothing(self):
        rng = random.Random(2)
        keys = [k for k in decoders.BY_KEY if k not in decoders.EXPLICIT_ONLY]
        self.assertEqual(decoders.decode(noise(rng, 300000), keys), [])


class Streaming(unittest.TestCase):
    def test_each_frame_once_whatever_the_chunks(self):
        rng = random.Random(3)
        data = b""
        for i in range(40):
            data += demo.pack(demo.renault_frame(100 + i, 220, 20)) + rng.randbytes(rng.randrange(5, 90))
        for size in (1, 7, 33, 500):
            s = scanner.StreamDecoder(["renault"])
            ids = []
            for i in range(0, len(data), size):
                ids += [h["id"] for h in s.feed(data[i:i + size])]
            ids += [h["id"] for h in s.feed(b"", flush=True)]
            self.assertEqual(ids, list(range(100, 140)), size)

    def test_plan(self):
        self.assertEqual(scanner.plan(["renault"]), [("F52", ["renault"])])
        self.assertEqual([p for p, _ in scanner.plan(None)],
                         ["FW", "OW", "FW", "OW", "F100", "FW", "OW", "FW", "OW", "F120"])
        self.assertNotIn("tyreguard", dict(scanner.plan(None))["OW"])
        # Škoda: dvě rychlosti, ale žádné přepínání
        self.assertEqual(scanner.plan(["bmw", "hyundai_vdo"]), [("FW", ["bmw", "hyundai_vdo"])])

    def test_wide_stream_reports_each_frame_once(self):
        rng = random.Random(8)
        data = b""
        for i in range(30):
            frame = demo.renault_frame(500 + i, 220, 20)
            data += demo.pack(demo.stretch(frame, 52)) + rng.randbytes(rng.randrange(20, 200))
        for size in (9, 128, 700):
            s = scanner.StreamDecoder(["renault", "bmw"], "FW")
            ids = []
            for i in range(0, len(data), size):
                ids += [h["id"] for h in s.feed(data[i:i + size])]
            ids += [h["id"] for h in s.feed(b"", flush=True)]
            self.assertEqual(ids, list(range(500, 530)), size)

    def test_strong_signals_are_remembered(self):
        w = scanner.SignalWatch()
        items = []
        for i in range(200):
            rssi = -50 if 50 <= i < 54 or 100 <= i < 140 else -100
            item = w.feed(i * 0.003, "FW", b"x", rssi, -101)
            if item:
                items.append(item["ms"])
        self.assertEqual(items, [9, 117])
        self.assertFalse(w.recent[0]["spike"])
        for i in range(20):
            w.feed(9 + i * 0.003, "FW", b"x", -60 if i == 3 else -100, -101)
        self.assertEqual(len(w.spikes), 1)      # jediné měření je rušení
        self.assertEqual(len(w.recent), 2)

    def test_background_worker(self):
        worker, out = scanner.Background(), queue.Queue()
        worker.push(lambda: out.put(1))
        self.assertEqual(out.get(timeout=2), 1)
        worker.push(lambda: 1 / 0)
        worker.thread.join(2)
        with self.assertRaises(ZeroDivisionError):
            worker.push(lambda: None)

    def run_loop(self, commands, keys=None, limit=200):
        """Pustí smyčku s virtuálním časem."""
        now = [0.0]

        def sleep(s):
            now[0] += s
            if now[0] > limit:
                cmd.put(("stop",))
        cmd, events = queue.Queue(), queue.Queue()
        for c in commands:
            cmd.put(c)
        fake = demo.DemoRadio(seed=4, clock=lambda: now[0])
        scanner.run(fake, keys, events, cmd, clock=lambda: now[0], sleep=sleep)
        return list(events.queue)

    def test_loop_finds_all_demo_sensors(self):
        ids = [e[1]["id"] for e in self.run_loop([]) if e[0] == "hit"]
        self.assertEqual({i for i in ids if ids.count(i) > 1}, {s[2] for s in demo.DemoRadio.SENSORS})

    def test_lost_module_is_reported(self):
        radio = demo.DemoRadio(seed=1)
        radio.alive = mock.Mock(side_effect=[True, False, True] + [False] * 9)
        now = [0.0]

        def sleep(s):
            now[0] += s
        with self.assertRaises(ConnectionError):
            scanner.run(radio, None, queue.Queue(), queue.Queue(), lambda: now[0], sleep)
        self.assertEqual(radio.alive.call_count, 6)   # jeden výpadek nevadí

    def test_recording_can_be_decoded_again(self):
        path = os.path.join(tempfile.mkdtemp(), "r.jsonl")
        events = self.run_loop([("record", path, 60)], limit=80)
        self.assertTrue([e for e in events if e[0] == "recorded" and e[2] > 0])
        self.assertIn(0x72A7A4, {h["id"] for _, h in scanner.decode_recording(path)})


class Chip(unittest.TestCase):
    def test_registers(self):
        for profile, (_, half, _) in decoders.PROFILES.items():
            for mhz in (315.0, 433.92):
                r = radio.register_map(profile, mhz)
                self.assertTrue(all(0 <= v <= 255 for v in r.values()))
                word = r[0x0D] << 16 | r[0x0E] << 8 | r[0x0F]
                self.assertAlmostEqual(word * 26 / 65536, mhz, delta=0.001)
                baud = (256 + r[0x11]) * 2 ** (r[0x10] & 15) * 26e6 / 2 ** 28
                self.assertAlmostEqual(baud * half / 1e6, 1, delta=0.005)
                self.assertEqual(r[0], 0x6F if mhz < 400 else 0x2F)
        self.assertEqual(radio.rssi_dbm(0x80), -138)

    def open_with(self, denied_pins=(), chip_at=0, mhz=433.92):
        """Simuluje SPI: čip odpovídá jen u zapojení číslo chip_at."""
        tried = []

        class Lines:
            def __init__(self, levels):
                if set(levels) & set(denied_pins):
                    raise OSError(16, "busy")
                tried.append(levels)

            def close(self):
                pass

        class Spi:
            def open(self, *a):
                self.alive = any(radio.HATS[chip_at][1].keys() == t.keys() for t in tried[-2:])

            def xfer2(self, d):
                if d[0] == 0x31 | 0xC0 and self.alive:
                    return [0, 0x14]
                return [0] * len(d)

            def close(self):
                pass
        with mock.patch.object(radio, "OutputLines", Lines), \
                mock.patch.object(radio, "_set_rail"), mock.patch.object(radio.time, "sleep"), \
                mock.patch.object(radio.os.path, "exists", return_value=True), \
                mock.patch.dict(sys.modules, spidev=mock.Mock(SpiDev=Spi)):
            return radio.CC1101(mhz).open(), tried

    def test_detects_both_hats(self):
        self.assertEqual(self.open_with()[0].name, "M5Stack Cap CC1101")
        # U Pingequa drží GPIO14 jádro jako chip select.
        self.assertEqual(self.open_with({14}, 1)[0].name, "Pingequa CC1101")
        self.assertEqual(self.open_with(mhz=315.0)[1][0], {26: 1, 14: 0})

    def test_fifo_errata(self):
        chip = radio.CC1101()
        replies = {0x34: [200], 0x3B: [9, 10, 10]}

        class Spi:
            def xfer2(self, d):
                reg = d[0] & 0x3F
                if reg in replies and len(d) == 2:
                    return [0, replies[reg].pop(0)]
                return [0] + [7] * (len(d) - 1)
        chip.spi = Spi()
        data, rssi, ok = chip.read()
        self.assertEqual((len(data), rssi, ok), (9, -102, True))
        replies.update({0x34: [200], 0x3B: [0xC0, 0xC0]})
        self.assertEqual(chip.read()[2], False)
        self.assertEqual(chip.overflows, 1)


class FakeScanner:
    def __init__(self, source, mhz, keys):
        self.events, self.keys = [("ready", source)], keys
        self.recorded = None

    def poll(self):
        out, self.events = self.events, []
        return out

    def set_keys(self, keys):
        self.keys = keys

    def record(self, path, seconds):
        self.recorded = path

    def stop(self):
        pass


def hit(sensor, bar=2.3, key="renault"):
    return ("hit", {"key": key, "id": sensor, "id_hex": "%08X" % sensor, "model": "Renault",
                    "pressure_bar": bar, "temp_c": 20, "rssi": -60})


class Display(unittest.TestCase):
    def test_only_changed_rows_are_written(self):
        from PIL import Image
        from tpms_zero.screen import Framebuffer
        fb = Framebuffer.__new__(Framebuffer)
        fb.w, fb.h, fb.stride, fb.shown = 320, 170, 640, None
        writes = []

        class Memory:
            def __setitem__(self, where, what):
                writes.append(where.start // 640)
        fb.mem = Memory()
        image = Image.new("RGB", (320, 170))
        fb.show(image)
        self.assertEqual(len(writes), 170)
        writes.clear()
        fb.show(image)
        image.putpixel((5, 99), (255, 255, 255))
        fb.show(image)
        self.assertEqual(writes, [99])


class Application(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "auta.json")
        self.now = 1000.0
        self.beeps = mock.Mock()
        self.app = self.make()

    def make(self):
        return ui.App(store.Store(self.path), FakeScanner, self.beeps, clock=lambda: self.now)

    def send(self, *events):
        self.app.scanner.events += events
        self.app.tick()
        self.app.draw()

    def press(self, *keys):
        for k in keys:
            self.app.key(k)
            if self.app.running:
                self.app.draw()

    def assign_all(self):
        self.press("s")
        for i in range(4):
            self.send(hit(i + 1), hit(i + 1))
            self.app.selected = ("renault", i + 1)
            self.press("enter", str(i + 1))
        self.press("esc")

    def test_module_indicator(self):
        self.assertEqual(self.app.module_state()[0], "hledám modul")
        self.app.tick()
        self.assertEqual(self.app.module_state()[0], "modul připojen")
        self.send(("error", "Modul přestal odpovídat."))
        self.assertTrue(self.app.error)
        self.press("enter")
        self.assertEqual(self.app.module_state()[0], "hledám modul")

    def test_unknown_signal_is_shown(self):
        self.press("s")
        self.send(("signal", "FW", -46, 9))
        self.now += 1
        self.assertIn("senzor", self.app.unknown_signal()[1])
        self.app.draw()
        self.send(("signal", "FW", -46, 300))
        self.now += 1
        self.assertIn("klíč", self.app.unknown_signal()[1])
        self.send(hit(3))
        self.assertIsNone(self.app.unknown_signal())

    def test_assign_persist_and_listen_only_to_own(self):
        self.assign_all()
        self.assertEqual({w: s["id"] for w, s in self.app.store.car["wheels"].items()},
                         {"LP": 1, "PP": 2, "LZ": 3, "PZ": 4})
        self.assertEqual(self.app.scanner.keys, ["renault"])
        self.assertEqual(len(self.make().store.car["wheels"]), 4)

    def test_single_frame_is_not_trusted(self):
        self.press("s")
        self.send(hit(9))
        self.press("enter")
        self.assertIsNone(self.app.picking)
        self.send(hit(9))
        self.press("enter")
        self.assertIsNotNone(self.app.picking)

    def test_cursor_follows_sensor_when_order_changes(self):
        self.press("s")
        self.send(hit(1), hit(1))
        strong = hit(2)
        strong[1]["rssi"] = -30
        self.send(strong, strong)
        self.assertEqual(self.app.nearby.list()[0]["id"], 2)
        self.press("enter")
        self.assertEqual(self.app.picking["id"], 1)

    def test_strangers_expire_and_are_never_saved(self):
        self.send(hit(77), hit(77))
        self.app.store.save()
        with open(self.path) as f:
            self.assertNotIn("77", json.dumps(json.load(f)["cars"]))
        self.now += 181
        self.assertEqual(self.app.nearby.list(), [])

    def test_alarm_once_per_drop(self):
        self.assign_all()
        self.send(hit(1, 1.8), hit(1, 1.8))
        self.assertEqual(self.beeps.beep.call_count, 1)
        self.assertEqual(self.app.store.status("LP"), "low")
        self.send(hit(1, 2.3), hit(1, 1.7))
        self.assertEqual(self.beeps.beep.call_count, 2)

    def test_limits(self):
        self.assign_all()
        for bar, want in ((1.95, "low"), (1.96, "ok"), (2.99, "ok"), (3.0, "high")):
            self.app.store.car["wheels"]["LP"]["bar"] = bar
            self.assertEqual(self.app.store.status("LP"), want, bar)

    def test_moving_sensor_between_wheels(self):
        self.assign_all()
        self.press("s")
        self.app.selected = ("renault", 1)
        self.press("enter", "4")
        self.assertEqual({w: s["id"] for w, s in self.app.store.car["wheels"].items()},
                         {"PP": 2, "LZ": 3, "PZ": 1})

    def test_cars(self):
        self.press("a", "down", "enter", *"Fox czX", "backspace", "enter")
        self.assertEqual(self.app.store.car["name"], "Fox cz")   # f, x, z, c jsou tu písmena
        self.press("esc", "a", "backspace", "enter")
        self.assertEqual([c["name"] for c in self.app.store.cars], ["Moje auto"])
        self.press("backspace")
        self.assertEqual(len(self.app.store.cars), 1)

    def test_settings_and_every_row(self):
        self.press("n")
        for _ in range(6):
            self.press("right", "left", "right", "down")
        self.press("esc")
        self.assertEqual(self.app.store.car["front"], 2.35)
        self.assertEqual(self.app.store.settings["mhz"], 315.0)

    def test_demo_does_not_touch_real_cars(self):
        self.assign_all()
        self.app.quit()
        with open(self.path) as f:
            before = f.read()
        app = self.app = self.make()
        self.send(("error", "Modul CC1101 neodpovídá."))
        self.press("d", "a", "down", "enter", "x", "enter", "esc")
        app.quit()
        with open(self.path) as f:
            self.assertEqual(f.read(), before)

    def test_damaged_file_is_kept_aside(self):
        with open(self.path, "w") as f:
            f.write("{nesmysl")
        app = self.make()
        self.assertEqual(len(app.store.cars), 1)
        self.assertTrue(os.path.exists(self.path + ".poskozeny"))

    def test_random_keys_never_crash(self):
        rng = random.Random(5)
        keys = ["up", "down", "left", "right", "enter", "esc", "backspace", *"sanrpd1234fxzc é"]
        for _ in range(6000):
            if not self.app.running:
                self.app = self.make()
            if rng.random() < 0.3:
                self.send(hit(rng.randrange(12), rng.uniform(0, 4)))
            if rng.random() < 0.01:
                self.send(("error", "Test chyby rádia " * 4))
            self.now += rng.random() * 4
            self.press(rng.choice(keys))


if __name__ == "__main__":
    unittest.main()
