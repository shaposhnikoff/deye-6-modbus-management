"""Foreground voltage-based control of Grid Charge (230). Dry run by default."""

import argparse
import fcntl
import json
import math
import os
import sys
import time
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

from deye_monitoring import charge_cli as io
from deye_monitoring.adaptive_config import DEFAULTS, Settings, load_settings
from deye_monitoring.modbus import ModbusClient
from deye_monitoring.snapshot import serial_number

MIN_A = 10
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


def can_raise(r, cfg):
    # Only increase under real grid import with the battery near its limit.
    return (
        r[194] == 1
        and cfg.increase_v * 10 <= r[150] <= 2530
        and signed(r[169]) > 0
        and r[186] + r[187] < 100
        and r[230] * 80 <= -signed(r[191]) <= 13500
    )


@dataclass
class Controller:
    ceiling: int
    settings: Settings = DEFAULTS
    stable: float | None = None
    previous: float | None = None
    expected: tuple[int, int] | None = None
    last_stable: int | None = None
    raised_at: float | None = None
    pending_min: bool = False
    # Failed transitions indexed by the last stable limit, not the failed target.
    # A lower failed transition must not erase a longer-running higher one.
    failures: dict[int, tuple[float, int]] = field(default_factory=dict)

    def critical(self, r):
        return not r[194] or r[150] < self.settings.critical_v * 10

    MAX_SAMPLE_GAP_S = 15

    def decide(self, r, now):
        safe(r)
        cfg = self.settings
        if self.previous is None or not 0 < now - self.previous <= self.MAX_SAMPLE_GAP_S:
            self.stable = None
        self.previous = now
        old = r[230]
        limits = (old, r[210])
        io.require(
            self.expected in (None, limits), "Настройки изменены извне. Управление остановлено."
        )
        self.expected = limits
        cap = min(self.ceiling, r[210], r[314], 55)
        sag = not r[194] or r[150] < cfg.decrease_v * 10
        if sag and self.last_stable is not None and old > self.last_stable:
            base = self.last_stable
            _, prior = self.failures.get(base, (0, 0))
            delay = min(cfg.max_cooldown_s, max(cfg.cooldown_s, prior * 2))
            self.failures[base] = (now + delay, delay)
            self.last_stable = None
        for base, (until, _) in self.failures.items():
            if now < until:
                cap = min(cap, base)
        if sag or self.pending_min or old > cap:
            self.stable = None
            if not r[194]:
                return MIN_A, "подготовка к возврату сети"
            if self.critical(r):
                return MIN_A, "глубокая просадка"
            if self.pending_min:
                return MIN_A, "отложенное снижение после потери сети или просадки"
            if sag:
                return min(cap, max(MIN_A, old - cfg.step_down_a)), "просадка"
            return cap, "ограничение тока"

        if not can_raise(r, cfg):
            self.stable = None
            return old, "удержание"
        if self.stable is None:
            self.stable = now
        ready = now - self.stable >= cfg.stable_s
        if ready:
            self.last_stable = None
            self.failures = {a: entry for a, entry in self.failures.items() if a >= old}
        if old >= cap:
            if old in self.failures and now < self.failures[old][0]:
                return old, "пауза после неудачного шага"
            return old, "удержание"
        if ready:
            return min(old + cfg.step_up_a, cap), "устойчивый запас напряжения"
        return old, "наблюдение перед повышением"

    def blocked(self, r, target, attempts, now):
        # Only a confirmed increase by this session can permit one early rollback.
        urgent = self.critical(r) and target == MIN_A and target < r[230]
        rollback = (
            urgent
            and self.settings.early_rollback
            and self.raised_at is not None
            and bool(attempts)
            and attempts[-1] == self.raised_at
        )
        reason = budget(attempts, now, target > r[230], self.settings, rollback=rollback)
        if reason and urgent:
            self.pending_min = True
        return reason

    def applied(self, r, target, stamp=None):
        self.stable = None
        self.expected = (target, r[210])
        self.last_stable = r[230] if target > r[230] else None
        self.raised_at = stamp if target > r[230] else None
        self.pending_min = False


def budget(attempts, now, increase, cfg=DEFAULTS, *, rollback=False):
    # Keep the last slot of each rolling window for a reduction.
    ages = [now - t for t in attempts]
    if any(not math.isfinite(age) or age < 0 for age in ages):
        raise RuntimeError("Проверьте время и журнал попыток")
    if any(age < 60 for age in ages) and not (
        rollback and not increase and ages[-1] < 60 and all(age >= 60 for age in ages[:-1])
    ):
        return "пауза 60 с"
    if sum(age < 3600 for age in ages) >= cfg.hourly_limit - int(increase):
        return "часовой лимит"
    if sum(age < 86400 for age in ages) >= cfg.daily_limit - int(increase):
        return "суточный лимит"
    return ""


def observe(after):
    if after:
        time.sleep(max(0, after - time.monotonic()))
    # Every sample reads the bus. The cache only gates access between collector polls.
    io.window(adaptive=True)
    stamp = time.monotonic()
    with ModbusClient(io.BUS) as c:
        r = io.block(c, 0, 59)
        io.require(serial_number(r) == io.DEVICE and r[0] == 3, "Чужой инвертор")
        r.update(io.block(c, 150, 232))
        r.update(io.block(c, 314, 323))
    return stamp, r


def apply(controller, r, target):
    def recheck(fresh):
        safe(fresh)
        if early:
            io.require(controller.critical(fresh), "Нет условий для экстренного снижения")
        if time.monotonic() - started > 2:
            raise io.WindowClosed("затянулась проверка, нужен новый расчёт")
        if target > r[230]:
            io.require(can_raise(fresh, controller.settings), "Запас для повышения пропал")
        else:
            # Recompute reductions on fresh input, without changing controller state.
            expected, _ = deepcopy(controller).decide(fresh, time.monotonic())
            io.require(expected == target, "Изменились условия снижения")

    with io.LOG.open("a+", encoding="utf-8") as log:
        fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
        attempts = io.attempt_times(log)
        now = time.time()
        blocked = controller.blocked(r, target, attempts, now)
        if blocked:
            return blocked
        early = bool(attempts) and now - attempts[-1] < 60
        started = time.monotonic()
        try:
            stamp = io.commit(r, target, log, recheck=recheck)
        except io.WindowClosed as exc:
            if controller.critical(r) and target == MIN_A:
                controller.pending_min = True
            return str(exc)
    controller.applied(r, target, stamp)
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
    parser.add_argument("--config", type=Path, help="Параметры алгоритма в YAML")
    args = parser.parse_args()
    cfg = load_settings(args.config)
    io.require(len(io.DEVICE) == 10, "Задайте DEYE_EXPECTED_SERIAL (10 символов)")
    if args.auto and args.max_amps is None:
        parser.error("AUTO требует --max-amps")
    limit = args.max_amps if args.max_amps is not None else 20
    io.require(MIN_A <= limit <= 55, "Допустимо 10..55 А")
    JOURNAL.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with JOURNAL.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Уже запущен deye-adaptive") from exc
        session(args, limit, cfg)


def session(args, limit, cfg):
    controller = Controller(limit, cfg)
    stamp = 0
    if args.auto:
        io.require(sys.stdin.isatty() and sys.stdout.isatty(), "Нужен интерактивный терминал")
        stamp, first = observe(0)
        safe(first)
        io.display(first)
        controller.expected = (first[230], first[210])
        token = f"AUTO {limit}"
        if cfg.early_rollback:
            print("Разрешено одно экстренное снижение до 10 А раньше 60 с после повышения.")
            token += " ROLLBACK"
        print(f"Разрешить автоматические изменения R230 от 10 до {limit} А до Ctrl+C?")
        io.require(input(f"Введите {token} для запуска: ").strip() == token, "Отмена")
    while True:
        if args.auto:
            io.require(sys.stdin.isatty() and sys.stdout.isatty(), "Сеанс завершён")
        stamp, r = observe(stamp + cfg.poll_s if stamp else 0)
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
                pending_min=controller.pending_min,
                last_stable=controller.last_stable,
                cooldown_s=max(
                    (
                        max(0, math.ceil(until - controller.previous))
                        for until, _ in controller.failures.values()
                    ),
                    default=0,
                ),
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
