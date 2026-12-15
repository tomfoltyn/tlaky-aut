# SPDX-License-Identifier: GPL-2.0-or-later
"""Poslech na pozadí: střídá profily, skládá bity a dekóduje.

Běží ve vlastním procesu, aby překreslování displeje nezdrželo čtení FIFO.
"""

import collections
import functools
import json
import multiprocessing as mp
import os
import queue
import signal
import sys
import threading
import time

from . import decoders

DWELL = 0.35            # jak dlouho zůstat na profilu, když jich je víc
STAY_AFTER_HIT = 2.5    # senzory vysílají sérii rámců: po zachycení počkat
CHECK_EVERY = 2.0       # jak často ověřit, že modul pořád odpovídá
STRONG_DBM = -78        # od této síly jde o vysílač poblízku
STRONG_OVER_NOISE = 18

_UNPACK = [bytes((v >> (7 - i)) & 1 for i in range(8)) for v in range(256)]


def unpack_bits(data):
    return b"".join([_UNPACK[v] for v in data])


def decode_any(bits, profile, keys):
    if profile in decoders.WIDE:
        return decoders.decode_wide(bits, profile, keys)
    return decoders.decode(bits, keys)


class StreamDecoder:
    """Skládá souvislý proud a hlásí každý rámec právě jednou."""

    def __init__(self, keys, profile="F52"):
        self.keys, self.profile = list(keys), profile
        wide = profile in decoders.WIDE
        self.keep = 3600 if wide else 640       # přenáší se do dalšího okna
        self.window = 4096 if wide else 2048    # po kolika nových bitech dekódovat
        self.same = 100 if wide else 20         # tolerance polohy téhož rámce
        self.reset()

    def reset(self):
        self.bits = b""
        self.base = 0
        self.fresh = 0
        self.reported = []

    def feed(self, data, flush=False):
        bits = unpack_bits(data)
        self.bits += bits
        self.fresh += len(bits)
        if self.fresh < self.window and not (flush and self.bits):
            return []
        out = []
        for hit in decode_any(self.bits, self.profile, self.keys):
            key, sensor, at = hit["key"], hit["id"], self.base + hit["pos"]
            if not any(k == key and i == sensor and abs(p - at) < self.same
                       for k, i, p in self.reported):
                self.reported.append((key, sensor, at))
                out.append(hit)
        cut = max(0, len(self.bits) - self.keep)
        self.bits, self.base, self.fresh = self.bits[cut:], self.base + cut, 0
        self.reported = [r for r in self.reported if r[2] >= self.base - self.same]
        return out


def plan(keys):
    """Rozdělí dekodéry do profilů. Vrací [(profil, [klíče])] k obíhání.

    Když stačí jedna rychlost, použije se přesný profil, protože je citlivější.
    Jinak široký, aby rádio nemuselo přepínat a nic neminulo.
    """
    if keys:
        wanted = [k for k in keys if k in decoders.BY_KEY]
    else:
        wanted = [k for k in decoders.BY_KEY if k not in decoders.EXPLICIT_ONLY]
    groups = {}
    for key in wanted:
        groups.setdefault(decoders.BY_KEY[key][1], []).append(key)
    for wide, natives in decoders.WIDE.items():
        present = [p for p in natives if p in groups]
        if len(present) > 1:
            groups[wide] = [k for p in present for k in groups.pop(p)]
    common = [p for p in ("FW", "F52", "F25", "OW", "O120", "O50", "O100") if p in groups]
    rare = [p for p in ("F100", "F120") if p in groups]
    order = []
    for extra in rare or [None]:
        order += common * (2 if rare else 1) + ([extra] if extra else [])
    return [(p, groups[p]) for p in order]


class Inline:
    """Dekóduje hned na místě (testy)."""

    def push(self, job):
        job()

    def stop(self):
        pass


class Background:
    """Dekóduje ve vlákně, aby čtení FIFO nečekalo (na 25 µs vydrží jen 13 ms)."""

    def __init__(self):
        sys.setswitchinterval(0.001)
        self.jobs = queue.Queue()
        self.failed = None
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        while True:
            job = self.jobs.get()
            if job is None:
                return
            try:
                job()
            except Exception as exc:
                self.failed = exc
                return

    def push(self, job):
        if self.failed:
            raise self.failed
        if self.jobs.qsize() < 200:     # kdyby procesor nestíhal, radši zahodit
            self.jobs.put(job)

    def stop(self):
        self.jobs.put(None)


class SignalWatch:
    """Všímá si silných signálů a pamatuje si posledních pár, i nepřečtených."""

    GAP = 0.025
    LONGEST = 0.5

    def __init__(self):
        self.recent = collections.deque(maxlen=30)
        self.spikes = collections.deque(maxlen=10)
        self.before = collections.deque(maxlen=5)
        self.parts = None

    def feed(self, now, profile, data, rssi, floor):
        """Vrací hotový záznam, jakmile signál skončí."""
        loud = rssi > max(STRONG_DBM, floor + STRONG_OVER_NOISE)
        if self.parts is None:
            if not loud:
                self.before.append(data)
                return None
            self.parts, self.peak, self.loud = list(self.before), rssi, 0
            self.start = self.last = now
            self.before.clear()
        self.parts.append(data)
        if loud:
            self.last, self.peak = now, max(self.peak, rssi)
            self.loud += 1
        if now - self.last > self.GAP or now - self.start > self.LONGEST:
            return self.finish(profile)
        return None

    def finish(self, profile):
        self.before.clear()
        if self.parts is None:
            return None
        item = {"profile": profile, "rssi": self.peak,
                "ms": round((self.last - self.start) * 1000),
                "t": round(self.start, 3),
                # Jediné silné měření bývá rušení od samotného Zera. Rámec
                # senzoru trvá aspoň 5 ms a v sérii se opakuje.
                "spike": self.loud < 2,
                "bits": b"".join(self.parts).hex()}
        self.parts = None
        (self.spikes if item["spike"] else self.recent).append(item)
        return item


def run(radio, keys, events, commands, clock=time.monotonic, sleep=time.sleep, worker=None):
    """Hlavní smyčka procesu. Končí příkazem ("stop",)."""
    worker = worker or Inline()
    watch = SignalWatch()
    schedule = plan(keys)
    streams = {p: StreamDecoder(k, p) for p, k in schedule}
    index, floor, record = 0, None, None
    last_report, last_check, silent = 0.0, clock(), 0
    hit_at = [-1e9]

    def decode(stream, data, peak, flush=False):
        for hit in stream.feed(data, flush):
            hit_at[0] = clock()
            events.put(("hit", dict(hit, rssi=peak, raw=hit["raw"].hex())))

    def finished(item):
        if item:
            if not item["spike"]:
                events.put(("signal", item["profile"], item["rssi"], item["ms"]))
            if record:
                _append(record["path"], item)
                record["count"] += not item["spike"]

    while True:
        profile, _ = schedule[index % len(schedule)]
        stream = streams[profile]
        worker.push(stream.reset)
        radio.listen(profile)
        began, peak = clock(), -130.0
        pause = radio.poll_interval(profile)
        waiting = []
        restart = False
        while (len(schedule) == 1 or watch.parts is not None
               or clock() < max(began + DWELL, hit_at[0] + STAY_AFTER_HIT)):
            sleep(pause)
            data, rssi, continuous = radio.read()
            now = clock()
            peak = max(peak, rssi)
            floor = rssi if floor is None else min(rssi, floor + 0.02)
            if not continuous:
                waiting = []
                worker.push(stream.reset)
            waiting.append(data)
            if sum(map(len, waiting)) >= 128:
                worker.push(functools.partial(decode, stream, b"".join(waiting), peak))
                waiting = []
            finished(watch.feed(now, profile, data, rssi, floor))
            if record and now > record["until"]:
                events.put(("recorded", record["path"], record["count"]))
                record = None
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
                worker.stop()
                return
            if command[0] == "keys":
                schedule = plan(command[1])
                streams = {p: StreamDecoder(k, p) for p, k in schedule}
                restart = True
                break
            if command[0] == "record":
                # Začne tím, co si pamatuje, takže se uloží i právě minulý signál.
                for item in [*watch.spikes, *watch.recent]:
                    _append(command[1], item)
                record = {"path": command[1], "until": now + command[2],
                          "count": len(watch.recent)}
        finished(watch.finish(profile))
        worker.push(functools.partial(decode, stream, b"".join(waiting), peak, True))
        index = 0 if restart else index + 1


def _append(path, item):
    with open(path, "a") as f:
        f.write(json.dumps(item) + "\n")


def decode_recording(path):
    """Zkusí všechny dekodéry na uložený záznam. Vrací [(řádek, dict)]."""
    found = []
    with open(path) as f:
        for number, line in enumerate(f, 1):
            item = json.loads(line)
            natives = decoders.WIDE.get(item["profile"], (item["profile"],))
            keys = [k for k, v in decoders.BY_KEY.items() if v[1] in natives]
            bits = unpack_bits(bytes.fromhex(item["bits"]))
            found += [(number, hit) for hit in decode_any(bits, item["profile"], keys)]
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

        run(radio, keys, events, commands, sleep=nap, worker=Background())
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
