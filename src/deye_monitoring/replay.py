"""Read-only historical comparison of Deye and Shelly-assisted recommendations."""

import argparse
import json
import time
from collections import Counter, deque
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from deye_monitoring.adaptive import MIN_A, Controller
from deye_monitoring.adaptive_config import DEFAULTS, Settings, load_settings
from deye_monitoring.history import EXTRA, KYIV, bounds, capture, filename, save, validate

PHASES = "abc"


class SampledController(Controller):
    """Sensitivity study only. One missed 30 s scrape still breaks continuity."""

    MAX_SAMPLE_GAP_S = 45


@dataclass(frozen=True)
class Study:
    phase: str = "auto"
    ceiling: int = 55
    assumed_grid: int | None = None
    assumed_max: int | None = None
    sampled: bool = False
    settings: Settings = DEFAULTS
    bands: tuple[int, int, int] | None = None

    def thresholds(self):
        return self.bands or (
            self.settings.critical_v,
            self.settings.decrease_v,
            self.settings.increase_v,
        )


def clock(t):
    return datetime.fromtimestamp(t, KYIV).isoformat(timespec="seconds")


def align(deye, shelly):
    """Use the last published Shelly sample, never a future or interpolated value."""
    samples = iter(shelly)
    upcoming = next(samples, None)
    previous = None
    for row in deye:
        while upcoming and upcoming["t"] <= row["t"]:
            previous = upcoming
            upcoming = next(samples, None)
        yield row, previous if previous and row["t"] - previous["t"] <= 60 else None


def valid(row):
    return (
        row.get("ok") == 1
        and 0 <= row.get("age", 99) <= 15
        and row.get("connected") in (0, 1)
        and "grid_v" in row
        and "battery_a" in row
        and "grid_w" in row
        and -32768 <= row["grid_w"] <= 32767
        and -32768 <= row["battery_a"] * 100 <= 32767
    )


def registers(row, study, legacy):
    # Only archives without any control words may use explicit legacy assumptions.
    if legacy:
        if study.assumed_grid is None or study.assumed_max is None:
            raise ValueError("Old archive requires --assume-grid-amps and --assume-max-amps")
        settings = {166: 0, 210: study.assumed_max, 230: study.assumed_grid, 232: 1}
    else:
        settings = {k: row[f"r{k}"] for k in (166, 210, 230, 232)}
    if any(v != int(v) or not 0 <= v <= 65535 for v in settings.values()):
        raise ValueError("Invalid control words")
    return {
        **{k: int(v) for k, v in settings.items()},
        59: 2 if row["normal"] == 1 else 0,
        150: round(row["grid_v"] * 10),
        169: round(row["grid_w"]) & 65535,
        186: row["pv1"],
        187: row["pv2"],
        191: round(row["battery_a"] * 100) & 65535,
        194: int(row["connected"]),
        314: row["limit"],
        322: row["alarm"],
        323: row["fault"],
    }


class PhaseEvidence:
    """Accumulate evidence from distinct charge steps with little household load drift."""

    def __init__(self):
        self.steps = deque(maxlen=20)
        self.previous = None

    def observe(self, row, meter):
        if not (
            valid(row)
            and row["connected"]
            and meter
            and all(100 <= meter.get(p + "_v", 0) <= 253 and p + "_w" in meter for p in PHASES)
        ):
            self.previous = None
            return
        last = self.previous
        if last and meter["t"] == last[1]["t"]:
            return
        self.previous = row, meter
        if not last:
            return
        old, before = last
        delta = row["battery_a"] - old["battery_a"]
        if (
            not 55 <= meter["t"] - before["t"] <= 65
            or abs(delta) < 8
            or (old["grid_w"] - row["grid_w"]) * delta <= 0
            or any(abs(meter[p + "_w"] - before[p + "_w"]) >= 100 for p in PHASES)
        ):
            return
        self.steps.append({p for p in PHASES if (meter[p + "_v"] - before[p + "_v"]) * delta > 0})

    def votes(self):
        return {p: sum(p in step for step in self.steps) for p in PHASES}

    def candidate(self):
        votes = self.votes()
        best, second, _ = sorted(PHASES, key=votes.get, reverse=True)
        if (
            len(self.steps) >= 5
            and votes[best] >= 0.8 * len(self.steps)
            and votes[best] - votes[second] >= 2
        ):
            return best
        return None


def assisted_decision(controller, r, t, voltage, thresholds):
    """Apply a separate upstream constraint without altering the measured R150."""
    critical, decrease, increase = thresholds
    target, reason = controller.decide(r, t)
    if not r[194] or (voltage is not None and voltage >= increase):
        return target, reason
    controller.stable = None
    if voltage is None:
        return min(target, r[230]), reason if target < r[230] else "Нет достоверной фазы"
    if voltage < critical:
        return MIN_A, "Глубокая просадка Shelly"
    if voltage < decrease:
        return min(target, max(MIN_A, r[230] - controller.settings.step_down_a)), "Просадка Shelly"
    return min(target, r[230]), reason if target < r[230] else "Нет запаса по Shelly"


def compare(data, study, trace=False):
    """No simulated writes. After a stop start a new independent observation segment."""
    day = date.fromisoformat(data["day"])
    validate(data, day)
    legacy = not any(EXTRA.keys() & r.keys() for r in data["deye"])
    thresholds = study.thresholds()
    engine = SampledController if study.sampled else Controller
    baseline = assisted = None
    evidence = PhaseEvidence()
    stats = Counter(
        dict.fromkeys(
            (
                "connected_samples",
                "offline_samples",
                "unknown_supply",
                "paired_meters",
                "disconnects",
                "disconnects_after_low",
                "disconnects_after_extra_reduction",
                "evaluated",
                "segments",
                "invalid_deye",
                "gaps",
                "grid_sag",
                "below_160",
                "below_160_high_grid",
                "deye_down",
                "deye_up",
                "assisted_down",
                "assisted_up",
                "additional_down",
            ),
            0,
        )
    )
    reasons = Counter()
    events = []
    previous = None
    previous_meter = None
    lowest = None
    last_sag = warning = None
    last_offline = None
    for row, meter in align(data["deye"], data["shelly"]):
        t = row["t"]
        if previous and t - previous["t"] > 45:
            previous = baseline = assisted = last_sag = warning = None
            evidence.previous = None
            stats["gaps"] += 1
        # A pre-reconnection voltage can be inverter output rather than utility power.
        if last_offline is not None and meter and meter["t"] <= last_offline:
            meter = None
        evidence.observe(row, meter)
        if not valid(row):
            previous = baseline = assisted = last_sag = warning = None
            stats["invalid_deye"] += 1
            if trace:
                events.append(dict(time=clock(t), stopped="Invalid or stale Deye sample"))
            continue
        online = bool(row["connected"])
        lost = bool(previous and previous["connected"] and not online)
        if lost:
            stats["disconnects"] += 1
            if last_sag is not None and t - last_sag <= 120:
                stats["disconnects_after_low"] += 1
            if warning is not None and t - warning <= 120:
                stats["disconnects_after_extra_reduction"] += 1
        if not online:
            last_offline = t
            last_sag = warning = None
        previous = row
        phase = evidence.candidate() if study.phase == "auto" else study.phase
        voltage = meter.get(phase + "_v") if phase and meter else None
        if voltage is not None and not 100 <= voltage <= 253:
            voltage = None
        if online:
            stats["connected_samples"] += 1
            if voltage is None:
                stats["unknown_supply"] += 1
            elif meter["t"] != previous_meter:
                stats["paired_meters"] += 1
                if lowest is None or voltage < lowest["supply_v"]:
                    lowest = dict(
                        time=clock(meter["t"]),
                        supply_v=voltage,
                        phase=phase,
                        deye_time=clock(t),
                        grid_v=row["grid_v"],
                        battery_a=row["battery_a"],
                    )
                if voltage < 160:
                    stats["below_160"] += 1
                    if row["grid_v"] >= study.settings.increase_v:
                        stats["below_160_high_grid"] += 1
                if voltage < thresholds[1]:
                    last_sag = meter["t"]
        previous_meter = meter["t"] if meter else None
        event = dict(
            time=clock(t),
            connected=online,
            lost=lost,
            grid_v=row["grid_v"],
            battery_a=row["battery_a"],
            grid_w=row["grid_w"],
            phase=phase,
            supply_v=voltage,
            meter_time=clock(meter["t"]) if meter else None,
        )
        try:
            r = registers(row, study, legacy)
            new_segment = baseline is None or baseline.expected != (r[230], r[210])
            if new_segment:
                baseline = engine(study.ceiling, study.settings)
                assisted = engine(study.ceiling, study.settings)
            target, reason = baseline.decide(r, t)
            limited, why = assisted_decision(assisted, r, t, voltage, thresholds)
            if new_segment:
                stats["segments"] += 1
            if not online:
                stats["offline_samples"] += 1
            else:
                stats["evaluated"] += 1
                if row["grid_v"] < study.settings.decrease_v:
                    stats["grid_sag"] += 1
                for prefix, value in [("deye", target), ("assisted", limited)]:
                    if value < r[230]:
                        stats[prefix + "_down"] += 1
                    if value > r[230]:
                        stats[prefix + "_up"] += 1
                if limited < r[230] <= target:
                    stats["additional_down"] += 1
                    warning = t
            event.update(
                setting=r[230], deye=target, assisted=limited, reason=reason, assisted_reason=why
            )
        except (RuntimeError, KeyError) as exc:
            baseline = assisted = None
            reasons[str(exc)] += 1
            event["stopped"] = str(exc)
        if trace:
            events.append(event)

    start, stop = bounds(day)
    summary = dict(
        day=data["day"],
        end_exclusive=clock(data["end"]),
        partial=data["end"] < stop,
        expected_30s=(data["end"] - start) // 30,
        deye_samples=len(data["deye"]),
        shelly_samples=len(data["shelly"]),
        legacy=legacy,
        phase=study.phase,
        phase_steps=len(evidence.steps),
        phase_votes=evidence.votes(),
        candidate=evidence.candidate(),
        minimum=lowest,
        counts=stats,
        stops=reasons,
    )
    if trace:
        summary["events"] = events
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--prometheus-url")
    source.add_argument("--from-dir", type=Path)
    parser.add_argument("--save-dir", type=Path)
    parser.add_argument(
        "--until", type=datetime.fromisoformat, help="Exclusive ISO end with UTC offset"
    )
    parser.add_argument(
        "--supply-bands",
        type=int,
        nargs=3,
        metavar=("CRITICAL", "DOWN", "UP"),
        help="Shelly thresholds in V (offline only)",
    )
    parser.add_argument("--phase", choices=["auto", *PHASES], default="auto")
    parser.add_argument("--max-amps", type=int, default=55)
    parser.add_argument("--assume-grid-amps", type=int)
    parser.add_argument("--assume-max-amps", type=int)
    parser.add_argument(
        "--sampled", action="store_true", help="Allow 45 s gaps in offline study only"
    )
    parser.add_argument("--trace", action="store_true")
    parser.add_argument("--config", type=Path)
    parser.add_argument("days", type=date.fromisoformat, nargs="+")
    args = parser.parse_args()
    if args.until and (args.until.tzinfo is None or args.from_dir):
        parser.error("--until requires an explicit time zone and --prometheus-url")
    if args.supply_bands:
        low, mid, high = args.supply_bands
        if not 100 <= low < mid < high <= 253:
            parser.error("Expected 100 <= CRITICAL < DOWN < UP <= 253")
    if args.from_dir and args.save_dir:
        parser.error("--save-dir requires --prometheus-url")
    if not 10 <= args.max_amps <= 55 or any(
        v is not None and not 10 <= v <= 135 for v in (args.assume_grid_amps, args.assume_max_amps)
    ):
        parser.error("Invalid ceiling (10..55 A) or historical setting (10..135 A)")
    try:
        study = Study(
            args.phase,
            args.max_amps,
            args.assume_grid_amps,
            args.assume_max_amps,
            args.sampled,
            load_settings(args.config),
            tuple(args.supply_bands) if args.supply_bands else None,
        )
        until = min(time.time(), args.until.timestamp()) if args.until else time.time()
        result = []
        for day in args.days:
            if args.from_dir:
                data = json.loads(filename(args.from_dir, day).read_text(encoding="utf-8"))
            else:
                data = capture(args.prometheus_url, day, until)
            result.append(compare(data, study, args.trace))
            if args.save_dir:
                save(args.save_dir, day, data)
        print(
            json.dumps(
                dict(
                    mode="recommendations_only",
                    sampled=args.sampled,
                    supply_bands=study.thresholds(),
                    max_amps=study.ceiling,
                    assume_grid=study.assumed_grid,
                    assume_max=study.assumed_max,
                    days=result,
                ),
                ensure_ascii=False,
                indent=2,
                allow_nan=False,
            )
        )
    except (KeyError, TypeError, ValueError, OSError, OverflowError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
