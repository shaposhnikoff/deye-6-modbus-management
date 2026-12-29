import json
import sys
from pathlib import Path

import pytest

from deye_monitoring import adaptive, simulator
from deye_monitoring.adaptive_config import Settings, load_settings
from deye_monitoring.simulator import SCENARIOS, Supply, load_profile, simulate


def writes(result):
    return [(e["t"], e["new"]) for e in result.events if e["event"] == "write"]


def test_sag_and_relay_reconnect():
    assert Supply(230, 0).loaded(55) == 230
    assert Supply().loaded(20) > Supply().loaded(25) > 0
    assert Supply(220, 10).loaded(55) == 0
    result = simulate({0: Supply(222, 2.5)}, initial=55, seconds=125, fixed=True)
    assert [e["t"] for e in result.events] == [1, 62, 123]
    assert result.connected_s == 3
    assert result.battery_wh == round(3 * 55 * 52 / 3600, 2)


def test_short_outage_is_not_forgotten_during_quiet_period():
    result = simulate(SCENARIOS["outage"], seconds=2102)
    assert writes(result) == [(300, 25), (360, 10), (661, 15), (962, 20), (2101, 25)]
    assert result.blocked_samples == 59


def test_repeat_failure_doubles_cooldown_then_caps_it():
    line = Supply()
    profile = {0: line}
    for t in (301, 2102, 5703):
        profile[t] = Supply(0)
        profile[t + 10] = line
    result = simulate(profile, seconds=9400, settings=Settings(max_cooldown_s=3600))
    assert [t for t, a in writes(result) if a == 25] == [300, 2101, 5702, 9303]


def test_relay_can_beat_default_pause_and_slow_polling():
    def kettle(cfg):
        return simulate(SCENARIOS["kettle"], seconds=500, trip_v=192, settings=cfg)

    assert kettle(Settings()).trips == 1
    fast = kettle(Settings(early_rollback=True))
    assert fast.trips == 0
    assert writes(fast) == [(300, 25), (301, 10)]
    assert kettle(Settings(early_rollback=True, poll_s=10)).trips == 1


def test_day_is_offline_and_honors_budgets(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("live I/O or real clock")

    monkeypatch.setattr(adaptive, "ModbusClient", forbidden)
    monkeypatch.setattr(adaptive.io, "WriteClient", forbidden)
    monkeypatch.setattr(adaptive.io, "window", forbidden)
    monkeypatch.setattr(adaptive, "report", forbidden)
    monkeypatch.setattr(adaptive.time, "sleep", forbidden)
    fixed = simulate(SCENARIOS["day"], initial=55, fixed=True)
    auto = simulate(SCENARIOS["day"], initial=55)
    assert fixed.trips > 0 and not fixed.writes
    assert auto.trips == 0 and auto.connected_s == 10800
    assert 0 < auto.writes <= 30
    for t, current in writes(auto):
        assert 10 <= current <= 55
        assert sum(t - 3600 < stamp <= t for stamp, _ in writes(auto)) <= 10


def test_cli_csv_and_json(tmp_path, monkeypatch, capsys):
    profile = tmp_path / "grid.csv"
    profile.write_text("at_s,voltage_v,resistance_ohm,load_w\n0,230,0.2,10\n30,0,0,0\n")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "deye-sim",
            "--profile",
            str(profile),
            "--seconds",
            "40",
            "--trace",
            "--config",
            "deploy/adaptive.yaml",
        ],
    )
    simulator.main()
    results = json.loads(capsys.readouterr().out)
    assert results["fixed"]["connected_s"] == 30
    assert results["adaptive"]["events"][0]["new"] == 10


@pytest.mark.parametrize(
    "rows",
    [
        "",
        "1,230,2,0",
        "0,nan,0,0",
        "0,230,-1,0",
        "0,230,0,-1",
        "0,230,0,0\n0,230,1,2",
    ],
)
def test_reject_bad_profile(tmp_path, rows):
    path = tmp_path / "bad.csv"
    path.write_text("at_s,voltage_v,resistance_ohm,load_w\n" + rows)
    with pytest.raises(ValueError):
        load_profile(path)


def test_example_matches_defaults():
    assert load_settings(Path("deploy/adaptive.yaml")) == load_settings(None)


@pytest.mark.parametrize(
    "text",
    [
        "auto: true",
        "step_up_a: 6",
        "stable_s: 0",
        "hourly_limit: 11",
        "daily_limit: 31",
        "early_rollback: 1",
        "poll_s: true",
        "increase_v: 210",
        "decrease_v: 215",
        "poll_s: 1\npoll_s: 10",
        "poll_s: [",
        "[]",
        "max_cooldown_s: 600",
    ],
)
def test_unsafe_settings(tmp_path, text):
    path = tmp_path / "bad.yaml"
    path.write_text(text)
    with pytest.raises(ValueError):
        load_settings(path)


def test_brownout_at_150_volts():
    line = SCENARIOS["brownout"]
    fixed = simulate(line, seconds=3600, initial=55, trip_v=150, fixed=True)
    auto = simulate(line, seconds=3600, initial=55, trip_v=150)
    assert fixed.minimum_v == 143.7 and fixed.trips == 59
    assert writes(auto) == [(0, 10)]
    assert auto.trips == 0 and auto.battery_wh > fixed.battery_wh


def test_second_trip_at_same_step_is_delayed():
    result = simulate(SCENARIOS["weak"], seconds=2400, trip_v=215)
    assert [e["t"] for e in result.events if e["event"] == "trip"] == [302, 2104]
    assert (963, 20) in writes(result)
    assert (2102, 25) in writes(result)


def test_brief_moderate_sag_rolls_back_to_previous_stable_limit():
    profile = {0: Supply(), 301: Supply(load_w=1450), 305: Supply()}
    assert 200 < profile[301].loaded(25) < 205
    result = simulate(profile, seconds=2000)
    assert writes(result) == [(300, 25), (360, 20)]
