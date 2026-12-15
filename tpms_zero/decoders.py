# SPDX-License-Identifier: GPL-2.0-or-later
"""Dekodéry senzorů TPMS.

Původ: rtl_433 (https://github.com/merbanan/rtl_433, GPL-2.0-or-later),
přes port do Pythonu z projektu RaspyJack (MIT). Upraveno pro TPMS Zero:

* vstupem je rovnou proud půlbitů z demodulátoru (bytes s hodnotami 0/1),
  ne délky pulzů;
* hledání synchronizace je v C (bytes.find) a zkouší se každý výskyt, takže
  šum před rámcem dekodér nezmate;
* doplněny senzory Schrader EG53MA4 (Opel, Chevrolet) a SMD3MA4/3039
  (Nissan, Infiniti, Renault Koleos, Subaru).

Každý dekodér vrací dict, nebo None.
"""

_skip = 0          # kolikátý výskyt synchronizace má _seek vrátit
_exhausted = True  # zůstane True, když už další výskyt není
_position = 0      # kde byla synchronizace nalezena


def _pat(text):
    return bytes(1 if c == "1" else 0 for c in text)


_patterns = {}


def _seek(bits, start, maxbits, pattern):
    """Vrátí pozici vzoru; přeskočí tolik výskytů, kolik určuje _skip."""
    global _exhausted, _position
    pat = _patterns.get(pattern)
    if pat is None:
        pat = _patterns[pattern] = _pat(pattern)
    pos = bits.find(pat, start, maxbits)
    for _ in range(_skip):
        if pos < 0:
            break
        pos = bits.find(pat, pos + 1, maxbits)
    if pos < 0:
        return None
    _exhausted, _position = False, pos
    return pos


def _line_code(buflen, bits, offset, maxbits, zero_pat, one_pat):
    """Manchester line-code decode. Returns (bytearray(buflen), nbits)."""
    zp = _pat(zero_pat)
    op = _pat(one_pat)
    if len(zp) != len(op):
        return bytearray(buflen), 0
    symlen = len(zp)
    bitpos = 0
    byte_pos = 0
    buf = bytearray(buflen)
    while offset + symlen <= maxbits and byte_pos < buflen:
        seg = bits[offset:offset + symlen]
        if seg == zp:
            buf[byte_pos] = ((buf[byte_pos] << 1) | 0) & 0xFF
        elif seg == op:
            buf[byte_pos] = ((buf[byte_pos] << 1) | 1) & 0xFF
        else:
            break
        bitpos += 1
        offset += symlen
        if bitpos == 8:
            bitpos = 0
            byte_pos += 1
    return buf, byte_pos * 8 + bitpos


def _diff_manch(buflen, bits, offset, maxbits):
    """Diferenciální Manchester: stejné půlbity = 1, různé = 0.

    Na hranici symbolu musí být vždy změna úrovně. Stejně jako rtl_433 umí
    přeskočit jeden půlbit, když synchronizace skončila uprostřed symbolu.
    Vrací (bytearray, počet bitů).
    """
    limit = buflen * 8
    best = (bytearray(buflen), 0)
    for start in (offset, offset + 1):
        buf, n, pos, prev = bytearray(buflen), 0, start, None
        while pos + 2 <= maxbits and n < limit:
            first, second = bits[pos], bits[pos + 1]
            if first == prev:
                break
            if first == second:
                buf[n >> 3] |= 0x80 >> (n & 7)
            prev = second
            n += 1
            pos += 2
        if n > best[1]:
            best = (buf, n)
    return best


def _crc8(data, length, init, poly):
    crc = init & 0xFF
    for i in range(length):
        crc ^= data[i]
        for _ in range(8):
            crc = ((crc << 1) ^ poly) & 0xFF if (crc & 0x80) else (crc << 1) & 0xFF
    return crc


def _crc16_1021(data, length, init):
    """CRC-16/CCITT MSB-first, poly 0x1021 (BMW G3, Porsche, Sefis M3)."""
    rem = init & 0xFFFF
    for i in range(length):
        rem ^= (data[i] << 8) & 0xFFFF
        for _ in range(8):
            rem = ((rem << 1) ^ 0x1021) & 0xFFFF if (rem & 0x8000) else (rem << 1) & 0xFFFF
    return rem


def _abarth_crc16_ccitt(data, length):
    """CRC-16/CCITT-FALSE poly 0x1021 init 0xffff (Abarth Q85)."""
    return _crc16_1021(data, length, 0xFFFF)


def _jansite_crc16_buypass(data, length):
    """CRC-16/BUYPASS poly 0x8005 init 0x0000 (Jansite Solar)."""
    rem = 0x0000
    for i in range(length):
        rem ^= (data[i] << 8) & 0xFFFF
        for _ in range(8):
            rem = ((rem << 1) ^ 0x8005) & 0xFFFF if (rem & 0x8000) else (rem << 1) & 0xFFFF
    return rem


def _reverse8(x):
    x = ((x & 0xF0) >> 4) | ((x & 0x0F) << 4)
    x = ((x & 0xCC) >> 2) | ((x & 0x33) << 2)
    x = ((x & 0xAA) >> 1) | ((x & 0x55) << 1)
    return x & 0xFF


def _sane_a(kpa, temp):
    return 0.0 <= kpa <= 800.0 and -50 <= temp <= 110


def _sane_b(kpa, temp):
    return 0.0 <= kpa <= 900.0 and -50 <= temp <= 150


def _result(protocol, serial, kpa, temp, bit, te, preset, raw, raw_len,
            btn=0, cnt=0, fix=0, battery=None, key=0):
    serial &= 0xFFFFFFFF
    return {
        "model": protocol,
        "protocol": protocol,
        "id": serial,
        "id_hex": "%08X" % serial,
        "key": key,
        "pressure_kpa": round(float(kpa), 1),
        "pressure_bar": round(float(kpa) / 100.0, 2),
        "temp_c": None if temp is None else int(temp),
        "battery": battery,
        "flags": btn,
        "cnt": cnt,
        "fix": fix,
        "bits": bit,
        "te": te,
        "preset": preset,
        "raw": bytes(raw[:raw_len]),
    }


# ───────────────────────── Batch 0 : originals ──────────────────────────────

def _d_schrader(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 64:
        return None
    off = _seek(bits, 0, len(bits), "1111010101" "01011010")
    if off is None:
        return None
    off += 10
    raw, nb = _line_code(8, bits, off, len(bits), "01", "10")
    if nb < 64:
        return None
    raw[0] |= 0xF0
    if _crc8(raw, 7, 0xF0, 0x07) != raw[7]:
        return None
    kpa = raw[5] * 2.5
    temp = raw[6] - 50
    id_val = ((raw[1] & 0x0F) << 24) | (raw[2] << 16) | (raw[3] << 8) | raw[4]
    return _result("Schrader", id_val, kpa, temp, 64, 120, "Ook270Async", raw, 8)


def _d_ford(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 64:
        return None
    off = _seek(bits, 0, len(bits), "010101010101" "0110")
    if off is None:
        return None
    off += 16
    raw, nb = _line_code(8, bits, off, len(bits), "01", "10")
    if nb < 64:
        return None
    crc = 0
    for j in range(7):
        crc = (crc + raw[j]) & 0xFF
    if crc != raw[7]:
        return None
    st = raw[6] & 0x4C
    if st != 0x08 and st != 0x04 and st != 0x44:
        return None
    if raw[6] & 0x90:
        return None
    psi = 0.25 * (((raw[6] & 0x20) << 3) | raw[4])
    temp = 0 if (raw[5] & 0x80) else raw[5] - 56
    flags = raw[5] & 0x7F
    id_val = (raw[0] << 24) | (raw[1] << 16) | (raw[2] << 8) | raw[3]
    return _result("Ford", id_val, psi * 6.89476, temp, 64, 52, "2FSKDev238Async",
                   raw, 8, btn=flags & 0x7F)


def _d_renault(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 80:
        return None
    off = _seek(bits, 0, len(bits), "01010101010101010110")
    if off is None:
        return None
    off += 20
    raw, nb = _line_code(9, bits, off, len(bits), "01", "10")
    if nb < 72:
        return None
    if _crc8(raw, 8, 0, 7) != raw[8]:
        return None
    flags = raw[0] >> 2
    kpa = 0.75 * (((raw[0] & 3) << 8) | raw[1])
    temp = raw[2] - 30
    id_val = (raw[5] << 16) | (raw[4] << 8) | raw[3]
    return _result("Renault", id_val, kpa, temp, 72, 52, "2FSKDev238Async",
                   raw, 9, btn=flags)


def _d_citroen(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 80:
        return None
    off = _seek(bits, 0, len(bits), "0101010101010110")
    if off is None:
        return None
    off += 16
    raw, nb = _line_code(10, bits, off, len(bits), "01", "10")
    if nb < 80:
        return None
    crc = 0
    for j in range(1, 10):
        crc ^= raw[j]
    if crc != 0:
        return None
    if raw[6] == 0 or raw[7] == 0:
        return None
    repeat = raw[5] & 0xF
    kpa = raw[6] * 1.364
    temp = raw[7] - 50
    battery = raw[8]
    id_val = (raw[1] << 24) | (raw[2] << 16) | (raw[3] << 8) | raw[4]
    return _result("Citroen", id_val, kpa, temp, 80, 52, "2FSKDev238Async",
                   raw, 10, cnt=repeat, fix=battery, battery=battery)


def _d_toyota(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 128:
        return None
    off = _seek(bits, 0, len(bits), "101010011110")
    if off is None:
        return None
    off += 11
    raw, nb = _diff_manch(9, bits, off, len(bits))
    if nb < 72:
        return None
    if _crc8(raw, 8, 0x80, 7) != raw[8]:
        return None
    pressure1 = ((raw[4] & 0x7F) << 1) | (raw[5] >> 7)
    pressure2 = raw[7] ^ 0xFF
    if pressure1 != pressure2:
        return None
    psi = pressure1 * 0.25 - 7.0
    temp = (((raw[5] & 0x7F) << 1) | (raw[6] >> 7)) - 40
    id_val = (raw[0] << 24) | (raw[1] << 16) | (raw[2] << 8) | raw[3]
    return _result("Toyota", id_val, psi * 6.89476, temp, 72, 52, "2FSKDev238Async",
                   raw, 9)


# ──────────────────── Batch A : German / Continental ────────────────────────

def _d_bmw(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 64:
        return None
    off = _seek(bits, 0, len(bits), "1010101001011001")
    if off is None:
        return None
    off += 16
    raw, nb = _line_code(11, bits, off, len(bits), "01", "10")
    if nb >= 88:
        len_msg = 11
    elif nb >= 64:
        len_msg = 8
    else:
        return None
    if _crc8(raw, len_msg - 1, 0xAA, 0x2F) != raw[len_msg - 1]:
        return None
    brand = raw[0]
    if brand not in (0x00, 0x03, 0x23, 0x80, 0x88):
        return None
    kpa = raw[5] * 2.45
    temp = raw[6] - 52
    if not _sane_a(kpa, temp):
        return None
    idv = (raw[1] << 24) | (raw[2] << 16) | (raw[3] << 8) | raw[4]
    if idv == 0:
        return None
    cp = min(len_msg, 10)
    return _result("BMW, VW, Audi", idv, kpa, temp,
                   len_msg * 8, 25, "2FSKDev476Async", raw, cp,
                   btn=(raw[7] if len_msg == 11 else 0),
                   cnt=(raw[8] if len_msg == 11 else 0), fix=brand)


def _d_bmw_g3(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 160:
        return None
    off = _seek(bits, 0, len(bits), "1100110011001101")
    if off is None:
        return None
    data_start = off + 16
    if data_start + 2 >= len(bits):
        return None
    raw, nb = _diff_manch(11, bits, data_start, len(bits))
    if nb >= 88:
        msg_len = 11
    elif nb >= 80:
        msg_len = 10
    else:
        return None
    if _crc16_1021(raw, msg_len, 0x0000) != 0:
        return None
    kpa = (raw[4] - 43) * 2.5
    temp = raw[5] - 40
    if not _sane_a(kpa, temp):
        return None
    idv = (raw[0] << 24) | (raw[1] << 16) | (raw[2] << 8) | raw[3]
    if idv == 0:
        return None
    cp = min(msg_len, 10)
    return _result("BMW", idv, kpa, temp, msg_len * 8, 52, "2FSKDev476Async",
                   raw, cp, btn=raw[6], cnt=raw[7])


def _d_mercedes_benz(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 160:
        return None
    off = _seek(bits, 0, len(bits), "1010101001011001")
    if off is None:
        return None
    off += 16
    raw, nb = _line_code(10, bits, off, len(bits), "01", "10")
    if nb < 80:
        return None
    if _crc8(raw, 9, 0xAA, 0x2F) != raw[9]:
        return None
    if raw[0] != 0x83 and raw[0] != 0xA3:
        return None
    psi = raw[5] / 2.75
    kpa = psi * 6.89476
    temp = raw[6] - 51
    if not _sane_a(kpa, temp):
        return None
    idv = (raw[1] << 24) | (raw[2] << 16) | (raw[3] << 8) | raw[4]
    if idv == 0:
        return None
    return _result("Mercedes", idv, kpa, temp, 80, 25, "2FSKDev476Async",
                   raw, 10, cnt=(raw[7] & 0x1F), btn=raw[8])


def _d_porsche(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 160:
        return None
    off = _seek(bits, 0, len(bits), "00110011001100110010")
    if off is None:
        return None
    raw, nb = _diff_manch(10, bits, off + 20, len(bits))
    if nb < 80 or _crc16_1021(raw, 10, 0xFFFF) != 0:
        return None
    kpa_i = raw[4] * 5 // 2 - 100
    temp = raw[5] - 40
    kpa = float(kpa_i)
    if not _sane_a(kpa, temp):
        return None
    idv = (raw[0] << 24) | (raw[1] << 16) | (raw[2] << 8) | raw[3]
    if idv == 0:
        return None
    return _result("Porsche", idv, kpa, temp, 80, 52, "2FSKDev476Async",
                   raw, 10, cnt=((raw[6] << 8) | raw[7]))


def _d_hyundai_vdo(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 160:
        return None
    off = _seek(bits, 0, len(bits), "01010101010101010101010101010110")
    if off is None:
        return None
    off += 32
    raw, nb = _line_code(10, bits, off, len(bits), "01", "10")
    if nb < 80:
        return None
    if _crc8(raw, 9, 0xAA, 0x07) != raw[9]:
        return None
    if raw[6] == 0:
        return None
    kpa = raw[6] * 1.375
    temp = raw[7] - 50
    if not _sane_a(kpa, temp):
        return None
    idv = (raw[1] << 24) | (raw[2] << 16) | (raw[3] << 8) | raw[4]
    if idv == 0:
        return None
    return _result("Hyundai", idv, kpa, temp, 80, 52, "2FSKDev476Async",
                   raw, 10, btn=raw[0], cnt=(raw[5] & 0x0F), fix=raw[8], battery=raw[8])


# ──────────────────────── Batch B : US OEM / JDM ────────────────────────────

def _d_gm(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 260:
        return None
    off = _seek(bits, 0, len(bits), "010101010101010101010101")
    if off is None:
        return None
    raw, nb = _line_code(17, bits, off, len(bits), "01", "10")
    if nb < 128:
        return None
    for i in range(6):
        if raw[i] != 0:
            return None
    s = 0
    all_zero = 1
    for i in range(6, 15):
        s = (s + raw[i]) & 0xFF
        all_zero &= (raw[i] == 0)
    if s != raw[15]:
        return None
    if all_zero and raw[15] == 0:
        return None
    flags = (raw[6] << 8) | raw[7]
    kpa = raw[13] * 2.75
    temp = raw[14] - 60
    if not _sane_b(kpa, temp):
        return None
    id64 = ((raw[8] << 32) | (raw[9] << 24) | (raw[10] << 16) | (raw[11] << 8) | raw[12])
    serial = (raw[9] << 24) | (raw[10] << 16) | (raw[11] << 8) | raw[12]
    battery_ok = 0 if ((flags >> 5) & 1) else 1
    return _result("GM", serial, kpa, temp, 130, 120, "Ook270Async",
                   raw[6:16], 10, fix=battery_ok, battery=battery_ok, key=id64)


def _d_honda(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 151:
        return None
    off = _seek(bits, 0, len(bits), "11011010" "11100011" "0101010")
    if off is None:
        return None
    off += 23
    raw, nb = _line_code(8, bits, off, len(bits), "10", "01")
    if nb < 64:
        return None
    if _crc8(raw, 7, 0x00, 0x07) != raw[7]:
        return None
    pressure_raw = raw[0]
    if 0 < pressure_raw < 50:
        return None
    kpa = pressure_raw * 0.2 * 6.89476
    temp = raw[1] - 50
    if not _sane_b(kpa, temp):
        return None
    if not any(raw[i] for i in range(8)):
        return None
    idv = (raw[2] << 24) | (raw[3] << 16) | (raw[4] << 8) | raw[5]
    return _result("Honda", idv, kpa, temp, 64, 50, "2FSKDev238Async",
                   raw, 8, btn=raw[6])


def _d_kia(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 154:
        return None
    off = _seek(bits, 0, len(bits), "11101101" "01110001")
    if off is None:
        return None
    off += 16
    raw, nb = _line_code(9, bits, off, len(bits), "10", "01")
    if nb < 69:
        return None
    kbits = nb - 64
    if kbits > 8:
        kbits = 8
    b8 = (raw[8] << (8 - kbits)) & 0xF8
    if _crc8(raw, 8, 0x76, 0x07) != b8:
        return None
    pressure = ((raw[0] << 4) | (raw[1] >> 4)) & 0xFF
    temperature = ((raw[1] << 4) | (raw[2] >> 4)) & 0xFF
    kpa = pressure / 5.0 * 6.89476
    temp = temperature - 50
    if not _sane_b(kpa, temp):
        return None
    if not any(raw[i] for i in range(9)):
        return None
    idv = ((raw[2] << 28) | (raw[3] << 20) | (raw[4] << 12) | (raw[5] << 4) | (raw[6] >> 4))
    return _result("Kia", idv, kpa, temp, 69, 50, "2FSKDev238Async", raw, 9)


def _nissan_chk(b):
    chk = 0
    for i in range(4):
        chk = (chk + (b[i] >> 7)) & 0xFF
        chk = (chk + (b[i] >> 5)) & 0xFF
        chk = (chk + (b[i] >> 3)) & 0xFF
        chk = (chk + (b[i] >> 1)) & 0xFF
        chk = (chk + ((b[i] << 1) & 0xFF)) & 0xFF
    chk = (chk + (b[4] >> 7)) & 0xFF
    chk = (chk + (b[4] >> 5)) & 0xFF
    chk = (chk + (b[4] >> 3)) & 0xFF
    return (~chk) & 0x03


def _d_nissan(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 110:
        return None
    off = _seek(bits, 0, len(bits),
                "11110101" "01010101" "01010101" "01010101" "1110")
    if off is None:
        return None
    off += 36
    raw, nb = _line_code(5, bits, off, len(bits), "01", "10")
    if nb < 37:
        return None
    lb = nb - 32
    if 0 < lb < 8:
        raw[4] = (raw[4] << (8 - lb)) & 0xFF
    if _nissan_chk(raw) != 0:
        return None
    mode = raw[0] >> 5
    idv = ((raw[0] & 0x1F) << 19) | (raw[1] << 11) | (raw[2] << 3) | (raw[3] >> 5)
    pressure_raw = ((raw[3] & 0x1F) << 3) | (raw[4] >> 5)
    psi = pressure_raw / 4.0 - 3.0
    kpa = psi * 6.89476
    if idv == 0:
        return None
    if kpa < 0.0 or kpa > 700.0:
        return None
    if all(raw[i] == raw[0] for i in range(1, 5)):
        return None
    return _result("Nissan", idv, kpa, None, 37, 120, "2FSKDev238Async",
                   raw, 5, btn=mode)


def _d_jeep(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 80:
        return None
    off = _seek(bits, 0, len(bits), "0101010101010110")
    if off is None:
        return None
    off += 16
    raw, nb = _line_code(10, bits, off, len(bits), "01", "10")
    if nb < 80:
        return None
    crc = 0
    for j in range(1, 10):
        crc ^= raw[j]
    if crc != 0:
        return None
    if raw[6] == 0 or raw[7] == 0:
        return None
    repeat = raw[5] & 0xF
    kpa = raw[6] * 2.728
    temp = raw[7] - 50
    battery = raw[8]
    if not _sane_b(kpa, temp):
        return None
    idv = (raw[1] << 24) | (raw[2] << 16) | (raw[3] << 8) | raw[4]
    return _result("Jeep", idv, kpa, temp, 80, 52, "2FSKDev238Async",
                   raw, 10, cnt=repeat, fix=battery, battery=battery, btn=(raw[5] >> 4))


def _trw_common(bits, preamble_raw, preset):
    if len(bits) < 32:
        return None
    if len(bits) < 190:
        return None
    off = _seek(bits, 0, len(bits), preamble_raw)
    if off is None:
        return None
    off += 32
    raw, nb = _line_code(11, bits, off, len(bits), "01", "10")
    if nb < 80:
        return None
    if _crc8(raw, 10, 0x00, 0x07) != 0:
        return None
    kpa = raw[6] * 0.4 * 6.89476
    temp = raw[7] - 50
    if not _sane_b(kpa, temp):
        return None
    if not any(raw[i] for i in range(10)):
        return None
    idv = (raw[1] << 24) | (raw[2] << 16) | (raw[3] << 8) | raw[4]
    return _result("TRW", idv, kpa, temp, 88, 52, preset, raw, 10,
                   btn=(raw[5] >> 4), cnt=(raw[5] & 0x0F), fix=raw[8])


def _d_trw_ook(bits):
    return _trw_common(bits, "01010101010101010101010101010110", "Ook270Async")


def _d_trw_fsk(bits):
    return _trw_common(bits, "01101010101010101010101010101010", "2FSKDev238Async")


# ─────────────────── Batch C : EU / PSA / misc OEM ──────────────────────────

def _d_renault_0435r(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 160:
        return None
    off = _seek(bits, 0, len(bits), "0101010101010110")
    if off is None:
        return None
    off += 16
    raw, nb = _line_code(9, bits, off, len(bits), "01", "10")
    if nb < 72:
        return None
    x = 0
    for j in range(9):
        x ^= raw[j]
    if x != 0:
        return None
    has_tick = raw[8] >> 7
    tick = raw[8] & 0x7F
    if raw[8] and (not has_tick or tick > 30):
        return None
    if not raw[0] and not raw[1] and not raw[2]:
        return None
    temp = raw[5] - 50
    if temp < -50 or temp > 125:
        return None
    kpa = raw[4] / 0.75
    idv = (raw[0] << 16) | (raw[1] << 8) | raw[2]
    return _result("Renault-0435R", idv, kpa, temp, 72, 52, "2FSKDev238Async",
                   raw, 9, btn=raw[3], cnt=tick)


def _d_abarth124(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 168:
        return None
    off = _seek(bits, 0, len(bits), "010101010101010101010110")
    if off is None:
        return None
    off += 24
    raw, nb = _line_code(12, bits, off, len(bits), "01", "10")
    if nb < 72:
        return None
    x = 0
    for j in range(9):
        x ^= raw[j]
    if x != 0:
        return None
    if not raw[0] and not raw[1] and not raw[2] and not raw[3]:
        return None
    press_raw = raw[5]
    temp_raw = raw[6]
    is_q85 = False
    if nb >= 96:
        crc_le = ((raw[11] << 8) | raw[10]) & 0xFFFF
        if _abarth_crc16_ccitt(raw, 10) == crc_le:
            is_q85 = True
    if is_q85:
        temp = temp_raw - 55
        if temp < -20 or temp > 80:
            return None
        kpa = press_raw * 3.0
        bit = 96
        proto = "Abarth-Q85"
    else:
        temp = temp_raw - 50
        if temp < -50 or temp > 125:
            return None
        kpa = press_raw * 1.38
        bit = 72
        proto = "Abarth-124"
    serial = (raw[0] << 24) | (raw[1] << 16) | (raw[2] << 8) | raw[3]
    n = 10 if is_q85 else 9
    return _result(proto, serial, kpa, temp, bit, 52, "2FSKDev238Async",
                   raw, n, btn=raw[7])


def _d_elantra2012(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 144:
        return None
    off = _seek(bits, 0, len(bits), "0111000101010101")
    if off is None:
        return None
    off += 16
    raw, nb = _line_code(8, bits, off, len(bits), "10", "01")
    if nb < 64:
        return None
    if _crc8(raw, 8, 0x00, 0x07) != 0:
        return None
    if not raw[2] and not raw[3] and not raw[4] and not raw[5]:
        return None
    pressure = raw[0] + 60
    temp = raw[1] - 50
    if temp < -50 or temp > 125:
        return None
    serial = (raw[2] << 24) | (raw[3] << 16) | (raw[4] << 8) | raw[5]
    battery_ok = 0 if ((raw[6] & 0x02) >> 1) else 1
    return _result("Elantra2012", serial, float(pressure), temp, 64, 49,
                   "2FSKDev238Async", raw, 8, btn=raw[6], cnt=(raw[6] & 0x01),
                   fix=battery_ok, battery=battery_ok)


def _d_pmv107j(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 139:
        return None
    base = _seek(bits, 0, len(bits), "111110")
    if base is None:
        return None
    off0 = base + 6
    if off0 + 1 >= len(bits):
        return None
    dec, nb = _diff_manch(9, bits, off0, len(bits))
    if nb < 66:
        return None
    # 66 bitů: první dva tvoří samostatný bajt, zbytek je zarovnaný za nimi
    b = (int.from_bytes(dec, "big") >> (72 - 66)).to_bytes(9, "big")
    if _crc8(b, 8, 0x00, 0x13) != b[8]:
        return None
    pressure1 = b[5]
    pressure2 = b[6] ^ 0xFF
    if pressure1 != pressure2:
        return None
    kpa = (pressure1 - 40.0) * 2.48
    temp = b[7] - 40
    idv = (b[0] << 26) | (b[1] << 18) | (b[2] << 10) | (b[3] << 2) | (b[4] >> 6)
    battery_ok = 0 if ((b[4] & 0x20) >> 5) else 1
    return _result("PMV-107J", idv, kpa, temp, 66, 100, "2FSKDev238Async",
                   b, 9, btn=(b[4] & 0x3F), cnt=((b[4] & 0x18) >> 3),
                   fix=battery_ok, battery=battery_ok)


def _d_ave(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 161:
        return None
    base = _seek(bits, 0, len(bits), "11001100110011001100110011001101")
    if base is None:
        return None
    off0 = base + 32
    if off0 + 1 >= len(bits):
        return None
    raw, nb = _diff_manch(8, bits, off0, len(bits))
    if nb < 64:
        return None
    if _crc8(raw, 8, 0xFF, 0x31) != 0:
        return None
    if not raw[0] and not raw[1] and not raw[2] and not raw[3]:
        return None
    pressure_raw = raw[4]
    mode = (raw[6] >> 6) & 0x3
    battery_raw = (raw[6] >> 3) & 0x7
    if mode == 0:
        ratio, offset = 2.352, 47.0
    elif mode == 2:
        ratio, offset = 5.491, 18.2
    elif mode == 3:
        ratio, offset = 5.491, 0.0
    else:
        ratio, offset = 2.352, 0.0
    kpa = (pressure_raw - offset) * ratio
    temp = raw[5] - 50
    battery_pct = 100
    if battery_raw == 6:
        battery_pct = 75
    elif battery_raw == 7:
        battery_pct = 25
    serial = (raw[0] << 24) | (raw[1] << 16) | (raw[2] << 8) | raw[3]
    return _result("AVE", serial, kpa, temp, 64, 100, "2FSKDev238Async",
                   raw, 8, btn=(raw[6] & 0x7), cnt=mode, fix=battery_pct,
                   battery=battery_pct)


def _d_truck(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 176:
        return None
    off = _seek(bits, 0, len(bits), "010101010101010101010110")
    if off is None:
        return None
    off += 24 + 8
    raw, nb = _line_code(9, bits, off, len(bits), "01", "10")
    if nb < 72:
        return None
    if not raw[0] and not raw[1] and not raw[2] and not raw[3]:
        return None
    x = 0
    for j in range(9):
        x ^= raw[j]
    if x != 0:
        return None
    pressure = ((raw[5] & 0x0F) << 8) | raw[6]
    if pressure > 1300:
        return None
    temp = raw[7] if raw[7] < 128 else raw[7] - 256
    wheel = raw[4]
    flags = raw[5] >> 4
    serial = (raw[0] << 24) | (raw[1] << 16) | (raw[2] << 8) | raw[3]
    battery_ok = 1 if ((flags & 0x3) == 0x3) else 0
    return _result("Truck", serial, float(pressure), temp, 72, 52,
                   "2FSKDev238Async", raw, 9, btn=wheel, cnt=flags,
                   fix=battery_ok, battery=battery_ok)


# ───────────────────── Batch D : Jansite family + aftermarket ────────────────

def _d_jansite(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 112:
        return None
    off = _seek(bits, 0, len(bits), "010101010101010101010110")
    if off is None:
        return None
    off += 24
    raw, nb = _line_code(7, bits, off, len(bits), "01", "10")
    if nb < 56:
        return None
    idv = (raw[0] << 20) | (raw[1] << 12) | (raw[2] << 4) | (raw[3] >> 4)
    flags = raw[3] & 0x0F
    kpa = raw[4] * 1.7
    temp = raw[5] - 50
    if raw[4] == 0:
        return None
    if kpa <= 0.0 or kpa > 400.0:
        return None
    if temp < -40 or temp > 125:
        return None
    if idv == 0:
        return None
    return _result("Jansite", idv, kpa, temp, 56, 52, "2FSKDev238Async",
                   raw, 7, btn=flags)


def _d_jansite_solar(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 176:
        return None
    off = _seek(bits, 0, len(bits), "101001101010011001011010")
    if off is None:
        return None
    raw, nb = _line_code(11, bits, off, len(bits), "01", "10")
    if nb < 88:
        return None
    if raw[0] != 0xDD or raw[1] != 0x33:
        return None
    crc = _jansite_crc16_buypass(raw[2:9], 7)
    if (((raw[9] << 8) | raw[10]) & 0xFFFF) != crc:
        return None
    idv = (raw[2] << 16) | (raw[3] << 8) | raw[4]
    flags = raw[5]
    temp = raw[6] - 55
    kpa = raw[7] * 1.6
    if temp < -50 or temp > 125:
        return None
    if kpa < 0.0 or kpa > 700.0:
        return None
    return _result("Jansite-Solar", idv, kpa, temp, 88, 51, "2FSKDev238Async",
                   raw, 10, btn=flags)


def _d_steelmate(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 112:
        return None
    off = _seek(bits, 0, len(bits), "10100110101010101010")
    if off is None:
        return None
    off += 4
    r, nb = _line_code(7, bits, off, len(bits), "01", "10")
    if nb < 56:
        return None
    b = [_reverse8((~r[i]) & 0xFF) for i in range(7)]
    if b[0] != 0x01:
        return None
    s = b[0] + b[1] + b[2] + b[3] + b[4] + b[5]
    if (s & 0xFF) != b[6]:
        return None
    idv = (b[1] << 8) | b[2]
    kpa = b[3] * 3.125
    temp = b[4] - 50
    if idv == 0 and b[3] == 0:
        return None
    if kpa < 0.0 or kpa > 900.0:
        return None
    if temp < -50 or temp > 125:
        return None
    return _result("Steelmate", idv, kpa, temp, 72, 50, "2FSKDev238Async",
                   b, 7, fix=b[5], battery=b[5])


def _d_tyreguard400(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 176:
        return None
    off = _seek(bits, 0, len(bits),
                "10101010101001100110011010101010101001100110011010101010")
    if off is None:
        return None
    b, nb = _line_code(11, bits, off, len(bits), "01", "10")
    if nb < 88:
        return None
    if _crc8(b, 11, 0xDD, 0x31) != 0:
        return None
    flags = b[9]
    idv = ((b[3] & 0x0F) << 24) | (b[4] << 16) | (b[5] << 8) | b[6]
    pressure_kpa = b[7] | ((flags & 0x70) << 4)
    temp = b[8] - 40
    if temp < -50 or temp > 125:
        return None
    if pressure_kpa < 0 or pressure_kpa > 1200:
        return None
    if idv == 0:
        return None
    return _result("TyreGuard400", idv, float(pressure_kpa), temp, 88, 100,
                   "Ook270Async", b, 10, btn=flags)


# ──────────────────── Batch E : niche / aftermarket ─────────────────────────

def _d_airpuxem(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 192:
        return None
    off = _seek(bits, 0, len(bits), "01010101010101010101" "0110")
    if off is None:
        return None
    off += 24
    buf, nb = _line_code(11, bits, off, len(bits), "01", "10")
    if nb < 84:
        return None
    if (buf[0] >> 4) != 0x5:
        return None
    payload = bytearray(8)
    for i in range(8):
        payload[i] = ((buf[i] << 4) | (buf[i + 1] >> 4)) & 0xFF
    crcbyte = ((buf[8] << 4) | (buf[9] >> 4)) & 0xFF
    if _crc8(payload, 8, 0xAA, 0x2F) != crcbyte:
        return None
    idv = (payload[0] << 24) | (payload[1] << 16) | (payload[2] << 8) | payload[3]
    flags = (payload[4] >> 4) & 0x07
    position = payload[4] & 0x07
    pressure = (payload[5] | (((payload[4] >> 7) & 1) << 8) | (((payload[4] >> 3) & 1) << 9)) - 100
    temp = payload[6] if payload[6] < 128 else payload[6] - 256
    if idv == 0:
        return None
    if pressure <= 0 or pressure > 1000:
        return None
    if temp < -40 or temp > 125:
        return None
    out_raw = bytearray(payload) + bytes([crcbyte])
    return _result("Airpuxem", idv, float(pressure), temp, 84, 52, "2FSKDev238Async",
                   out_raw, 9, btn=position, cnt=flags, fix=payload[7], battery=payload[7])


def _d_schrader_motorcycle(bits):
    if len(bits) < 32:
        return None
    if len(bits) < 140:
        return None
    off = _seek(bits, 0, len(bits), "01" "101010101010101010101010")
    if off is None:
        return None
    off += 26
    b, nb = _line_code(7, bits, off, len(bits), "01", "10")
    if nb < 56:
        return None
    if _crc8(b, 7, 0xE0, 0x07) != 0:
        return None
    idv = ((b[0] & 0x03) << 22) | (b[1] << 14) | (b[2] << 6) | (b[3] >> 2)
    pressure_raw = ((b[3] & 0x03) << 8) | b[4]
    kpa = pressure_raw * 0.5
    temp = b[5] - 50
    if idv == 0:
        return None
    if kpa < 0.0 or kpa > 1000.0:
        return None
    if temp < -40 or temp > 125:
        return None
    return _result("SchraderMoto", idv, kpa, temp, 56, 122, "Ook270Async", b, 7)



# ──────────────────────── Doplněno: další Schrader ──────────────────────────

def _d_schrader_eg53ma4(bits):
    # Rámec: 40 bitů úvodu, pak 80 bitů dat se součtem v posledním bajtu.
    off = _seek(bits, 0, len(bits), "01" * 12)
    if off is None or off + 2 * 80 > len(bits):
        return None
    for lead in range(0, 2):
        b, nb = _line_code(15, bits, off + lead, len(bits), "01", "10")
        if nb < 120:
            continue
        d = b[5:]
        if not any(d) or (sum(d[:9]) & 0xFF) != d[9]:
            continue
        if b[0] or b[1] or not (d[4] or d[5] or d[6]):
            continue
        kpa, temp = d[7] * 2.5, (d[8] - 32) / 1.8
        if not _sane_a(kpa, temp):
            continue
        return _result("Schrader-EG53MA4", (d[4] << 16) | (d[5] << 8) | d[6],
                       kpa, round(temp), 120, 123, "Ook270Async", d, 10)
    return None


def _d_schrader_smd3ma4(bits):
    off = _seek(bits, 0, len(bits), "0101010101011110")
    if off is None:
        return None
    b, nb = _line_code(5, bits, off + 14, len(bits), "01", "10")
    if nb < 38:
        return None
    b[4] = (b[4] << (40 - min(nb, 40))) & 0xFC
    if sum((x >> s) & 3 for x in b for s in (0, 2, 4, 6)) & 3 != 1:
        return None
    idv = ((b[0] & 0x0F) << 20) | (b[1] << 12) | (b[2] << 4) | (b[3] >> 4)
    psi = (((b[3] & 0x0F) << 4) | (b[4] >> 4)) * 0.2
    if idv == 0:
        return None
    return _result("Schrader-SMD3MA4", idv, psi * 6.89476, None, 38, 120,
                   "Ook270Async", b, 5, btn=(b[0] & 0x70) >> 4)


# ───────────────────────────── Registr a výběr ──────────────────────────────
#
# Profil = nastavení rádia (modulace a délka půlbitu). Dekodéry se stejným
# profilem se poslouchají najednou.

PROFILES = {
    # název: (modulace, délka půlbitu v µs, popis)
    "F52": ("FSK", 51, "FSK 52 us"),
    "F25": ("FSK", 25, "FSK 25 us"),
    "F100": ("FSK", 100, "FSK 100 us"),
    "F120": ("FSK", 120, "FSK 120 us"),
    "O120": ("OOK", 121, "OOK 120 us"),
    "O50": ("OOK", 51, "OOK 50 us"),
    "O100": ("OOK", 100, "OOK 100 us"),
    # Široké profily: jeden rychlý proud, ze kterého se ostatní rychlosti
    # poskládají podle délek pulzů. Rádio pak nemusí přepínat.
    "FW": ("FSK", 25.5, "FSK, všechny rychlosti"),
    "OW": ("OOK", 25.5, "OOK, všechny rychlosti"),
}
WIDE = {"FW": ("F25", "F52"), "OW": ("O50", "O100", "O120")}

# (klíč, funkce, profil, silná kontrola) – silné CRC první, součty až po nich.
# "silná" znamená aspoň 8bit CRC a k tomu dlouhou synchronizaci nebo další test.
REGISTRY = [
    ("renault", _d_renault, "F52", True),
    ("toyota", _d_toyota, "F52", True),
    ("bmw_g3", _d_bmw_g3, "F52", True),
    ("porsche", _d_porsche, "F52", True),
    ("hyundai_vdo", _d_hyundai_vdo, "F52", True),
    ("honda", _d_honda, "F52", True),
    ("kia", _d_kia, "F52", True),
    ("trw_fsk", _d_trw_fsk, "F52", True),
    ("elantra", _d_elantra2012, "F52", True),
    ("jansite_solar", _d_jansite_solar, "F52", True),
    ("airpuxem", _d_airpuxem, "F52", True),
    ("abarth", _d_abarth124, "F52", False),
    ("citroen", _d_citroen, "F52", False),
    ("ford", _d_ford, "F52", False),
    ("jeep", _d_jeep, "F52", False),
    ("renault_0435r", _d_renault_0435r, "F52", False),
    ("truck", _d_truck, "F52", False),
    ("steelmate", _d_steelmate, "F52", False),
    ("jansite", _d_jansite, "F52", False),
    ("bmw", _d_bmw, "F25", True),
    ("mercedes", _d_mercedes_benz, "F25", True),
    ("pmv107j", _d_pmv107j, "F100", True),
    ("ave", _d_ave, "F100", True),
    ("nissan", _d_nissan, "F120", False),
    ("schrader", _d_schrader, "O120", True),
    ("schrader_moto", _d_schrader_motorcycle, "O120", True),
    ("schrader_eg53", _d_schrader_eg53ma4, "O120", False),
    ("schrader_smd3", _d_schrader_smd3ma4, "O120", False),
    ("gm", _d_gm, "O120", False),
    ("trw_ook", _d_trw_ook, "O50", True),
    ("tyreguard", _d_tyreguard400, "O100", True),
]
BY_KEY = {k: (f, p, strong) for k, f, p, strong in REGISTRY}

# Bez kontrolního součtu (jansite) nebo se stejným rámcem jako jiný senzor
# (jeep = citroen s jiným přepočtem tlaku): jen když si je uživatel vybere.
EXPLICIT_ONLY = {"jansite", "jeep", "tyreguard"}

_MAX_SYNC_TRIES = 64
_INVERT = bytes([1, 0]) + bytes(range(2, 256))


def reclock(samples, te, step=25.5, bias=0.5):
    """Převede rychlé vzorky (numpy uint8 0/1) na půlbity délky te µs.

    Vrací (půlbity, funkce převádějící polohu půlbitu na polohu vzorku).
    """
    import numpy as np
    if te < 1.5 * step:
        return samples.tobytes(), lambda pos: pos
    if te > 3.5 * step:     # u pomalých signálů vyhladit jednovzorkové zákmity
        before = np.concatenate((samples[:1], samples[:-1]))
        after = np.concatenate((samples[1:], samples[-1:]))
        samples = (before + samples + after >= 2).astype(np.uint8)
    edges = np.flatnonzero(samples[1:] != samples[:-1]) + 1
    edges = np.concatenate(([0], edges, [len(samples)]))
    counts = np.floor(np.diff(edges) * step / te + bias).astype(int).clip(1, 64)
    ends = np.cumsum(counts)

    def locate(pos):
        return int(edges[np.searchsorted(ends, pos, "right")])
    return np.repeat(samples[edges[:-1]], counts).tobytes(), locate


def decode_wide(bits, profile, keys):
    """Jako decode(), ale z rychlého proudu. "pos" je poloha ve vzorcích."""
    import numpy as np
    samples = np.frombuffer(bits, np.uint8)
    hits = []
    for native in WIDE[profile]:
        wanted = [k for k in keys if BY_KEY[k][1] == native]
        if not wanted:
            continue
        te = PROFILES[native][1]
        # Tři vzorky při dvou na půlbit můžou být jeden i dva: zkusit obojí.
        for bias in ((0.5, 0.4) if 1.5 < te / 25.5 < 2.5 else (0.5,)):
            view, locate = reclock(samples, te, bias=bias)
            for hit in decode(view, wanted):
                at = locate(hit["pos"])
                if not any(h["key"] == hit["key"] and h["id"] == hit["id"]
                           and abs(h["pos"] - at) < 100 for h in hits):
                    hits.append(dict(hit, pos=at))
    return sorted(hits, key=lambda h: h["pos"])


def decode(bits, keys):
    """Najde všechny rámce v proudu půlbitů.

    Vrací seznam dictů seřazený podle místa v proudu ("pos"). Opakované
    vysílání téhož senzoru je v seznamu víckrát.
    """
    global _skip, _exhausted
    hits = []
    views = (bits, bits.translate(_INVERT))
    for key in keys:
        func, profile, strong = BY_KEY[key]
        seen = set()
        # U FSK záleží polarita na tom, co výrobce zvolil za "1".
        for view in (views if profile[0] == "F" else views[:1]):
            for attempt in range(_MAX_SYNC_TRIES):
                _skip, _exhausted = attempt, True
                try:
                    hit = func(view)
                except (IndexError, ValueError):
                    hit = None
                if hit and _position not in seen:
                    seen.add(_position)
                    hit.update(key=key, strong=strong, pos=_position)
                    hits.append(hit)
                elif _exhausted:
                    break
    _skip = 0
    # Když totéž vysílání přečte silný i slabý dekodér, platí ten silný.
    strong_at = [h["pos"] for h in hits if h["strong"]]
    hits = [h for h in hits
            if h["strong"] or not any(abs(h["pos"] - p) < 120 for p in strong_at)]
    return sorted(hits, key=lambda h: h["pos"])
