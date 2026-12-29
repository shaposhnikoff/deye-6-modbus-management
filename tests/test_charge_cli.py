import tempfile
from unittest.mock import MagicMock, patch

import pytest

from deye_monitoring import charge_cli as d


@pytest.fixture(autouse=True)
def pin_device(monkeypatch):
    monkeypatch.setattr(d, "DEVICE", "TEST000001")


def regs():
    r = {i: 0 for i in range(324)}
    r.update({i + 3: int.from_bytes(d.DEVICE.encode()[2 * i : 2 * i + 2], "big") for i in range(5)})
    r.update({59: 2, 150: 2220, 194: 1, 210: 45, 230: 45, 314: 320})
    return r


@pytest.mark.parametrize(
    "value,old,delta,expect",
    [
        (55, 45, {}, "verified"),
        (56, 45, {}, "blocked"),
        (55, 45, {314: 50}, "blocked"),
        (20, 45, {}, "verified"),
        (20, 45, {194: 0}, "verified"),
        (35, 20, {}, "verified"),
        (20, 20, {}, "same"),
        (20, 45, {314: 10}, "blocked"),
        (35, 20, {194: 0}, "blocked"),
        (35, 20, {150: 1990}, "blocked"),
        (32, 25, {210: 30}, "blocked"),
        (46, 45, {}, "blocked"),
        (0, 45, {}, "blocked"),
        (10, 45, {59: 4}, "blocked"),
        (20, 45, {3: 0}, "blocked"),
        (20, 45, {322: 1}, "blocked"),
        (20, 45, {323: 1}, "blocked"),
        (20, 45, {230: 25}, "blocked"),
        (20, 45, {210: 30}, "blocked"),
        (20, 45, {}, "timeout"),
        (20, 45, {}, "mismatch"),
    ],
)
def test_commit(value, old, delta, expect):
    r = regs()
    r[230] = old
    if value >= 55:
        r[210] = 55
    before = r.copy()
    r.update(delta)
    if delta.get(194) == 0:
        before[194] = 0

    def write(i, x):
        if expect == "timeout":
            raise RuntimeError("timeout")
        if expect != "mismatch":
            r[i] = x

    c = MagicMock()
    c.read_holding_registers.side_effect = lambda start, count: [
        r[i] for i in range(start, start + count)
    ]
    c.write_register.side_effect = write
    with (
        tempfile.TemporaryFile(mode="w+") as f,
        patch.object(d, "WriteClient") as wc,
        patch.object(d, "window"),
        patch.object(d.time, "sleep"),
    ):
        wc.return_value.__enter__.return_value = c
        if expect in ("blocked", "timeout", "mismatch"):
            with pytest.raises(RuntimeError):
                d.commit(before, value, f)
        else:
            d.commit(before, value, f)
        if expect in ("verified", "timeout", "mismatch"):
            c.write_register.assert_called_once_with(230, value)
        else:
            c.write_register.assert_not_called()
        if expect == "verified":
            assert r[230] == value
        f.seek(0)
        if expect in ("timeout", "mismatch"):
            assert "uncertain" in f.read()


@pytest.mark.parametrize("answer", ["25", "", "45"])
def test_confirmation(answer, tmp_path):
    with (
        patch.object(d, "commit") as c,
        patch.object(d.sys.stdin, "isatty", return_value=True),
        patch.object(d.sys.stdout, "isatty", return_value=True),
        patch("builtins.input", return_value=answer),
        patch.object(d, "LOG", tmp_path / "log"),
    ):
        if answer == "25":
            with pytest.raises(RuntimeError):
                d.change(regs(), 25)
        else:
            d.change(regs(), 25)
        assert c.call_count == int(answer == "45")
        d.change(regs(), 45)
        assert c.call_count == int(answer == "45")
        if answer == "45":
            with d.LOG.open("a") as log:
                d.record(log, "attempt", 45, 20)
            with pytest.raises(RuntimeError):
                d.change(regs(), 25)
            assert c.call_count == 1
