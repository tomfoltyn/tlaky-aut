# SPDX-License-Identifier: GPL-2.0-or-later
"""Auta, jejich senzory a nastavení. Jeden soubor JSON.

Ukládají se jen senzory, které uživatel přiřadil ke kolu. Ostatní zachycené
senzory patří cizím autům, žijí jen v paměti a po chvíli zmizí.
"""

import json
import os
import tempfile
import time

WHEELS = ["LP", "PP", "LZ", "PZ"]
WHEEL_NAMES = {"LP": "levé přední", "PP": "pravé přední",
               "LZ": "levé zadní", "PZ": "pravé zadní"}

# Které dekodéry zkoušet pro danou značku. Vychází z poznámek v rtl_433 a
# není úplné: když nic nechytí, pomůže volba "Všechny".
BRANDS = [
    ("Všechny", None),
    ("Abarth, Mazda", ["abarth", "hyundai_vdo"]),
    ("Škoda, VW, Audi", ["bmw", "hyundai_vdo"]),
    ("BMW, Mini", ["bmw", "bmw_g3", "hyundai_vdo"]),
    ("Citroën, Peugeot", ["citroen", "hyundai_vdo", "schrader"]),
    ("Dacia, Renault", ["renault", "renault_0435r", "schrader_smd3", "schrader"]),
    ("Fiat, Alfa", ["citroen", "abarth", "hyundai_vdo", "schrader"]),
    ("Ford", ["ford", "schrader"]),
    ("Honda", ["honda", "elantra"]),
    ("Hyundai, Kia", ["hyundai_vdo", "kia", "elantra"]),
    ("Jeep, Chrysler", ["jeep", "trw_fsk", "trw_ook", "schrader"]),
    ("Mercedes", ["mercedes", "schrader", "hyundai_vdo"]),
    ("Nissan, Infiniti", ["nissan", "schrader_smd3", "renault", "schrader"]),
    ("Opel, Chevrolet", ["schrader_eg53", "schrader", "gm", "citroen"]),
    ("Porsche", ["porsche", "bmw", "hyundai_vdo"]),
    ("Toyota, Lexus", ["toyota", "pmv107j"]),
    ("Doplňkové senzory", ["steelmate", "jansite", "jansite_solar", "airpuxem",
                           "truck", "tyreguard", "ave", "schrader_moto"]),
]


def new_car(name):
    return {"name": name, "brand": 0, "front": 2.3, "rear": 2.3,
            "alarm": 15, "wheels": {}}


class Store:
    def __init__(self, path=None):
        if path is None:
            base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
            path = os.path.join(base, "tpms-zero", "auta.json")
        self.path = path
        self.cars, self.active = [new_car("Moje auto")], 0
        self.settings = {"mhz": 433.92, "beep": True}
        self.warning = None
        self._load()

    @property
    def car(self):
        return self.cars[self.active]

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            cars = [{**new_car("?"), **c} for c in data["cars"]]
            if cars:
                self.cars = cars
                self.active = min(max(int(data.get("active", 0)), 0), len(cars) - 1)
            self.settings.update(data.get("settings", {}))
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError):
            backup = self.path + ".poskozeny"
            os.replace(self.path, backup)
            self.warning = "Uložená data nešla přečíst, odložil jsem je stranou"

    def save(self):
        folder = os.path.dirname(self.path)
        os.makedirs(folder, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=folder)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"cars": self.cars, "active": self.active,
                       "settings": self.settings}, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, self.path)

    # -- senzory --

    def wheel_of(self, key, sensor_id):
        for wheel, s in self.car["wheels"].items():
            if s["key"] == key and s["id"] == sensor_id:
                return wheel
        return None

    def assign(self, wheel, hit):
        """Přiřadí senzor ke kolu; z jiného kola téhož auta ho odebere."""
        old = self.wheel_of(hit["key"], hit["id"])
        if old:
            del self.car["wheels"][old]
        self.car["wheels"][wheel] = {
            "key": hit["key"], "id": hit["id"], "model": hit["model"],
            "bar": hit["pressure_bar"], "temp": hit["temp_c"], "time": hit["time"]}
        self.save()

    def update(self, hit):
        """Nové měření uloženého senzoru. Vrací kolo, nebo None."""
        wheel = self.wheel_of(hit["key"], hit["id"])
        if wheel:
            self.car["wheels"][wheel].update(
                bar=hit["pressure_bar"], temp=hit["temp_c"], time=hit["time"])
        return wheel

    def decoder_keys(self):
        """Co poslouchat v přehledu: jakmile jsou známa všechna kola, jen je."""
        known = {s["key"] for s in self.car["wheels"].values()}
        if len(self.car["wheels"]) == 4:
            return sorted(known)
        brand = BRANDS[min(self.car["brand"], len(BRANDS) - 1)][1]
        return None if brand is None else sorted(known | set(brand))

    # -- vyhodnocení --

    def status(self, wheel):
        """"none", "ok", "low" nebo "high"."""
        sensor = self.car["wheels"].get(wheel)
        if not sensor or sensor.get("bar") is None:
            return "none"
        target = self.car["front" if wheel in ("LP", "PP") else "rear"]
        margin = target * self.car["alarm"] / 100
        if sensor["bar"] < target - margin - 1e-9:
            return "low"
        if sensor["bar"] > target + 2 * margin + 1e-9:
            return "high"
        return "ok"


class Nearby:
    """Zachycené senzory. Jen v paměti a jen po omezenou dobu."""

    EXPIRE = 180

    def __init__(self, clock=time.time):
        self.clock = clock
        self.sensors = {}

    def add(self, hit, trusted=False):
        key = (hit["key"], hit["id"])
        old = self.sensors.get(key)
        hit = dict(hit, time=self.clock(), seen=old["seen"] + 1 if old else 1)
        # Jeden rámec může být náhoda, dva se stejným ID už ne.
        hit["sure"] = trusted or hit["seen"] >= 2
        self.sensors[key] = hit
        return hit

    def list(self):
        limit = self.clock() - self.EXPIRE
        self.sensors = {k: s for k, s in self.sensors.items() if s["time"] >= limit}
        # SMD3MA4 má jen dvoubitový součet, jednou za pár minut mu vyhoví i šum.
        shown = [s for s in self.sensors.values()
                 if s["sure"] or s["key"] != "schrader_smd3"]
        return sorted(shown,
                      key=lambda s: (not s["sure"], -round(s["rssi"] / 6), s["id"]))


def age_text(seconds):
    if seconds < 5:
        return "teď"
    for size, unit in ((86400, "d"), (3600, "h"), (60, "min")):
        if seconds >= size:
            return "%d %s" % (seconds // size, unit)
    return "%d s" % seconds
