"""Read raw, unresampled scrapes and retain only the signals needed for replay."""

import json
import math
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import urlopen
from zoneinfo import ZoneInfo

from deye_monitoring.metrics import metric_name
from deye_monitoring.snapshot import CHARGE_WORDS, Reading

KYIV = ZoneInfo("Europe/Kyiv")
EXTRA = {
    f"r{address}": metric_name(Reading(name, 0, unit, address, "charge"))
    for address, (name, unit) in CHARGE_WORDS.items()
}
DEYE = {
    "ok": "deye_scrape_success",
    "age": "deye_data_age_seconds",
    "normal": "deye_running_status",
    "connected": "deye_grid_connected_status",
    "grid_v": "deye_grid_l1_voltage_volts",
    "grid_w": "deye_grid_power_watts",
    "battery_a": "deye_battery_current_amperes",
    "pv1": "deye_pv1_power_watts",
    "pv2": "deye_pv2_power_watts",
    "limit": "deye_bms_charge_current_limit_amperes",
    "alarm": "deye_bms_alarm_flags",
    "fault": "deye_bms_fault_flags",
}
SHELLY = {
    phase + suffix: f"shelly_phase_{phase}_{metric}"
    for phase in "abc"
    for suffix, metric in [("_v", "voltage_volts_voltage"), ("_w", "active_power_watts_power")]
}


def bounds(day: date):
    start = datetime.combine(day, datetime.min.time(), KYIV)
    return int(start.timestamp()), int((start + timedelta(days=1)).timestamp())


def fetch(url, job, fields, start, end):
    """Prometheus instant query with a range selector returns original sample timestamps."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.fragment:
        raise ValueError("Expected a Prometheus HTTP(S) base URL")
    names = {v: k for k, v in fields.items()}
    selector = '{job="' + job + '",__name__=~"' + "|".join(names) + '"}'
    # Prometheus ranges are left-open and right-closed. Trim back to [start, end).
    params = urlencode({"query": f"{selector}[{end - start + 1}s]", "time": end})
    with urlopen(url.rstrip("/") + "/api/v1/query?" + params, timeout=30) as response:
        body = json.load(response)
    if (
        body.get("status") != "success"
        or body.get("warnings")
        or body["data"]["resultType"] != "matrix"
    ):
        raise ValueError(f"Incomplete response for {job}")
    rows = {}
    seen = set()
    for series in body["data"]["result"]:
        labels = series["metric"]
        key = names[labels["__name__"]]
        if key == "normal" and labels.get("status") != "normal":
            continue
        if key in seen:
            raise ValueError(f"Ambiguous {job} series for {key}")
        seen.add(key)
        for t, value in series["values"]:
            if start <= t < end:
                row = rows.setdefault(t, {"t": t})
                if key in row:
                    raise ValueError(f"Duplicate {job} sample for {key}")
                if math.isfinite(float(value)):
                    row[key] = float(value)
    return [rows[t] for t in sorted(rows)]


def capture(url, day, until):
    start, stop = bounds(day)
    end = min(stop, int(until))
    if end <= start:
        raise ValueError("No elapsed time for this date")
    return {
        "version": 1,
        "day": day.isoformat(),
        "end": end,
        "deye": fetch(url, "deye-modbus", DEYE | EXTRA, start, end),
        "shelly": fetch(url, "shelly_json", SHELLY, start, end),
    }


def validate(data, day):
    start, stop = bounds(day)
    if data["version"] != 1 or data["day"] != day.isoformat() or not start < data["end"] <= stop:
        raise ValueError("Invalid replay date, end or format")
    for source in ("deye", "shelly"):
        previous = start - 1
        for row in data[source]:
            if not previous < row["t"] < data["end"] or row["t"] < start:
                raise ValueError(f"Invalid {source} timeline")
            if not all(type(v) in (int, float) and math.isfinite(v) for v in row.values()):
                raise ValueError(f"Invalid {source} value")
            previous = row["t"]
    if not data["deye"]:
        raise ValueError("No Deye data for this date")


def filename(folder: Path, day: date):
    return folder / f"deye-replay-{day.isoformat()}.json"


def save(folder, day, data):
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(filename(folder, day), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, allow_nan=False)
