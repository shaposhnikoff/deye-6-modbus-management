"""Build the Grafana dashboard JSON from a compact panel description.

The dashboard is generated so panel ids, grid positions and datasource references stay
consistent. Commit the generated file; the test suite fails if it drifts.

Run with:  uv run python tools/build_dashboard.py
"""

from __future__ import annotations

import json
import pathlib

TARGET = (
    pathlib.Path(__file__).resolve().parent.parent / "Monitoring/grafana/dashboards/deye-6k.json"
)

DATASOURCE = {"type": "prometheus", "uid": "${DS_PROMETHEUS}"}

UNIT = {
    "watts": "watt",
    "volts": "volt",
    "amperes": "amp",
    "celsius": "celsius",
    "kwh": "kwatth",
    "percent": "percent",
    "hertz": "hertz",
}


def target(expr: str, legend: str, ref_id: str = "A", *, instant: bool = False) -> dict:
    return {
        "datasource": DATASOURCE,
        "expr": expr,
        "legendFormat": legend,
        "refId": ref_id,
        "instant": instant,
    }


def timeseries(
    title: str,
    targets: list[dict],
    grid: tuple[int, int, int, int],
    unit: str = "short",
    description: str = "",
) -> dict:
    x, y, w, h = grid
    return {
        "type": "timeseries",
        "title": title,
        "description": description,
        "datasource": DATASOURCE,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "custom": {"fillOpacity": 8, "lineWidth": 2, "showPoints": "never"},
            },
            "overrides": [],
        },
        "options": {
            "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
            "tooltip": {"mode": "multi", "sort": "desc"},
        },
        "targets": targets,
    }


def stat(
    title: str,
    targets: list[dict],
    grid: tuple[int, int, int, int],
    unit: str = "short",
    thresholds: list[dict] | None = None,
    description: str = "",
) -> dict:
    x, y, w, h = grid
    return {
        "type": "stat",
        "title": title,
        "description": description,
        "datasource": DATASOURCE,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "thresholds": {"mode": "absolute", "steps": thresholds or []},
            },
            "overrides": [],
        },
        "options": {
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "colorMode": "value",
            "graphMode": "area",
            "justifyMode": "auto",
            "textMode": "auto",
        },
        "targets": targets,
    }


def tou_table(grid: tuple[int, int, int, int]) -> dict:
    """One row per Time-of-Use slot, built from the deye_tou_slot_info label set."""
    x, y, w, h = grid
    return {
        "type": "table",
        "title": "Time of Use schedule",
        "description": (
            "One row per slot. Start is HH:MM as on the inverter screen. "
            "Grid/Gen/GM/BU/CH are the charge-enable bits."
        ),
        "datasource": DATASOURCE,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "fieldConfig": {
            "defaults": {"custom": {"align": "auto", "cellOptions": {"type": "auto"}}},
            "overrides": [
                {
                    "matcher": {"id": "byName", "options": "Slot"},
                    "properties": [{"id": "custom.width", "value": 70}],
                },
                {
                    "matcher": {"id": "byRegexp", "options": "^(Grid|Gen|GM|BU|CH)$"},
                    "properties": [
                        {
                            "id": "mappings",
                            "value": [
                                {
                                    "type": "value",
                                    "options": {
                                        "off": {"text": "off", "index": 0},
                                        "on": {"text": "ON", "index": 1},
                                    },
                                }
                            ],
                        },
                        {"id": "custom.align", "value": "center"},
                    ],
                },
            ],
        },
        "options": {
            "showHeader": True,
            "cellHeight": "sm",
            "sortBy": [{"displayName": "Slot", "desc": False}],
        },
        "targets": [
            {
                "datasource": DATASOURCE,
                "expr": 'deye_tou_slot_info{job="deye-modbus"}',
                "format": "table",
                "instant": True,
                "legendFormat": "__auto",
                "refId": "A",
            }
        ],
        "transformations": [
            {"id": "labelsToFields", "options": {"mode": "columns"}},
            {
                "id": "organize",
                "options": {
                    "excludeByName": {
                        "Time": True,
                        "__name__": True,
                        "group": True,
                        "serial": True,
                        "job": True,
                        "instance": True,
                        "Value": True,
                    },
                    "indexByName": {
                        "slot": 0,
                        "start": 1,
                        "power_w": 2,
                        "voltage_v": 3,
                        "soc_pct": 4,
                        "grid": 5,
                        "gen": 6,
                        "gm": 7,
                        "bu": 8,
                        "ch": 9,
                    },
                    "renameByName": {
                        "slot": "Slot",
                        "start": "Start",
                        "power_w": "Power W",
                        "voltage_v": "Voltage V",
                        "soc_pct": "SoC %",
                        "grid": "Grid",
                        "gen": "Gen",
                        "gm": "GM",
                        "bu": "BU",
                        "ch": "CH",
                    },
                },
            },
        ],
    }


def row(title: str, y: int) -> dict:
    """An expanded row header spanning the full width."""
    return {
        "type": "row",
        "title": title,
        "collapsed": False,
        "gridPos": {"x": 0, "y": y, "w": 24, "h": 1},
        "panels": [],
    }


def battery_bms_panels(y: int) -> list[dict]:
    """The "Battery / BMS" row: inverter-side battery metrics next to what the BMS reports."""
    flag_thresholds = [{"color": "green", "value": None}, {"color": "red", "value": 1}]
    return [
        row("Battery / BMS", y),
        timeseries(
            "SOC: inverter vs BMS",
            [
                target("deye_battery_percent", "inverter", "A"),
                target("deye_bms_soc_percent", "BMS", "B"),
            ],
            (0, y + 1, 12, 8),
            "percent",
        ),
        timeseries(
            "Voltage: inverter vs BMS",
            [
                target("deye_battery_voltage_volts", "inverter", "A"),
                target("deye_bms_voltage_volts", "BMS", "B"),
                target("deye_bms_charge_voltage_volts", "BMS charge voltage", "C"),
            ],
            (12, y + 1, 12, 8),
            "volt",
        ),
        timeseries(
            "Current: inverter vs BMS",
            [
                target("deye_battery_current_amperes", "inverter", "A"),
                target("deye_bms_current_amperes", "BMS", "B"),
            ],
            (0, y + 9, 12, 8),
            "amp",
            "Negative values charge the battery.",
        ),
        timeseries(
            "Battery power",
            [target("deye_battery_power_watts", "battery", "A")],
            (12, y + 9, 12, 8),
            "watt",
            "Negative values charge the battery.",
        ),
        timeseries(
            "Temperature: inverter vs BMS",
            [
                target("deye_battery_temperature_celsius", "inverter", "A"),
                target("deye_bms_temperature_celsius", "BMS", "B"),
            ],
            (0, y + 17, 12, 8),
            "celsius",
        ),
        timeseries(
            "BMS charge / discharge limits",
            [
                target("deye_bms_charge_current_limit_amperes", "charge limit", "A"),
                target("deye_bms_discharge_current_limit_amperes", "discharge limit", "B"),
            ],
            (12, y + 17, 12, 8),
            "amp",
            "Current limits requested by the BMS. A charge limit of 0 A blocks charging.",
        ),
        stat(
            "BMS alarm flags",
            [target("deye_bms_alarm_flags", "alarm", "A", instant=True)],
            (0, y + 25, 6, 5),
            "short",
            flag_thresholds,
            "Raw bitfield from the BMS; 0 means no alarm.",
        ),
        stat(
            "BMS fault flags",
            [target("deye_bms_fault_flags", "fault", "A", instant=True)],
            (6, y + 25, 6, 5),
            "short",
            flag_thresholds,
            "Raw bitfield from the BMS; 0 means no fault.",
        ),
        stat(
            "Battery energy today",
            [
                target("deye_daily_battery_charge_kwh", "charged", "A", instant=True),
                target("deye_daily_battery_discharge_kwh", "discharged", "B", instant=True),
            ],
            (12, y + 25, 12, 5),
            "kwatth",
        ),
    ]


def build() -> dict:
    """Assemble the dashboard document."""
    panels = [
        stat(
            "PV power now",
            [target("sum(deye_pv1_power_watts)", "PV", "A", instant=True)],
            (0, 0, 6, 5),
            "watt",
            [{"color": "blue", "value": None}],
        ),
        stat(
            "Battery SOC",
            [target("deye_battery_percent", "SOC", "A", instant=True)],
            (6, 0, 6, 5),
            "percent",
            [
                {"color": "red", "value": None},
                {"color": "orange", "value": 20},
                {"color": "green", "value": 50},
            ],
        ),
        stat(
            "DC temperature",
            [target("deye_dc_temperature_celsius", "DC", "A", instant=True)],
            (12, 0, 3, 5),
            "celsius",
            [
                {"color": "green", "value": None},
                {"color": "orange", "value": 65},
                {"color": "red", "value": 75},
            ],
        ),
        stat(
            "AC temperature",
            [target("deye_ac_temperature_celsius", "AC", "A", instant=True)],
            (15, 0, 3, 5),
            "celsius",
            [
                {"color": "green", "value": None},
                {"color": "orange", "value": 65},
                {"color": "red", "value": 75},
            ],
        ),
        stat(
            "Data age",
            [target("deye_data_age_seconds", "age", "A", instant=True)],
            (18, 0, 3, 5),
            "s",
            [
                {"color": "green", "value": None},
                {"color": "orange", "value": 60},
                {"color": "red", "value": 180},
            ],
        ),
        stat(
            "Scrape success",
            [target("deye_scrape_success", "success", "A", instant=True)],
            (21, 0, 3, 5),
            "short",
            [{"color": "red", "value": None}, {"color": "green", "value": 1}],
        ),
        timeseries(
            "PV power",
            [
                target("deye_pv1_power_watts", "PV1", "A"),
                target("deye_pv2_power_watts", "PV2", "B"),
            ],
            (0, 5, 12, 8),
            "watt",
        ),
        timeseries(
            "Battery power",
            [target("deye_battery_power_watts", "battery", "A")],
            (12, 5, 12, 8),
            "watt",
            "Negative values charge the battery.",
        ),
        timeseries(
            "PV string",
            [
                target("deye_pv1_voltage_volts", "PV1 voltage", "A"),
                target("deye_pv1_current_amperes", "PV1 current", "B"),
            ],
            (0, 13, 12, 8),
            "short",
            "Mixed units on purpose: voltage and current share the string shape.",
        ),
        timeseries(
            "Battery voltage and current",
            [
                target("deye_battery_voltage_volts", "voltage", "A"),
                target("deye_battery_current_amperes", "current", "B"),
            ],
            (12, 13, 12, 8),
        ),
        timeseries(
            "Grid",
            [
                target("deye_grid_power_watts", "power", "A"),
                target("deye_grid_voltage_volts", "voltage", "B"),
                target("deye_grid_frequency_hertz", "frequency", "C"),
            ],
            (0, 21, 12, 8),
        ),
        timeseries(
            "Load",
            [
                target("deye_load_power_watts", "power", "A"),
                target("deye_load_l1_voltage_volts", "voltage", "B"),
            ],
            (12, 21, 12, 8),
        ),
        timeseries(
            "Inverter status",
            [
                target("deye_running_status", "{{status}}", "A"),
            ],
            (0, 29, 12, 6),
            "short",
            "One-hot series: exactly one status is 1 at any time.",
        ),
        stat(
            "Energy today",
            [
                target("deye_daily_pv_production_kwh", "PV", "A", instant=True),
                target("deye_daily_load_consumption_kwh", "load", "B", instant=True),
                target("deye_daily_energy_bought_kwh", "grid", "C", instant=True),
            ],
            (12, 29, 12, 6),
            "kwatth",
        ),
        tou_table((0, 45, 24, 10)),
        *battery_bms_panels(55),
    ]

    for index, panel in enumerate(panels, start=1):
        panel["id"] = index

    return {
        "annotations": {"list": []},
        "editable": True,
        "graphTooltip": 1,
        "links": [],
        "panels": panels,
        "refresh": "30s",
        "schemaVersion": 39,
        "tags": ["deye", "inverter", "solar"],
        "templating": {
            "list": [
                {
                    "name": "DS_PROMETHEUS",
                    "label": "Prometheus",
                    "type": "datasource",
                    "query": "prometheus",
                    "current": {"text": "Prometheus", "value": "deye-prometheus"},
                    "hide": 0,
                    "refresh": 1,
                    "regex": "",
                },
                {
                    "name": "instance",
                    "label": "Instance",
                    "type": "query",
                    "datasource": DATASOURCE,
                    "query": 'label_values(up{job="deye-modbus"}, instance)',
                    "definition": 'label_values(up{job="deye-modbus"}, instance)',
                    "includeAll": True,
                    "multi": True,
                    "refresh": 2,
                },
            ]
        },
        "time": {"from": "now-24h", "to": "now"},
        "timezone": "browser",
        "title": "Deye 6K",
        "uid": "deye-6k",
        "version": 1,
        "weekStart": "",
    }


def main() -> None:
    """Write the dashboard JSON with a trailing newline."""
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(json.dumps(build(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {TARGET.name}")


if __name__ == "__main__":
    main()
