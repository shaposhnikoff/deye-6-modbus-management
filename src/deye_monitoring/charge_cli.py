"""Manual Deye SUN-6K grid charging limit. No background control or service changes."""

import argparse
import fcntl
import json
import os
import sys
import time
from pathlib import Path

from deye_monitoring.modbus import ModbusClient, ModbusConfig
from deye_monitoring.snapshot import serial_number
from deye_monitoring.write import WriteClient

DEVICE = os.getenv("DEYE_EXPECTED_SERIAL", "").strip()
CACHE = Path(os.getenv("DEYE_CACHE_PATH", "/run/deye/state.json"))
LOG = Path("/var/log/deye/grid-charge.jsonl")
BUS = ModbusConfig(timeout=0.65, retries=0)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


class WindowClosed(RuntimeError):
    """Adaptive writes must not wait on an old recommendation."""


def window(write=False, after=0, *, adaptive=False):
    # The installed collector opens exclusively for ~1.2s every 10s.
    # Only request a short exclusive window just after its successful poll.
    max_age = 3 if write else 6
    if adaptive:
        max_age = 6 if write else 5
    deadline = time.monotonic() + 14
    while time.monotonic() < deadline:
        s = json.loads(CACHE.read_text())
        require(len(DEVICE) == 10 and s["serial"] == DEVICE, "Неверный серийный номер в кеше")
        require(s["interval"] == 10, "Изменился период опроса мониторинга")
        age = time.time() - s["unix"]
        if (
            s["online"] is True
            and not s.get("error")
            and s["unix"] > after
            and 0.1 <= age <= max_age
        ):
            return s["unix"]
        if adaptive and write:
            raise WindowClosed("окно записи закрыто, нужен новый расчёт")
        time.sleep(0.15)
    raise RuntimeError("Нет свежего успешного опроса. Проверьте deye-monitoring.")


def block(c, first, last):
    return dict(enumerate(c.read_holding_registers(first, last - first + 1), first))


def snapshot(c):
    return block(c, 150, 230)


def display(r):
    voltage = r[150] / 10
    grid = {0: "отключена", 1: "подключена"}.get(r[194], "статус неизвестен")
    current = (r[191] - 65536 if r[191] >= 32768 else r[191]) / 100
    flow = "разряд" if current > 0 else "заряд" if current < 0 else "покой"
    print(
        f"{time.strftime('%H:%M:%S')}  Сеть {grid} | GRID {voltage:.1f} В | "
        f"LOAD {r[157] / 10:.1f} В | АКБ {flow} {abs(current):.2f} А | "
        f"Grid Charge [230] {r[230]} А | Max A Charge [210] {r[210]} А",
        flush=True,
    )


def validate(r, target):
    require(10 <= target <= 55, "Диапазон утилиты от 10 до 55 А")
    require(0 <= r[230] <= 135 and 0 < r[210] <= 135, "Неверные лимиты")
    require(target <= r[210], "Выше общего лимита 210")
    require(r[194] in (0, 1), "Неизвестное состояние сети")
    if target > r[230]:
        require(r[230] > 0, "Исходный лимит нулевой. Проверьте настройки на экране.")
        require(
            r[194] == 1 and 2100 <= r[150] <= 2530,
            "Повышение заблокировано. Проверьте GRID и подключение сети.",
        )


def record(f, event, old, new, **extra):
    data = dict(ts=time.time(), sn=DEVICE, event=event, register=230, old=old, new=new, **extra)
    f.write(json.dumps(data) + "\n")
    f.flush()
    os.fsync(f.fileno())
    return data["ts"]


def commit(before, target, log, *, recheck=None):
    # Never wait for the operator with the serial port open.
    window(write=True, adaptive=recheck is not None)
    with WriteClient(BUS) as c:
        unit = block(c, 3, 59)
        require(len(DEVICE) == 10 and serial_number(unit) == DEVICE, "Подключён другой инвертор")
        require(unit[59] == 2, "Инвертор не в штатном режиме")
        bms = block(c, 314, 323)
        require(not (bms[322] or bms[323]), "Предупреждение или ошибка BMS")
        require(target <= bms[314] <= 1000, "Недостаточный или неизвестный лимит BMS")
        r = snapshot(c)

        require(
            all(r[k] == before[k] for k in (210, 230, 194)),
            "Изменились настройки или статус сети. Запустите заново.",
        )
        if recheck is not None:
            recheck({**unit, **bms, **r, **block(c, 231, 232)})
        validate(r, target)
        old = r[230]
        if target == old:
            return
        stamp = record(log, "attempt", old, target, grid_v=r[150] / 10)
        try:
            c.write_register(230, target)
            time.sleep(0.35)
            got = block(c, 210, 230)
            require(
                got[230] == target and got[210] == r[210],
                f"Прочитано 230={got[230]}, 210={got[210]}",
            )
            record(log, "verified", old, target)
        except BaseException as exc:
            print(
                "Запись не подтверждена. Сверьте экран Deye. Автоповтора нет.",
                file=sys.stderr,
            )
            record(log, "uncertain", old, target, error=str(exc))
            raise
    print(f"Проверено чтением: Grid Charge {old} → {target} А, Max A Charge {got[210]} А.")
    return stamp


def attempt_times(log):
    log.seek(0)
    return [e["ts"] for e in map(json.loads, log) if e["event"] == "attempt"]


def change(r, target):
    if target == r[230]:
        print("Уже установлено. Запись не нужна.")
        return
    validate(r, target)
    print(f"План: только Grid Charge [230] {r[230]} → {target} А.")
    require(sys.stdin.isatty() and sys.stdout.isatty(), "Нужен интерактивный терминал")
    if not r[194]:
        print("Сеть отключена. После подключения проверьте применение лимита.")
    answer = input(
        "Сверьте Batt Set2 → Grid Charge → A. Для записи введите текущее "
        "значение с экрана, Enter для отмены: "
    ).strip()
    if not answer:
        print("Отмена.")
        return
    require(answer == str(r[230]), "Значение не совпало. Записи не было.")
    with LOG.open("a+", encoding="utf-8") as log:
        fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
        last = max(attempt_times(log), default=0)
        require(
            time.time() - last >= 60,
            "Пауза между попытками записи составляет 60 секунд",
        )
        commit(r, target, log)


def run():
    parser = argparse.ArgumentParser(
        description="Лимит зарядки от сети в амперах АКБ. По умолчанию только чтение."
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("watch", help="Обновление после каждого опроса, выход Ctrl+C")
    setter = sub.add_parser("set", help="Изменить только 230 с ручным подтверждением")
    setter.add_argument("amps", type=int, help="10..55 А")
    args = parser.parse_args()
    require(len(DEVICE) == 10, "Задайте DEYE_EXPECTED_SERIAL (10 символов)")
    stamp = 0
    while True:
        stamp = window(after=stamp)
        with ModbusClient(BUS) as c:
            require(serial_number(block(c, 3, 7)) == DEVICE, "Подключён другой инвертор")
            r = snapshot(c)
        display(r)
        if args.command == "set":
            change(r, args.amps)
        if args.command != "watch":
            break


def main():
    os.umask(0o077)
    try:
        run()
    except (KeyboardInterrupt, EOFError):
        sys.exit(130)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        sys.exit(f"Ошибка: {exc}")


if __name__ == "__main__":
    main()
