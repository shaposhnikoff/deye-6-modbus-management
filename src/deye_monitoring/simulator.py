"""Offline closed-loop grid and relay simulator. One tick is one virtual second."""

import argparse
import csv
import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path

from deye_monitoring.adaptive import Controller
from deye_monitoring.adaptive_config import DEFAULTS, load_settings


@dataclass(frozen=True)
class Supply:
    volts: float = 230
    ohms: float = 2
    load_w: int = 300

    def __post_init__(self):
        if not (
            (self.volts == 0 or 100 <= self.volts <= 253)
            and 0 <= self.ohms <= 100
            and 0 <= self.load_w <= 20000
        ):
            raise ValueError("Ожидается 0 или 100..253 В, 0..100 Ом и 0..20000 Вт")

    def loaded(self, amps):
        # High-voltage solution of U = U0 - R * P / U, unity power factor.
        power = self.load_w + 52 * amps / 0.94
        discriminant = self.volts**2 - 4 * self.ohms * power
        return (self.volts + math.sqrt(discriminant)) / 2 if discriminant >= 0 else 0


OFF = Supply(0)
WEAK = Supply()
SCENARIOS = {
    "stable": {0: Supply(230, 0.3)},
    "weak": {0: WEAK},
    "brownout": {0: Supply(230, 3.5, 500)},
    "outage": {0: WEAK, 301: OFF, 315: WEAK},
    "kettle": {0: WEAK, 301: Supply(load_w=2350), 421: WEAK},
    "day": {
        0: OFF,
        6 * 3600: WEAK,
        6 * 3600 + 950: Supply(load_w=2350),
        6 * 3600 + 1100: WEAK,
        7 * 3600: OFF,
        18 * 3600: Supply(222, 2.5),
        19 * 3600: Supply(230, 0.6),
        20 * 3600: OFF,
    },
}


def load_profile(path: Path) -> dict[int, Supply]:
    profile = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = csv.reader(f, strict=True)
        if next(rows, []) != ["at_s", "voltage_v", "resistance_ohm", "load_w"]:
            raise ValueError("Ожидается заголовок at_s,voltage_v,resistance_ohm,load_w")
        previous = -1
        for stamp, volts, resistance, load in rows:
            t = int(stamp)
            if not previous < t < 86400:
                raise ValueError("Время должно возрастать в пределах суток")
            profile[t] = Supply(float(volts), float(resistance), int(load))
            previous = t
    if 0 not in profile:
        raise ValueError("Профиль должен начинаться с нулевой секунды")
    return profile


@dataclass
class Result:
    trips: int = 0
    connected_s: int = 0
    battery_wh: float = 0
    minimum_v: float | None = None
    writes: int = 0
    blocked_samples: int = 0
    events: list = field(default_factory=list)


def registers(amps, volts, load):
    online = int(volts > 0)
    return {
        59: 2,
        150: round(volts * 10),
        166: 0,
        169: round(load + 52 * amps / 0.94) * online,
        186: 0,
        187: 0,
        191: (-amps * 100 * online) & 65535,
        194: online,
        210: 55,
        230: amps,
        232: 1,
        314: 135,
        322: 0,
        323: 0,
    }


def simulate(
    profile,
    *,
    seconds=86400,
    initial=20,
    ceiling=55,
    fixed=False,
    trip_v=180,
    delay=2,
    reconnect=60,
    settings=DEFAULTS,
):
    if not (1 <= seconds <= 86400 and 10 <= initial <= 55 and 10 <= ceiling <= 55):
        raise ValueError("Ожидается 1..86400 с и ток 10..55 А")
    if not (100 <= trip_v <= 230 and delay >= 1 and reconnect >= 1):
        raise ValueError("Проверьте порог реле (100..230 В) и задержки (от 1 с)")
    result = Result()
    controller = Controller(ceiling, settings)
    amps = initial
    attempts = []
    resume = low = 0
    line = profile[0]
    last_block = ""
    for t in range(seconds):
        line = profile.get(t, line)
        volts = line.loaded(amps) if line.volts and t >= resume else 0
        if line.volts and t >= resume:
            low = low + 1 if volts < trip_v else 0
            if low >= delay or volts < 100:
                result.trips += 1
                result.events.append(dict(t=t, event="trip", amps=amps, volts=round(volts, 1)))
                resume = t + reconnect
                volts = 0
                low = 0
        else:
            low = 0
        if volts:
            result.connected_s += 1
            result.minimum_v = min(result.minimum_v or volts, volts)
            result.battery_wh += amps * 52 / 3600
        if fixed or t % settings.poll_s:
            continue
        r = registers(amps, volts, line.load_w)
        target, reason = controller.decide(r, t)
        if target == amps:
            last_block = ""
            continue
        blocked = controller.blocked(r, target, attempts, t)
        if blocked:
            if blocked != last_block:
                result.events.append(dict(t=t, event="blocked", target=target, reason=blocked))
            last_block = blocked
            result.blocked_samples += 1
            continue
        last_block = ""
        result.events.append(dict(t=t, event="write", old=amps, new=target, reason=reason))
        result.writes += 1
        attempts.append(t)
        controller.applied(r, target, t)
        amps = target

    result.battery_wh = round(result.battery_wh, 2)
    if result.minimum_v is not None:
        result.minimum_v = round(result.minimum_v, 1)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--scenario", choices=SCENARIOS, default="day")
    source.add_argument("--profile", type=Path, help="CSV with step changes of grid and load")
    parser.add_argument("--seconds", type=int, default=86400)
    parser.add_argument("--initial", type=int, default=20)
    parser.add_argument("--max-amps", type=int, default=55)
    parser.add_argument("--trip-v", type=int, default=180)
    parser.add_argument("--delay", type=int, default=2)
    parser.add_argument("--reconnect", type=int, default=60)
    parser.add_argument("--trace", action="store_true")
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    try:
        settings = load_settings(args.config)
        profile = load_profile(args.profile) if args.profile else SCENARIOS[args.scenario]
    except (ValueError, OSError, csv.Error) as exc:
        parser.error(str(exc))
    results = {}
    for mode in ("fixed", "adaptive"):
        try:
            result = simulate(
                profile,
                seconds=args.seconds,
                initial=args.initial,
                ceiling=args.max_amps,
                fixed=mode == "fixed",
                trip_v=args.trip_v,
                delay=args.delay,
                reconnect=args.reconnect,
                settings=settings,
            )
        except ValueError as exc:
            parser.error(str(exc))
        results[mode] = asdict(result)
        if not args.trace:
            del results[mode]["events"]
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
