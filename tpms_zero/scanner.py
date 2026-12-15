# SPDX-License-Identifier: GPL-2.0-or-later
"""Poslech na pozadí: střídá profily, skládá bity a dekóduje.

Běží ve vlastním procesu, aby překreslování displeje nezdrželo čtení FIFO.
"""

import json
import multiprocessing as mp
import os
import queue
import signal
import time

from . import decoders

# Pořadí při automatickém hledání: nejběžnější profil dostane nejvíc času.
AUTO_ORDER = ["F52", "O120", "F52", "F25", "F52", "O50", "F52", "F120", "F52", "F100"]
DWELL = 0.35            # jak dlouho zůstat na profilu
STAY_AFTER_HIT = 2.5    # senzory vysílají sérii rámců: po zachycení počkat
KEEP = 640              # půlbitů, které se přenášejí do dalšího okna
CHECK_EVERY = 2.0       # jak často ověřit, že modul pořád odpovídá
WINDOW = 2048           # po kolika nových půlbitech se dekóduje

_UNPACK = [bytes((v >> (7 - i)) & 1 for i in range(8)) for v in range(256)]


def unpack_bits(data):
    return b"".join([_UNPACK[v] for v in data])


class StreamDecoder:
    """Skládá souvislý proud a hlásí každý rámec právě jednou."""

    def __init__(self, keys):
        self.keys = list(keys)
        self.reset()

    def reset(self):
        self.bits = b""
        self.base = 0
        self.fresh = 0
        self.reported = {}

    def feed(self, data, flush=False):
        bits = unpack_bits(data)
        self.bits += bits
        self.fresh += len(bits)
        if self.fresh < WINDOW and not (flush and self.bits):
            return []
        out = []
        for hit in decoders.decode(self.bits, self.keys):
            where = (hit["key"], hit["id"], self.base + hit["pos"])
            if where not in self.reported:
                self.reported[where] = True
                out.append(hit)
        cut = max(0, len(self.bits) - KEEP)
        self.bits, self.base, self.fresh = self.bits[cut:], self.base + cut, 0
        self.reported = {w: True for w in self.reported if w[2] >= self.base}
        return out


def plan(keys):
    """Rozdělí dekodéry do profilů. Vrací [(profil, [klíče])] k obíhání."""
    if keys:
        wanted = [k for k in keys if k in decoders.BY_KEY]
    else:
        wanted = [k for k in decoders.BY_KEY if k not in decoders.EXPLICIT_ONLY]
    groups = {}
    for key in wanted:
        groups.setdefault(decoders.BY_KEY[key][1], []).append(key)
    order = [p for p in AUTO_ORDER if p in groups]
    order += [p for p in groups if p not in order]
    if len(groups) == 1:
        order = order[:1]
    return [(p, groups[p]) for p in order]


def run(radio, keys, events, commands, clock=time.monotonic, sleep=time.sleep):
    """Hlavní smyčka procesu. Končí příkazem ("stop",)."""
    schedule = plan(keys)
    streams = {p: StreamDecoder(k) for p, k in schedule}
    index, floor, record = 0, None, None
    last_report, last_check, silent = 0.0, clock(), 0
    while True:
        profile, _ = schedule[index % len(schedule)]
        stream = streams[profile]
        stream.reset()
        radio.listen(profile)
        until, peak = clock() + DWELL, -130.0
        pause = radio.poll_interval(profile)
        burst = []
        while clock() < until or len(schedule) == 1:
            sleep(pause)
            data, rssi, continuous = radio.read()
            peak = max(peak, rssi)
            floor = rssi if floor is None else min(rssi, floor + 0.02)
            if not continuous:
                stream.reset()
            for hit in stream.feed(data):
                hit = dict(hit, rssi=peak, raw=hit["raw"].hex())
                events.put(("hit", hit))
                until = max(until, clock() + STAY_AFTER_HIT)
            if record:
                burst.append((data, rssi))
                if clock() > record["until"]:
                    _write_burst(record, profile, burst)
                    events.put(("recorded", record["path"], record["bursts"]))
                    record, burst = None, []
                elif len(burst) >= 24:
                    _write_burst(record, profile, burst, floor)
                    burst = []
            now = clock()
            if now - last_report > 0.5:
                events.put(("state", profile, peak, floor, radio.overflows))
                last_report, peak = now, -130.0
            if now - last_check > CHECK_EVERY or silent:
                # Jedna špatná odpověď může být rušení, tři po sobě už ne.
                silent, last_check = (0 if radio.alive() else silent + 1), now
                if silent >= 3:
                    raise ConnectionError("Modul přestal odpovídat. Vypni Zero a "
                                          "zkontroluj, jestli dobře sedí.")
            try:
                command = commands.get_nowait()
            except queue.Empty:
                continue
            if command[0] == "stop":
                return
            if command[0] == "keys":
                schedule = plan(command[1])
                streams = {p: StreamDecoder(k) for p, k in schedule}
                index = -1
                break
            if command[0] == "record":
                record = {"path": command[1], "until": now + command[2], "bursts": 0}
        for hit in stream.feed(b"", flush=True):
            events.put(("hit", dict(hit, rssi=peak, raw=hit["raw"].hex())))
        index += 1


def _write_burst(record, profile, burst, floor=None):
    """Uloží úsek se signálem. Samotný šum se neukládá."""
    top = max((r for _, r in burst), default=-130)
    if floor is not None and top < floor + 10:
        return
    record["bursts"] += 1
    with open(record["path"], "a") as f:
        f.write(json.dumps({
            "profile": profile, "rssi": top,
            "bits": b"".join(d for d, _ in burst).hex()}) + "\n")


def decode_recording(path):
    """Zkusí všechny dekodéry na uložený záznam. Vrací [(řádek, dict)]."""
    found = []
    with open(path) as f:
        for number, line in enumerate(f, 1):
            item = json.loads(line)
            keys = [k for k, v in decoders.BY_KEY.items() if v[1] == item["profile"]]
            bits = unpack_bits(bytes.fromhex(item["bits"]))
            found += [(number, hit) for hit in decoders.decode(bits, keys)]
    return found


def _process(source, mhz, keys, events, commands):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    parent = os.getppid()
    radio = None
    try:
        if source == "demo":
            from .demo import DemoRadio
            radio = DemoRadio()
        else:
            from .radio import CC1101
            radio = CC1101(mhz).open()
        events.put(("ready", radio.name))

        def nap(seconds):
            if os.getppid() != parent:
                raise SystemExit   # aplikace spadla: pusť rádio
            time.sleep(seconds)

        run(radio, keys, events, commands, sleep=nap)
    except Exception as exc:       # cokoli z rádia musí dojít na displej
        events.put(("error", str(exc) or type(exc).__name__))
    finally:
        if radio:
            radio.close()


class Scanner:
    """Ovládání procesu z aplikace."""

    def __init__(self, source="cc1101", mhz=433.92, keys=None):
        ctx = mp.get_context("spawn")
        self.events, self.commands = ctx.Queue(), ctx.Queue()
        self.keys = keys
        self.process = ctx.Process(
            target=_process, daemon=True,
            args=(source, mhz, keys, self.events, self.commands))
        self.process.start()

    def poll(self):
        out = []
        while True:
            try:
                out.append(self.events.get_nowait())
            except queue.Empty:
                return out

    def set_keys(self, keys):
        if keys != self.keys:
            self.keys = keys
            self.commands.put(("keys", keys))

    def record(self, path, seconds):
        self.commands.put(("record", path, seconds))

    def stop(self):
        self.commands.put(("stop",))
        self.process.join(1.5)
        if self.process.is_alive():
            self.process.terminate()
            self.process.join(1)
