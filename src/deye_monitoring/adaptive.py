"""Foreground voltage-based control of Grid Charge (230). Dry run by default."""

import argparse
import fcntl
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from deye_monitoring import charge_cli as io
from deye_monitoring.modbus import ModbusClient
from deye_monitoring.snapshot import serial_number

MIN_A = 10
STABLE_S = 300
JOURNAL = Path.home() / ".local/state/deye/adaptive.jsonl"


def signed(word: int) -> int:
    return word if word < 32768 else word - 65536


def safe(r):
    io.require(r[59] == 2 and not (r[322] or r[323]), "Инвертор или BMS сообщает ошибку")
    io.require(r[166] == 0, "Есть мощность на GEN или неизвестен статус генератора")
    io.require(r[232] & 1, "Grid Charge выключен")
    io.require(r[194] in (0, 1), "Некорректный статус сети")
    io.require(MIN_A <= r[230] <= 135 and MIN_A <= r[210] <= 135, "Проверьте уставки зарядки")
    io.require(MIN_A <= r[314] <= 1000, "BMS ограничила заряд или нет данных")
    if r[194]:
        io.require(1000 <= r[150] <= 2530, "GRID вне диапазона контроллера")


def can_raise(r):
    # Only increase under real grid import with the battery near its limit.
    return (
        r[194] == 1
        and 2150 <= r[150] <= 2530
        and signed(r[169]) > 0
        and r[186] + r[187] < 100
        and r[230] * 80 <= -signed(r[191]) <= 13500
    )


@dataclass
class Controller:
    ceiling: int
    stable: float | None = None
    previous: float | None = None
    expected: tuple[int, int] | None = None

    def decide(self, r, now):
        safe(r)
        if self.previous is None or not 0 < now - self.previous <= 15:
            self.stable = None
        self.previous = now
        old = r[230]
        limits = (old, r[210])
        io.require(
            self.expected in (None, limits), "Настройки изменены извне. Управление остановлено."
        )
        self.expected = limits
        cap = min(self.ceiling, r[210], r[314], 55)
        if can_raise(r) and old < cap:
            if self.stable is None:
                self.stable = now
            if now - self.stable >= STABLE_S:
                return min(old + 5, cap), "устойчивый запас напряжения"
            return old, "наблюдение перед повышением"
        self.stable = None
        if not r[194]:
            return MIN_A, "подготовка к возврату сети"
        if r[150] < 2000:
            return MIN_A, "глубокая просадка"
        if r[150] < 2050:
            return min(cap, max(MIN_A, old - 10)), "просадка"
        if old > cap:
            return cap, "ограничение тока"
        return old, "удержание"

    def applied(self, r, target):
        self.stable = None
        self.expected = (target, r[210])


def budget(attempts, now, increase):
    # Keep the last slot of each rolling window for a reduction.
    ages = [now - t for t in attempts]
    if any(age < 60 for age in ages):
        return "пауза 60 с"
    if sum(age < 3600 for age in ages) >= 10 - int(increase):
        return "часовой лимит"
    if sum(age < 86400 for age in ages) >= 30 - int(increase):
        return "суточный лимит"
    return ""


def observe(after):
    stamp = io.window(write=True, after=after)
    with ModbusClient(io.BUS) as c:
        r = io.block(c, 0, 59)
        io.require(serial_number(r) == io.DEVICE and r[0] == 3, "Чужой инвертор")
        r.update(io.block(c, 150, 232))
        r.update(io.block(c, 314, 323))
    return stamp, r


def apply(controller, r, target):
    def recheck(fresh):
        safe(fresh)
        if target > r[230]:
            io.require(can_raise(fresh), "Запас для повышения пропал")
        else:
            # Recompute reductions on fresh input, without changing controller state.
            expected, _ = Controller(controller.ceiling).decide(fresh, time.monotonic())
            io.require(expected == target, "Изменились условия снижения")

    with io.LOG.open("a+", encoding="utf-8") as log:
        fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
        blocked = budget(io.attempt_times(log), time.time(), target > r[230])
        if blocked:
            return blocked
        io.commit(r, target, log, recheck=recheck)
    controller.applied(r, target)
    return "подтверждено чтением"


def report(data):
    JOURNAL.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if JOURNAL.exists() and JOURNAL.stat().st_size >= 5_000_000:
        JOURNAL.replace(JOURNAL.with_suffix(".jsonl.1"))
    with JOURNAL.open("a", encoding="utf-8") as f:
        print(json.dumps(data, ensure_ascii=False), file=f)
    print(
        f"{time.strftime('%H:%M:%S')} {data['mode']} | GRID {data['grid_v']} В "
        f"| {data['current']} → {data['target']} А | {data['reason']} | {data['result']}",
        flush=True,
    )


def run():
    parser = argparse.ArgumentParser(
        allow_abbrev=False, description="Контроль Grid Charge. По умолчанию один расчёт."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--watch", action="store_true", help="Расчёт в цикле без записи")
    mode.add_argument("--auto", action="store_true", help="Запись R230 в текущем сеансе")
    parser.add_argument("--max-amps", type=int, help="Потолок тока 10..55 А, обязателен для AUTO")
    args = parser.parse_args()
    io.require(len(io.DEVICE) == 10, "Задайте DEYE_EXPECTED_SERIAL (10 символов)")
    if args.auto and args.max_amps is None:
        parser.error("AUTO требует --max-amps")
    limit = args.max_amps if args.max_amps is not None else 20
    io.require(MIN_A <= limit <= 55, "Допустимо 10..55 А")
    controller = Controller(limit)
    stamp = 0
    if args.auto:
        io.require(sys.stdin.isatty() and sys.stdout.isatty(), "Нужен интерактивный терминал")
        stamp, first = observe(0)
        safe(first)
        io.display(first)
        controller.expected = (first[230], first[210])
        token = f"AUTO {limit}"
        print(f"Разрешить автоматические изменения R230 от 10 до {limit} А до Ctrl+C?")
        io.require(input(f"Введите {token} для запуска: ").strip() == token, "Отмена")
    while True:
        if args.auto:
            io.require(sys.stdin.isatty() and sys.stdout.isatty(), "Сеанс завершён")
        stamp, r = observe(stamp)
        target, reason = controller.decide(r, time.monotonic())
        result = "без записи"
        if args.auto and target != r[230]:
            result = apply(controller, r, target)
        report(
            dict(
                ts=time.time(),
                mode="AUTO" if args.auto else "DRY RUN",
                grid_v=r[150] / 10,
                connected=bool(r[194]),
                current=r[230],
                target=target,
                reason=reason,
                result=result,
                load_w=signed(r[178]),
                grid_w=signed(r[169]),
            )
        )
        if not (args.auto or args.watch):
            return


def main():
    os.umask(0o077)
    try:
        run()
    except (KeyboardInterrupt, EOFError):
        sys.exit(130)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        sys.exit(f"Остановлено: {exc}")


if __name__ == "__main__":
    main()
