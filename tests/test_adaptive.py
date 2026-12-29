"""Exercise decisions and the real write path with a memory-only inverter."""

import json
import sys
from unittest.mock import MagicMock

import pytest

from deye_monitoring import adaptive as a


@pytest.fixture
def r(monkeypatch, tmp_path):
    monkeypatch.setattr(a.io, "DEVICE", "TEST000001")
    monkeypatch.setattr(a.io, "LOG", tmp_path / "attempts")
    monkeypatch.setattr(a, "JOURNAL", tmp_path / "journal")
    regs = dict.fromkeys(range(324), 0)
    for i in range(5):
        regs[3 + i] = int.from_bytes(a.io.DEVICE[2 * i : 2 * i + 2].encode(), "big")
    regs.update(
        {
            0: 3,
            59: 2,
            150: 2200,
            169: 1500,
            191: 65536 - 2000,
            194: 1,
            210: 55,
            230: 20,
            232: 1,
            314: 320,
        }
    )
    return regs


def test_outage_and_recovery(r):
    c = a.Controller(45)
    r[194] = 0
    assert c.decide(r, 0)[0] == 10  # voltage may still show the old value
    c.applied(r, 10)
    r[230] = 10
    r[194] = 1
    r[191] = 65536 - 1000
    for t in range(10, 310, 10):
        assert c.decide(r, t)[0] == 10
    assert c.decide(r, 310)[0] == 15
    c.applied(r, 15)
    r[230] = 15
    r[150] = 2010
    assert c.decide(r, 320)[0] == 10


@pytest.mark.parametrize(
    "voltage,expected", [(1999, 10), (2000, 25), (2049, 25), (2050, 35), (2149, 35)]
)
def test_hysteresis(r, voltage, expected):
    r[230] = 35
    r[150] = voltage
    assert a.Controller(45).decide(r, 0)[0] == expected


@pytest.mark.parametrize(
    "key,value",
    [
        (314, 0),
        (314, 65535),
        (59, 4),
        (232, 0),
        (322, 1),
        (323, 4),
        (166, 1000),
        (150, 0),
        (150, 2540),
        (194, 2),
        (230, 0),
        (210, 65535),
    ],
)
def test_reject(r, key, value):
    r[key] = value
    with pytest.raises(RuntimeError):
        a.Controller(45).decide(r, 0)


@pytest.mark.parametrize(
    "key,value", [(169, 65535), (186, 500), (187, 200), (191, 500), (191, 65535)]
)
def test_no_steps_without_confirmed_grid_charging(r, key, value):
    r[key] = value
    c = a.Controller(30)
    for t in range(0, 330, 10):
        assert c.decide(r, t)[0] == 20


def test_gap_and_override(r):
    c = a.Controller(30)
    for t in range(0, 300, 10):
        c.decide(r, t)
    assert c.decide(r, 350)[0] == 20
    r[230] = 25
    with pytest.raises(RuntimeError, match="извне"):
        c.decide(r, 360)


def test_limits(r):
    r[314] = 23
    r[210] = 22
    c = a.Controller(30)
    for t in range(0, 300, 10):
        c.decide(r, t)
    assert c.decide(r, 300)[0] == 22
    r[314] = 14
    assert c.decide(r, 310)[0] == 14


def test_rolling_budget():
    now = 90000
    assert a.budget([now - 59], now, False)
    assert not a.budget([now - 60], now, False)
    for n, age in [(9, 100), (29, 5000)]:
        assert a.budget([now - age] * n, now, True)
        assert not a.budget([now - age] * n, now, False)
        assert a.budget([now - age] * (n + 1), now, False)
    assert not a.budget([now - 86401] * 50, now, True)


def test_default_is_dry(monkeypatch, r):
    r[150] = 1990
    monkeypatch.setattr(sys, "argv", ["deye-adaptive"])
    monkeypatch.setattr(a, "observe", lambda _: (1, r))
    monkeypatch.setattr(a.io, "WriteClient", lambda *_: pytest.fail("writer"))
    a.run()
    assert not a.io.LOG.exists()
    assert json.loads(a.JOURNAL.read_text())["target"] == 10


def test_auto_requires_confirmation(monkeypatch, r):
    monkeypatch.setattr(sys, "argv", ["deye-adaptive", "--auto", "--max-amps", "25"])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(a, "observe", lambda _: (1, r))
    monkeypatch.setattr("builtins.input", lambda _: "AUTO 20")
    with pytest.raises(RuntimeError, match="Отмена"):
        a.run()
    assert not a.io.LOG.exists()


@pytest.mark.parametrize("drift", [False, True])
def test_only_230_and_recheck(monkeypatch, r, drift):
    c = a.Controller(30)
    r[150] = 1995
    before = r.copy()
    target, _ = c.decide(before, 10)
    if drift:
        r[150] = 2200
    client = MagicMock()
    client.__enter__.return_value = client
    client.read_holding_registers.side_effect = lambda i, n: [r[x] for x in range(i, i + n)]
    client.write_register.side_effect = lambda i, x: r.update({i: x})
    monkeypatch.setattr(a.io, "WriteClient", lambda _: client)
    monkeypatch.setattr(a.io, "window", lambda **_: None)
    if drift:
        with pytest.raises(RuntimeError, match="условия"):
            a.apply(c, before, target)
        client.write_register.assert_not_called()
    else:
        a.apply(c, before, target)
        assert a.apply(c, before, target) == "пауза 60 с"
        client.write_register.assert_called_once_with(230, 10)
        assert c.expected == (10, 55)


def test_interactive_session_stops_after_operator_change(monkeypatch, r):
    monkeypatch.setattr(sys, "argv", ["deye-adaptive", "--auto", "--max-amps", "20"])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "AUTO 20")
    r[194] = 0
    readings = iter([(1, r.copy()), (2, r.copy()), (3, r.copy())])
    monkeypatch.setattr(a, "observe", lambda _: next(readings))
    client = MagicMock()
    client.__enter__.return_value = client
    client.read_holding_registers.side_effect = lambda i, n: [r[x] for x in range(i, i + n)]
    client.write_register.side_effect = lambda i, x: r.update({i: x})
    monkeypatch.setattr(a.io, "WriteClient", lambda _: client)
    monkeypatch.setattr(a.io, "window", lambda **_: None)
    with pytest.raises(RuntimeError, match="извне"):
        a.run()
    client.write_register.assert_called_once_with(230, 10)
    assert json.loads(a.JOURNAL.read_text())["mode"] == "AUTO"


def test_stale_cache_fails_before_bus(monkeypatch, tmp_path, r):
    cache = tmp_path / "state.json"
    cache.write_text(json.dumps(dict(online=True, interval=10, serial=a.io.DEVICE, unix=1)))
    monkeypatch.setattr(a.io, "CACHE", cache)
    times = iter([0, 1, 20])
    monkeypatch.setattr(a.io.time, "monotonic", lambda: next(times))
    monkeypatch.setattr(a, "ModbusClient", lambda *_: pytest.fail("bus opened"))
    with pytest.raises(RuntimeError, match="свежего"):
        a.observe(0)
