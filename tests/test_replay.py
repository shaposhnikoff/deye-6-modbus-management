import io
import json
import sys
from datetime import date
from urllib.parse import parse_qs, urlsplit

import pytest

from deye_monitoring import adaptive, history, replay
from deye_monitoring.exporter import Sample, render
from deye_monitoring.snapshot import decode_all

DAY = date(2026, 12, 18)
START, END = history.bounds(DAY)
LEGACY = replay.Study("c", 55, 55, 55, bands=(160, 170, 185))


def sample(t=0, **changes):
    row = dict(
        t=START + t,
        ok=1,
        age=3,
        normal=1,
        connected=1,
        grid_v=220,
        grid_w=2200,
        battery_a=-39,
        pv1=0,
        pv2=0,
        limit=120,
        alarm=0,
        fault=0,
    )
    return row | changes


def meter(t=0, volts=151):
    return dict(t=START + t, a_v=220, b_v=225, c_v=volts, a_w=200, b_w=300, c_w=100)


def archive(rows, meters=()):
    return dict(version=1, day=DAY.isoformat(), end=END, deye=rows, shelly=list(meters))


def test_prometheus_uses_raw_samples_and_exclusive_boundaries(monkeypatch):
    def read(url, timeout):
        params = parse_qs(urlsplit(url).query)
        assert params["query"] == [
            '{job="deye-modbus",__name__=~"deye_grid_l1_voltage_volts"}[86401s]'
        ]
        assert params["time"] == [str(END)]
        result = [
            dict(
                metric={"__name__": "deye_grid_l1_voltage_volts"},
                values=[[START - 0.2, "221"], [START, "219"], [START + 30.7, "NaN"], [END, "216"]],
            )
        ]
        return io.BytesIO(
            json.dumps(
                dict(status="success", data=dict(resultType="matrix", result=result))
            ).encode()
        )

    monkeypatch.setattr(history, "urlopen", read)
    rows = history.fetch(
        "https://example.org", "deye-modbus", {"v": "deye_grid_l1_voltage_volts"}, START, END
    )
    assert rows == [{"t": START, "v": 219}, {"t": START + 30.7}]


def test_reject_ambiguous_sources(monkeypatch):
    series = dict(metric={"__name__": "metric"}, values=[[START, "123"]])
    body = dict(status="success", data=dict(resultType="matrix", result=[series, series]))
    monkeypatch.setattr(history, "urlopen", lambda *a, **kw: io.BytesIO(json.dumps(body).encode()))
    with pytest.raises(ValueError, match="Ambiguous"):
        history.fetch("http://example.org", "job", {"key": "metric"}, START, END)


def test_local_day_and_partial_capture(monkeypatch):
    assert replay.clock(START) == "2026-12-18T00:00:00+02:00"
    assert END - START == 86400
    monkeypatch.setattr(history, "fetch", lambda *args: [sample()])
    data = history.capture("unused", DAY, START + 3600)
    assert replay.compare(data, LEGACY)["partial"]
    with pytest.raises(ValueError, match="elapsed"):
        history.capture("unused", DAY, START)


def test_causal_alignment_missing_and_stale():
    rows = [sample(t) for t in (0, 30, 60, 90, 120)]
    meters = [meter(5), meter(95, 210)]
    paired = list(replay.align(rows, meters))
    assert [m for r, m in paired] == [None, meters[0], meters[0], None, meters[1]]
    result = replay.compare(archive(rows, meters), LEGACY, True)
    assert [e["assisted"] for e in result["events"]] == [55, 10, 10, 55, 55]
    assert result["counts"]["below_160"] == 1
    assert result["counts"]["additional_down"] == 2
    assert result["counts"]["below_160_high_grid"] == 1


@pytest.mark.parametrize("volts,amps", [(150.5, 10), (160, 45), (169.9, 45), (170, 55), (185, 55)])
def test_supply_thresholds_are_independent(volts, amps):
    event = replay.compare(archive([sample()], [meter(0, volts)]), LEGACY, True)["events"][0]
    assert event["deye"] == 55 and event["assisted"] == amps


def test_deye_sag_always_wins_even_without_shelly():
    event = replay.compare(archive([sample(grid_v=195)]), LEGACY, True)["events"][0]
    assert event["assisted"] == event["deye"] == 10


def test_unknown_phase_inhibits_increase_and_missed_poll_resets_timer():
    samples = [sample(t) for t in range(0, 301, 30)]
    meters = [meter(t, 220) for t in range(0, 301, 60)]
    strict = replay.Study("c", 55, 40, 55)
    assert not replay.compare(archive(samples, meters), strict)["counts"]["deye_up"]
    study = replay.Study("auto", 55, 40, 55, True)
    result = replay.compare(archive(samples, meters), study)
    assert result["counts"]["deye_up"] == 1 and not result["counts"]["assisted_up"]
    sampled = replay.Study("c", 55, 40, 55, True)
    assert replay.compare(archive(samples, meters), sampled)["counts"]["assisted_up"] == 1
    del samples[5]
    assert not replay.compare(archive(samples, meters), sampled)["counts"]["deye_up"]


def test_signal_before_loss_is_not_counted_twice():
    samples = [sample(), sample(30, connected=0), sample(60), sample(90, connected=0)]
    result = replay.compare(archive(samples, [meter()]), LEGACY, True)
    assert result["counts"]["disconnects"] == 2
    assert result["counts"]["disconnects_after_extra_reduction"] == 1
    assert result["events"][2]["supply_v"] is None


def test_stop_and_gaps_do_not_manufacture_transitions():
    samples = [
        sample(),
        sample(30, limit=0),
        sample(60, age=20),
        sample(90, connected=0),
        sample(120),
        sample(200, connected=0),
    ]
    result = replay.compare(archive(samples), LEGACY)
    assert sum(result["stops"].values()) == 1
    assert result["counts"]["invalid_deye"] == 1
    assert result["counts"]["gaps"] == 1 and not result["counts"]["disconnects"]


def test_phase_inference_needs_distinct_controlled_steps():
    evidence = replay.PhaseEvidence()
    for i in range(6):
        row = sample(60 * i, battery_a=-50 + i * 9, grid_w=2800 - i * 480)
        evidence.observe(row, meter(60 * i, 160 + 4 * i))
        evidence.observe(row, meter(60 * i, 160 + 4 * i))
        assert evidence.candidate() == ("c" if i == 5 else None)
    evidence.observe(sample(360, battery_a=-30, grid_w=1700), meter(360, 150) | {"b_w": 1100})
    assert len(evidence.steps) == 5


def test_recorded_settings_win_and_missing_control_word_stops():
    words = dict(r166=0, r210=35, r230=30, r232=1)
    data = archive([sample(**words), sample(30), sample(60, **(words | {"r166": 20}))])
    result = replay.compare(data, LEGACY, True)
    assert not result["legacy"] and result["events"][0]["deye"] == 30
    assert sum(result["stops"].values()) == 2
    with pytest.raises(ValueError, match="assume"):
        replay.compare(archive([sample()]), replay.Study())


def test_extra_metrics_use_existing_words_and_preserve_zero():
    readings, _ = decode_all({166: 0, 210: 55, 230: 20, 232: 1}, include_zero=True)
    text = render(Sample(readings=tuple(readings)))
    for metric in history.EXTRA.values():
        assert metric + "{" in text
    assert {r.address: r.value for r in readings} == {166: 0, 210: 55, 230: 20, 232: 1}


def test_offline_cli_never_opens_network_or_bus(monkeypatch, tmp_path, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("network or inverter access")

    monkeypatch.setattr(history, "urlopen", forbidden)
    monkeypatch.setattr(adaptive, "ModbusClient", forbidden)
    monkeypatch.setattr(adaptive.io, "WriteClient", forbidden)
    monkeypatch.setattr(adaptive, "apply", forbidden)
    data = archive([sample()], [meter()])
    history.save(tmp_path, DAY, data)
    with pytest.raises(FileExistsError):
        history.save(tmp_path, DAY, data)
    assert history.filename(tmp_path, DAY).stat().st_mode & 0o077 == 0
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "deye-replay",
            "--from-dir",
            str(tmp_path),
            "--assume-max-amps",
            "55",
            "--assume-grid-amps",
            "55",
            "--phase",
            "c",
            "--trace",
            str(DAY),
        ],
    )
    replay.main()
    result = json.loads(capsys.readouterr().out)
    assert result["days"][0]["events"][0]["assisted"] == 10


@pytest.mark.parametrize(
    "rows", [[sample(), sample()], [sample(-1)], [sample(grid_v=float("nan"))]]
)
def test_bad_timeline(rows):
    with pytest.raises(ValueError):
        replay.compare(archive(rows), LEGACY)
