"""Read-only Deye FC03 backup for the deye-monitoring Pi. No restore operations."""

import argparse
import fcntl
import hashlib
import json
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from deye_monitoring.modbus import ModbusClient, ModbusConfig
from deye_monitoring.snapshot import serial_number
from deye_monitoring.tou import parse

ROOT = Path.home() / "backups" / "deye"
CACHE = Path(os.getenv("DEYE_CACHE_PATH", "/run/deye/state.json"))
SERIAL = os.getenv("DEYE_EXPECTED_SERIAL", "").strip()
MODEL = "SUN-6K-SG05LP1-EU-AM2-P"
SIZE = 810
RAW = "[Modbus FC03 | address_dec raw_uint16 raw_hex]"
CHECK = "SHA256 = "
TITLE = "DEYE / Снимок настроек Modbus / v1"
BLOCKS = [
    (0, 125),
    (125, 125),
    (250, 125),
    (375, 125),
    (500, 100),
    (600, 100),
    (700, 100),
    (800, 10),
]


def check(condition, msg):
    if not condition:
        raise ValueError(msg)


def now():
    return datetime.now().astimezone()


def window():
    # Poller releases its exclusive lock after publishing each 10 second sample.
    end = time.monotonic() + 15
    while time.monotonic() < end:
        s = json.loads(CACHE.read_text(encoding="utf-8"))
        check(s["serial"] == SERIAL, "Чужой или неопознанный инвертор в кеше")
        check(s["interval"] == 10, "Изменился интервал мониторинга")
        age = time.time() - s["unix"]
        if s["online"] and not s.get("error") and 0.15 <= age < 2.8:
            return time.monotonic() + 6.7 - age
        time.sleep(0.15)
    raise RuntimeError("Нет свежего опроса deye-monitoring. Повторите позже.")


def read_all(client, deadline):
    def read(start, count):
        check(time.monotonic() < deadline, "Закончилось окно опроса")
        words = client.read_holding_registers(start, count)
        check(
            len(words) == count and all(0 <= x <= 65535 for x in words),
            f"Неполный блок от {start}",
        )
        return words

    r = {}
    for start, count in BLOCKS:
        r.update(enumerate(read(start, count), start))
        if start == 0:
            check(
                serial_number(r) == SERIAL and r[0] == 3,
                "Не совпадает серийный номер или тип",
            )
    check(set(r) == set(range(SIZE)), "Пропуски в диапазоне 0..809")
    repeat = read(200, 96)
    changed = [i for i, v in enumerate(repeat, 200) if r[i] != v]
    check(
        not changed,
        f"Настройки изменились во время чтения {changed}. Повторите снимок.",
    )
    return r


def summary(r):
    lines = []

    def section(name):
        lines.extend(["", f"[{name}]"])

    def item(i, label, value):
        lines.append(f"{i:03d}  {label:<34} {value}")

    def unit(i, name, suffix, div=1):
        item(i, name, f"{r[i] / div:g} {suffix}")

    def flag(i, name):
        item(i, name, {0: "выкл", 1: "вкл"}.get(r[i], f"код {r[i]}"))

    section("Токи и источники заряда")
    for i, label in [
        (210, "Max A Charge / общий предел"),
        (230, "Grid Charge / от сети"),
        (227, "Gen Charge / от генератора"),
        (211, "Max A Discharge / разряд"),
    ]:
        unit(i, label, "А")
    flag(232, "Заряд от сети")
    flag(231, "Заряд от генератора")
    section("Батарея")
    item(200, "Тип батареи", {0: "Lead", 1: "Lithium"}.get(r[200], r[200]))
    unit(204, "Заданная ёмкость", "А·ч")
    for i, name in [(217, "Shutdown"), (218, "Restart"), (219, "Low Batt")]:
        unit(i, name + " SOC", "%")
        unit(i + 3, name + " V", "В", 100)
    for i, name in [
        (201, "Equalization"),
        (202, "Absorption"),
        (203, "Float"),
        (205, "Empty V"),
    ]:
        unit(i, name, "В", 100)
    section("Пуск зарядки и Smart Load")
    for i, name in [
        (225, "Gen Start"),
        (228, "Grid Start"),
        (236, "Smart Load OFF"),
        (238, "Smart Load ON"),
    ]:
        unit(i, name + " V", "В", 100)
        unit(i + 1, name + " SOC", "%")
    section("Режим работы и сеть")
    item(243, "Energy pattern", {0: "Battery First", 1: "Load First"}.get(r[243], r[243]))
    item(
        244,
        "Work mode",
        {0: "Selling First", 1: "Zero Export to Load", 2: "Zero Export to CT"}.get(r[244], r[244]),
    )
    flag(247, "Solar Sell")
    unit(206, "Zero Export Power", "Вт")
    unit(245, "Max Sell Power", "Вт")
    unit(292, "Gen Peak Shaving Power", "Вт")
    unit(293, "Grid Peak Shaving Power", "Вт")
    item(280, "Peak Shaving, маска", f"0x{r[280]:04X}")
    item(284, "Grid Mode, код", r[284])
    for i, label in [(287, "Grid Vol High"), (288, "Grid Vol Low")]:
        unit(i, label, "В", 10)
    for i, label in [(289, "Grid Hz High"), (290, "Grid Hz Low")]:
        unit(i, label, "Гц", 100)
    section("Time of Use")
    tou = parse(r)
    if tou is None:
        lines.append("Разметка TOU не распознана. См. исходные регистры 248..279.")
    else:
        days = " ".join(
            s
            for i, s in enumerate(["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"], 1)
            if r[248] & (1 << i)
        )
        item(
            248,
            "Расписание",
            ("вкл" if tou.enabled else "выкл") + " / " + (days or "нет дней"),
        )
        lines.append(f"Начало блока {tou.base}. Время указано по часам инвертора.")
        lines.append("№  Начало  Конец   Лимит, Вт   Вольты    SOC   Сеть  Ген.  Маска")
        for j, s in enumerate(tou.slots):
            end = tou.slots[(j + 1) % len(tou.slots)].start_hhmm
            grid = "да" if s.grid_charge else "нет"
            gen = "да" if s.gen_charge else "нет"
            lines.append(
                f"{s.slot}  {s.start_hhmm}   {end}   {s.power_w:9}   {s.voltage_v:6.2f}   "
                f"{s.capacity_pct:3}%   {grid:<4}  {gen:<4}  0x{r[tou.base + 24 + j]:04X}"
            )
    return lines


def encode(r, start, end):
    lines = [
        TITLE,
        f"Модель: {MODEL}",
        f"Серийный номер: {serial_number(r)}",
        f"Начало: {start.isoformat(timespec='seconds')}",
        f"Конец:  {end.isoformat(timespec='seconds')}",
        f"Modbus RTU / адрес {r[1]} / протокол 0x{r[2]:04X} / "
        f"R11 {r[11]:04X} / R13 {r[13]:04X} / R14 {r[14]:04X}",
        "Диапазон 0..809, 810 слов. Нумерация с нуля. Повторное чтение 200..295 совпало.",
        "Показаны сохранённые уставки. Их применение зависит от прошивки, режима и BMS.",
        "Подписи по карте LP1 справочные. Сверяйте с экраном инвертора.",
        *summary(r),
        "",
        "[Исходные данные]",
        "Содержат также телеметрию, счётчики и служебные слова.",
        "Это не образ EEPROM. Не записывайте этот блок обратно в инвертор.",
        "Контрольная сумма в конце охватывает все предыдущие байты UTF-8, включая LF.",
        RAW,
    ]
    lines.extend(f"{i:04d}  {r[i]:5d}  0x{r[i]:04X}" for i in range(SIZE))
    body = ("\n".join(lines) + "\n").encode("utf-8")
    return body + (CHECK + hashlib.sha256(body).hexdigest() + "\n").encode()


def verify(data):
    body, sep, checksum = data.rpartition(CHECK.encode())
    check(
        sep and checksum == (hashlib.sha256(body).hexdigest() + "\n").encode(),
        "Неверная контрольная сумма",
    )
    header, mark, raw = body.decode("utf-8").partition(RAW + "\n")
    check(mark and header.startswith(TITLE + "\n"), "Формат не распознан")
    rows = raw.splitlines()
    check(len(rows) == SIZE, "Неполный набор регистров")
    r = {}
    for i, row in enumerate(rows):
        a, v, x = row.split()
        check(
            int(a) == i and 0 <= int(v) <= 65535 and int(v) == int(x, 16),
            f"Ошибка строки регистра {i}",
        )
        r[i] = int(v)
    check(serial_number(r) == SERIAL and r[0] == 3, "Не совпадает устройство")
    return r


def save(r, start, end):
    data = encode(r, start, end)
    dest = ROOT / f"deye-{start:%Y%m%d-%H%M%S-%f%z}.txt"
    with tempfile.NamedTemporaryFile(dir=ROOT, prefix=".backup-", delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            check(verify(tmp.read_bytes()) == r, "Ошибка сверки с инвертором")
            os.link(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)
    directory = os.open(ROOT, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return dest


def run():
    p = argparse.ArgumentParser(description="Сохранить снимок Deye. Только чтение Modbus FC03.")
    g = p.add_mutually_exclusive_group()
    g.add_argument(
        "--verify",
        nargs="?",
        const="latest",
        metavar="FILE",
        help="Проверить файл или последний снимок без опроса",
    )
    g.add_argument(
        "--show",
        nargs="?",
        const="latest",
        metavar="FILE",
        help="Показать сводку проверенного снимка",
    )
    args = p.parse_args()
    check(len(SERIAL) == 10, "Задайте DEYE_EXPECTED_SERIAL (10 символов)")
    chosen = args.verify or args.show
    if chosen:
        if chosen == "latest":
            files = sorted(ROOT.glob("deye-*.txt"), key=lambda f: f.stat().st_mtime_ns)
            check(files, "Нет снимков")
            dest = files[-1]
        else:
            dest = Path(chosen).expanduser()
        data = dest.read_bytes()
        r = verify(data)
        if args.show:
            print(data.decode().split("[Исходные данные]")[0])
    else:
        os.umask(0o077)
        ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
        check(
            not ROOT.is_symlink()
            and ROOT.stat().st_uid == os.getuid()
            and not ROOT.stat().st_mode & 0o077,
            "Проверьте права каталога (0700)",
        )
        with (ROOT / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            deadline = window()
            start = now()
            with ModbusClient(ModbusConfig(timeout=0.75, retries=0)) as c:
                r = read_all(c, deadline)
            dest = save(r, start, now())
    print(dest)
    print(
        f"Проверено: SHA-256, {len(r)} регистров. Max A Charge {r[210]} А, Grid Charge {r[230]} А."
    )


def main():
    try:
        run()
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as e:
        sys.exit(f"Ошибка: {e}")
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
