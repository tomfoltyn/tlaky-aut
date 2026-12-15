# SPDX-License-Identifier: GPL-2.0-or-later
"""Obrazovky a ovládání. Nezávisí na hardwaru, takže se dá celé testovat."""

import os
import time
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

from .screen import ARROWS, HEIGHT, WIDTH
from .store import BRANDS, WHEEL_NAMES, WHEELS, Nearby, age_text, new_car

BG = (11, 15, 20)
PANEL = (24, 32, 41)
LINE = (46, 58, 70)
TEXT = (236, 241, 244)
DIM = (143, 158, 170)
AMBER = (255, 184, 28)
RED = (255, 92, 77)
GREEN = (96, 211, 148)

FONTS = os.path.join(os.path.dirname(__file__), "fonts")
STALE = 15 * 60


@lru_cache(None)
def font(size, weight="text"):
    name = {"text": "BarlowSemiCondensed-Medium", "bold": "BarlowCondensed-SemiBold",
            "num": "BarlowCondensed-Medium"}[weight]
    return ImageFont.truetype(os.path.join(FONTS, name + ".ttf"), size)


def number(value):
    return "–" if value is None else ("%.2f" % value).replace(".", ",")


def clip(draw, text, fnt, width):
    if draw.textlength(text, font=fnt) <= width:
        return text
    while text and draw.textlength(text + "…", font=fnt) > width:
        text = text[:-1]
    return text.rstrip() + "…"


class App:
    """Stav aplikace. `key()` zpracuje klávesu, `draw()` vrátí obrázek."""

    def __init__(self, store, make_scanner, beeper=None, clock=time.time, record_dir=None):
        self.store, self.make_scanner, self.beeper = store, make_scanner, beeper
        self.clock = clock
        self.record_dir = record_dir or os.path.dirname(store.path)
        self.nearby = Nearby(clock)
        self.page, self.cursor = "overview", 0
        self.running = True
        self.scanner, self.demo = None, False
        self.error, self.radio_name, self.signal = None, None, None
        self.strong = None          # poslední silný signál (dBm, ms, čas)
        self.last_hit = 0
        self.alarmed = {}
        self.note, self.note_until = None, 0
        self.edit = None            # (text, co s ním po Enteru)
        self.selected = None        # (dekodér, ID) pod kurzorem ve skenu
        self.picking = None         # senzor, kterému se vybírá kolo
        self.confirm = None         # (otázka, akce)
        if store.warning:
            self.say(store.warning, 6)
        self.start_radio()

    # ───────────── rádio ─────────────

    def start_radio(self, demo=False):
        if self.scanner:
            self.scanner.stop()
        if demo:
            # Demo nesmí přepsat skutečná auta: pracuje jen s kopií v paměti.
            from .store import Store
            self.store = Store(os.path.join(self.record_dir, "demo", "auta.json"))
            self.store.save = lambda: None
            self.store.cars, self.store.active = [new_car("Demo auto")], 0
            for wheel, sensor in zip(WHEELS, (0x72A7A4, 0x72A81C, 0x72B033, 0x72B0E1)):
                self.store.car["wheels"][wheel] = {
                    "key": "renault", "id": sensor, "model": "Renault",
                    "bar": None, "temp": None, "time": None}
        self.demo, self.error, self.radio_name, self.signal = demo, None, None, None
        self.nearby = Nearby(self.clock)
        self.scanner = self.make_scanner("demo" if demo else "cc1101",
                                         self.store.settings["mhz"], self.wanted_keys())

    def wanted_keys(self):
        if self.page == "scan":
            # Ve skenu hledáme podle značky, i když už auto všechna kola má.
            brand = BRANDS[self.store.car["brand"]][1]
            return None if brand is None or self.demo else sorted(brand)
        return self.store.decoder_keys()

    def tick(self):
        """Zpracuje zprávy z rádia. Vrací True, když se má překreslit."""
        changed = False
        for event in self.scanner.poll():
            kind = event[0]
            changed = True
            if kind == "ready":
                self.radio_name = event[1]
            elif kind == "error":
                self.error = event[1]
            elif kind == "state":
                self.signal = event[1:]
                changed = self.page == "scan"
            elif kind == "signal":
                self.strong = (event[2], event[3], self.clock())
            elif kind == "recorded":
                if event[2]:
                    self.say("Uloženo %d signálů do záznamu" % event[2], 5)
                else:
                    self.say("Žádný signál, nic se neuložilo", 5)
            elif kind == "hit":
                self.on_hit(event[1])
        if self.note and self.clock() > self.note_until:
            self.note, changed = None, True
        return changed

    def on_hit(self, hit):
        self.last_hit = self.clock()
        known = self.store.wheel_of(hit["key"], hit["id"])
        hit = self.nearby.add(hit, trusted=bool(known))
        wheel = self.store.update(hit)
        if not wheel:
            return
        state = self.store.status(wheel)
        if state == "low" and self.alarmed.get(wheel) != "low":
            if self.beeper and self.store.settings["beep"]:
                self.beeper.beep()
        self.alarmed[wheel] = state

    def say(self, text, seconds=3):
        self.note, self.note_until = text, self.clock() + seconds

    def go(self, page, cursor=0):
        self.page, self.cursor, self.selected = page, cursor, None
        self.scanner.set_keys(self.wanted_keys())

    def quit(self):
        self.store.save()       # poslední naměřené hodnoty
        self.scanner.stop()
        self.running = False

    # ───────────── klávesy ─────────────

    def key(self, key):
        if self.edit:
            return self.key_edit(key)
        key = ARROWS.get(key.lower(), key.lower())
        if self.confirm:
            if key in ("enter", "a"):
                action = self.confirm[1]
                self.confirm = None
                action()
            elif key in ("esc", "n", "backspace"):
                self.confirm = None
            return
        if self.error:
            if key == "d":
                self.start_radio(demo=True)
            elif key == "enter":
                self.start_radio()
            elif key == "esc":
                self.quit()
            return
        getattr(self, "key_" + self.page)(key)

    def key_edit(self, key):
        text, done = self.edit
        if key == "enter":
            self.edit = None
            if text.strip():
                done(text.strip())
        elif key == "esc":
            self.edit = None
        elif key == "backspace":
            self.edit = (text[:-1], done)
        elif len(key) == 1 and len(text) < 18:
            self.edit = (text + key, done)

    def key_overview(self, key):
        if key == "esc":
            self.quit()
        elif key in ("s", "enter"):
            self.go("scan")
        elif key == "a":
            self.go("cars", self.store.active)
        elif key == "n":
            self.go("settings")
        elif key in ("left", "right") and len(self.store.cars) > 1:
            step = 1 if key == "right" else -1
            self.select_car((self.store.active + step) % len(self.store.cars))

    def select_car(self, index):
        self.store.active = index
        self.alarmed = {}
        self.store.save()
        self.scanner.set_keys(self.wanted_keys())

    def key_scan(self, key):
        sensors = self.sensors()
        if self.picking:
            if key in ("esc", "backspace"):
                self.picking = None
                return
            choice = {"1": 0, "2": 1, "3": 2, "4": 3}.get(key)
            if choice is None and key in ("up", "down", "left", "right"):
                self.wheel_cursor ^= 2 if key in ("up", "down") else 1
            elif choice is None and key == "enter":
                choice = self.wheel_cursor
            if choice is not None:
                wheel = WHEELS[choice]
                self.store.assign(wheel, self.picking)
                self.say("Uloženo: " + WHEEL_NAMES[wheel])
                self.picking = None
            return
        if key == "esc":
            self.go("overview")
        elif key in ("up", "down"):
            self.move(key, len(sensors))
            self.selected = None
            self.sensors()
        elif key == "enter" and sensors:
            chosen = sensors[self.cursor]
            if chosen["sure"]:
                self.picking = chosen
                wheel = self.store.wheel_of(chosen["key"], chosen["id"])
                free = [w for w in WHEELS if w not in self.store.car["wheels"]]
                self.wheel_cursor = WHEELS.index(wheel or (free or WHEELS)[0])
            else:
                self.say("Zachycen jen jednou, počkej na další vysílání")
        elif key == "r" and not self.demo:
            os.makedirs(self.record_dir, exist_ok=True)
            name = time.strftime("zaznam-%Y%m%d-%H%M%S.jsonl")
            self.scanner.record(os.path.join(self.record_dir, name), 60)
            self.say("Nahrávám silné signály, 60 s", 60)

    def sensors(self):
        """Senzory v okolí; kurzor drží vybraný senzor, i když se pořadí změní."""
        found = self.nearby.list()
        ids = [(s["key"], s["id"]) for s in found]
        if self.selected in ids:
            self.cursor = ids.index(self.selected)
        self.cursor = min(self.cursor, max(len(found) - 1, 0))
        self.selected = ids[self.cursor] if found else None
        return found

    def move(self, key, count):
        if count:
            self.cursor = (self.cursor + (1 if key == "down" else -1)) % count

    def key_cars(self, key):
        cars = self.store.cars
        if key == "esc":
            self.go("overview")
        elif key in ("up", "down"):
            self.move(key, len(cars) + 1)
        elif key == "enter":
            if self.cursor == len(cars):
                self.edit = ("", self.add_car)
            else:
                self.select_car(self.cursor)
                self.go("overview")
        elif key == "p" and self.cursor < len(cars):
            self.edit = (cars[self.cursor]["name"], self.rename_car)
        elif key == "backspace" and self.cursor < len(cars):
            if len(cars) == 1:
                self.say("Poslední auto smazat nejde")
            else:
                self.confirm = ("Smazat %s i s přiřazenými senzory?"
                                % cars[self.cursor]["name"], self.delete_car)

    def add_car(self, name):
        self.store.cars.append(new_car(name))
        self.select_car(len(self.store.cars) - 1)
        self.go("settings")

    def rename_car(self, name):
        self.store.cars[self.cursor]["name"] = name
        self.store.save()

    def delete_car(self):
        del self.store.cars[self.cursor]
        if self.store.active > self.cursor or self.store.active == len(self.store.cars):
            self.store.active -= 1
        self.cursor = 0
        self.select_car(self.store.active)

    def settings_rows(self):
        car, common = self.store.car, self.store.settings
        return [
            ("Značka", BRANDS[car["brand"]][0]),
            ("Tlak vpředu", number(car["front"]) + " bar"),
            ("Tlak vzadu", number(car["rear"]) + " bar"),
            ("Hlásit pokles o", "%d %%" % car["alarm"]),
            ("Zvuk", "zapnutý" if common["beep"] else "vypnutý"),
            ("Kmitočet", ("%.2f MHz" % common["mhz"]).replace(".", ",")),
            ("Modul", "demo" if self.demo else self.radio_name or "hledám"),
        ]

    def key_settings(self, key):
        car, common = self.store.car, self.store.settings
        if key in ("esc", "enter"):
            self.store.save()
            self.go("overview")
        elif key in ("up", "down"):
            self.move(key, len(self.settings_rows()))
        elif key in ("left", "right"):
            step = 1 if key == "right" else -1
            row = self.cursor
            if row == 0:
                car["brand"] = (car["brand"] + step) % len(BRANDS)
            elif row in (1, 2):
                name = "front" if row == 1 else "rear"
                car[name] = round(min(max(car[name] + 0.05 * step, 1.0), 9.0), 2)
            elif row == 3:
                car["alarm"] = min(max(car["alarm"] + 5 * step, 5), 30)
            elif row == 4:
                common["beep"] = not common["beep"]
            elif row == 5:
                common["mhz"] = 315.0 if common["mhz"] > 400 else 433.92
                self.store.save()
                if not self.demo:
                    self.start_radio()

    # ───────────── kreslení ─────────────

    def draw(self):
        image = Image.new("RGB", (WIDTH, HEIGHT), BG)
        d = ImageDraw.Draw(image)
        if self.error:
            self.draw_error(d)
        else:
            getattr(self, "draw_" + self.page)(d)
        if self.confirm:
            self.draw_dialog(d, self.confirm[0], "Enter smazat    Esc zpět")
        elif self.edit is not None:
            self.draw_dialog(d, "Název auta", "Enter uložit    Esc zrušit", self.edit[0])
        elif self.note:
            f = font(14)
            text = clip(d, self.note, f, WIDTH - 24)
            d.rectangle([0, 148, WIDTH, HEIGHT], fill=AMBER)
            d.text((WIDTH // 2, 159), text, font=f, fill=BG, anchor="mm")
        return image

    def header(self, d, title, right="", color=DIM, dot=None):
        width = d.textlength(right, font=font(14))
        d.text((10, 13), clip(d, title, font(17, "bold"), WIDTH - 46 - width),
               font=font(17, "bold"), fill=TEXT, anchor="lm")
        d.text((WIDTH - 10, 13), right, font=font(14), fill=color, anchor="rm")
        if dot:
            x = WIDTH - 20 - width
            d.ellipse([x - 4, 9, x + 4, 17], fill=dot)

    def footer(self, d, hints):
        """hints: [(klávesa, popis)]"""
        d.line([0, 148, WIDTH, 148], fill=LINE)
        x = 10
        for key, label in hints:
            d.text((x, 159), key, font=font(14, "bold"), fill=AMBER, anchor="lm")
            x += d.textlength(key, font=font(14, "bold")) + 4
            d.text((x, 159), label, font=font(14), fill=DIM, anchor="lm")
            x += d.textlength(label, font=font(14)) + 13

    def module_state(self):
        """(text, barva textu, barva tečky) pro indikaci modulu."""
        if self.demo:
            return "demo, simulovaná data", AMBER, AMBER
        if not self.radio_name:
            return "hledám modul", DIM, LINE
        return "modul připojen", GREEN, GREEN

    def draw_overview(self, d):
        self.header(d, self.store.car["name"], *self.module_state())
        states = {w: self.store.status(w) for w in WHEELS}
        self.draw_car(d, 160, 86, states)
        for wheel, x, y, anchor in (("LP", 10, 28, "l"), ("PP", 310, 28, "r"),
                                    ("LZ", 10, 90, "l"), ("PZ", 310, 90, "r")):
            self.draw_wheel(d, wheel, x, y, anchor, states[wheel])
        self.footer(d, [("S", "najít senzory"), ("A", "auta"),
                        ("N", "nastavení"), ("Esc", "konec")])

    def is_old(self, wheel):
        measured = self.store.car["wheels"][wheel]["time"]
        return measured is None or self.clock() - measured > STALE

    def draw_wheel(self, d, wheel, x, y, side, state):
        sensor = self.store.car["wheels"].get(wheel)
        if not sensor:
            d.text((x, y + 20), "bez senzoru", font=font(14), fill=DIM, anchor=side + "m")
            return
        age = None if sensor["time"] is None else max(0, int(self.clock() - sensor["time"]))
        old = self.is_old(wheel)
        color = {"low": RED, "high": AMBER}.get(state, DIM if old else TEXT)
        value = number(sensor["bar"])
        big, small = font(40, "num"), font(14)
        wide = d.textlength(value, font=big)
        if side == "l":
            d.text((x, y + 36), value, font=big, fill=color, anchor="ls")
            d.text((x + wide + 4, y + 36), "bar", font=small, fill=DIM, anchor="ls")
        else:
            d.text((x, y + 36), "bar", font=small, fill=DIM, anchor="rs")
            d.text((x - d.textlength("bar", font=small) - 4, y + 36), value,
                   font=big, fill=color, anchor="rs")
        if age is None:
            detail = "čekám na signál"
        else:
            parts = [] if sensor["temp"] is None else ["%d °C" % sensor["temp"]]
            detail = "   ".join(parts + [age_text(age)])
            if state == "low":
                detail = "nízký   " + detail
            elif state == "high":
                detail = "vysoký   " + detail
        d.text((x, y + 48), detail, font=font(14),
               fill=color if state in ("low", "high") else DIM, anchor=side + "m")

    def draw_car(self, d, cx, cy, states):
        """Auto shora, předkem nahoru; kola mají barvu podle stavu."""
        for wheel, dx, dy in (("LP", -27, -32), ("PP", 27, -32), ("LZ", -27, 30), ("PZ", 27, 30)):
            color = {"ok": GREEN, "low": RED, "high": AMBER, "none": LINE}[states[wheel]]
            if states[wheel] == "ok" and self.is_old(wheel):
                color = DIM         # starý údaj netvrdí, že je tlak v pořádku
            d.rounded_rectangle([cx + dx - 4, cy + dy - 11, cx + dx + 4, cy + dy + 11],
                                3, fill=color)
        d.rounded_rectangle([cx - 23, cy - 56, cx + 23, cy + 56], 15, fill=PANEL, outline=LINE)
        d.polygon([(cx - 17, cy - 22), (cx + 17, cy - 22), (cx + 14, cy - 8), (cx - 14, cy - 8)],
                  fill=LINE)
        d.polygon([(cx - 14, cy + 30), (cx + 14, cy + 30), (cx + 17, cy + 40), (cx - 17, cy + 40)],
                  fill=LINE)
        for dx in (-15, 15):
            d.line([cx + dx - 3, cy - 50, cx + dx + 3, cy - 50], fill=TEXT, width=2)

    def draw_scan(self, d):
        sensors = self.sensors()
        brand = "Všechny" if self.demo else BRANDS[self.store.car["brand"]][0]
        self.header(d, "Senzory v okolí", brand, dot=self.module_state()[2])
        if self.picking:
            return self.draw_pick(d)
        if not sensors:
            lines = self.unknown_signal() or [
                "Poslouchám…",
                "Senzory ve stojícím autě většinou spí.",
                "Popojeď, nebo na chvíli upusť trochu vzduchu."]
            for i, line in enumerate(lines):
                d.text((WIDTH // 2, 62 + i * 21), line, font=font(17 if i == 0 else 15),
                       fill=TEXT if i == 0 else DIM, anchor="mm")
        else:
            first = max(0, min(self.cursor - 1, len(sensors) - 3))
            for row, s in enumerate(sensors[first:first + 3]):
                self.draw_sensor(d, 28 + row * 39, s, first + row == self.cursor)
            if len(sensors) > 3:
                top, span = 28, 115
                h = span * 3 // len(sensors)
                y = top + (span - h) * first // (len(sensors) - 3)
                d.rectangle([316, y, 318, y + h], fill=LINE)
        hints = [("Enter", "přiřadit ke kolu")] if sensors else []
        self.footer(d, hints + ([] if self.demo else [("R", "záznam")]) + [("Esc", "zpět")])
        if self.signal:
            _, peak, floor, _ = self.signal
            self.draw_meter(d, 274, 159, peak)

    def unknown_signal(self):
        """Co říct o silném signálu, ze kterého se nepodařilo nic přečíst."""
        if not self.strong:
            return None
        dbm, ms, when = self.strong
        age = self.clock() - when
        if age < 0.7 or age > 60 or abs(self.last_hit - when) < 2:
            return None
        kind = ("Krátký (asi %d ms), mohl by to být senzor." if ms < 60
                else "Dlouhý (asi %d ms), spíš klíč nebo ovladač.") % max(ms, 3)
        return ["Neznámý signál, %d dBm, %s" % (dbm, age_text(int(age))), kind,
                "R ho uloží a minutu nahrává dál."]

    def draw_meter(self, d, x, y, dbm):
        level = min(max((dbm + 105) / 60, 0), 1)
        d.rectangle([x, y - 3, x + 36, y + 3], fill=PANEL)
        if level:
            d.rectangle([x, y - 3, x + int(36 * level), y + 3], fill=GREEN)

    def draw_sensor(self, d, y, s, selected):
        if selected:
            d.rounded_rectangle([5, y, 312, y + 36], 5, fill=PANEL)
            d.rectangle([5, y + 6, 7, y + 30], fill=AMBER)
        main = TEXT if s["sure"] else DIM
        d.text((14, y + 11), s["model"], font=font(16, "bold"), fill=main, anchor="lm")
        age = age_text(max(0, int(self.clock() - s["time"])))
        wheel = self.store.wheel_of(s["key"], s["id"])
        info = "%s   %d dBm   %s" % (s["id_hex"].lstrip("0"), s["rssi"], age)
        if not s["sure"]:
            info = "neověřeno   " + info
        d.text((14, y + 26), info, font=font(14), fill=DIM, anchor="lm")
        if wheel:
            x = 24 + d.textlength(s["model"], font=font(16, "bold"))
            d.text((x, y + 11), WHEEL_NAMES[wheel], font=font(14), fill=GREEN, anchor="lm")
        d.text((303, y + 12), number(s["pressure_bar"]) + " bar", font=font(19, "bold"),
               fill=main, anchor="rm")
        if s["temp_c"] is not None:
            d.text((303, y + 27), "%d °C" % s["temp_c"], font=font(14), fill=DIM, anchor="rm")

    def draw_pick(self, d):
        s = self.picking
        d.text((10, 38), "Které kolo to je?", font=font(17, "bold"), fill=TEXT, anchor="lm")
        d.text((310, 38), "%s   %s bar" % (s["model"], number(s["pressure_bar"])),
               font=font(14), fill=DIM, anchor="rm")
        for i, wheel in enumerate(WHEELS):
            x, y = 10 + (i % 2) * 152, 53 + (i // 2) * 46
            chosen = i == self.wheel_cursor
            d.rounded_rectangle([x, y, x + 147, y + 41], 5, fill=PANEL,
                                outline=AMBER if chosen else PANEL, width=2)
            d.text((x + 13, y + 21), str(i + 1), font=font(20, "bold"), fill=AMBER, anchor="lm")
            taken = self.store.car["wheels"].get(wheel)
            d.text((x + 32, y + (14 if taken else 21)), WHEEL_NAMES[wheel], font=font(15),
                   fill=TEXT, anchor="lm")
            if taken:
                d.text((x + 32, y + 29), "nahradí %s" % ("%X" % taken["id"]), font=font(14),
                       fill=DIM, anchor="lm")
        self.footer(d, [("1–4", "vybrat kolo"), ("Enter", "uložit"), ("Esc", "zpět")])

    def draw_list(self, d, rows, height=24, top=28, shown=5):
        self.cursor = min(self.cursor, len(rows) - 1)
        first = max(0, min(self.cursor - shown // 2, len(rows) - shown))
        for i, (label, value, color) in enumerate(rows[first:first + shown]):
            y = top + i * height
            chosen = first + i == self.cursor
            if chosen:
                d.rounded_rectangle([5, y, 315, y + height - 2], 4, fill=PANEL)
                d.rectangle([5, y + 4, 7, y + height - 6], fill=AMBER)
            d.text((14, y + height // 2 - 1), clip(d, label, font(15), 170), font=font(15),
                   fill=color, anchor="lm")
            d.text((306, y + height // 2 - 1), value, font=font(15),
                   fill=AMBER if chosen else DIM, anchor="rm")

    def draw_cars(self, d):
        self.header(d, "Auta")
        rows = []
        for i, car in enumerate(self.store.cars):
            rows.append((car["name"], ("vybrané   " if i == self.store.active else "")
                         + "%d ze 4 kol" % len(car["wheels"]), TEXT))
        rows.append(("+ Přidat auto", "", AMBER))
        self.draw_list(d, rows)
        self.footer(d, [("Enter", "vybrat"), ("P", "přejmenovat"),
                        ("Del", "smazat"), ("Esc", "zpět")])

    def draw_settings(self, d):
        self.header(d, "Nastavení", clip(d, self.store.car["name"], font(14), 150))
        rows = [(label, value, TEXT) for label, value in self.settings_rows()]
        self.draw_list(d, rows, height=17, top=26, shown=7)
        self.footer(d, [("Šipky", "řádek a hodnota"), ("Enter", "uložit")])

    def draw_error(self, d):
        self.header(d, "Aplikace nemůže přijímat",
                    "modul nepřipojen" if self.error.startswith("Modul") else "chyba",
                    RED, RED)
        words, lines, f = self.error.split(), [""], font(16)
        for word in words:
            if d.textlength(lines[-1] + " " + word, font=f) > 290:
                lines.append("")
            lines[-1] = (lines[-1] + " " + word).strip()
        for i, line in enumerate(lines[:5]):
            d.text((14, 44 + i * 20), line, font=f, fill=TEXT, anchor="lm")
        self.footer(d, [("Enter", "zkusit znovu"), ("D", "demo"), ("Esc", "konec")])

    def draw_dialog(self, d, title, hint, text=None):
        d.rounded_rectangle([20, 36, 300, 134], 8, fill=PANEL, outline=LINE)
        if text is None:
            f, lines = font(16), [""]
            for word in title.split():
                if d.textlength(lines[-1] + " " + word, font=f) > 250:
                    lines.append("")
                lines[-1] = (lines[-1] + " " + word).strip()
            for i, line in enumerate(lines):
                d.text((34, 58 + i * 20), line, font=f, fill=TEXT, anchor="lm")
        else:
            d.text((34, 52), title, font=font(14), fill=DIM, anchor="lm")
            d.rounded_rectangle([32, 64, 288, 96], 4, fill=BG)
            d.text((40, 80), text, font=font(19), fill=TEXT, anchor="lm")
            x = 41 + d.textlength(text, font=font(19))
            d.line([x, 71, x, 89], fill=AMBER, width=2)
        d.text((34, 118), hint, font=font(14), fill=AMBER, anchor="lm")
