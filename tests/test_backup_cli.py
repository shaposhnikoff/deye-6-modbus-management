import time
from datetime import datetime
from unittest.mock import patch

import pytest

from deye_monitoring import backup_cli as b


@pytest.fixture(autouse=True)
def pin_device(monkeypatch):
    monkeypatch.setattr(b, "SERIAL", "TEST000001")


class Bus:
    def __init__(self):
        self.m = [0] * 810
        self.m[0] = 3
        self.m[3:8] = [int.from_bytes(b.SERIAL[i : i + 2].encode(), "big") for i in range(0, 10, 2)]
        self.m[210] = 55
        self.m[230] = 20
        self.m[248] = 255
        self.m[250:256] = [100, 700, 900, 1300, 1700, 2300]
        self.m[256:262] = [6000] * 6
        self.m[262:268] = [4900] * 6
        self.m[268:274] = [100] * 6
        self.m[274:280] = [7] * 6
        self.m[809] = 65535

    def read_holding_registers(self, start, count):
        assert 0 < count <= 125
        return self.m[start : start + count]


def test_save(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "ROOT", tmp_path)
    bus = Bus()
    r = b.read_all(bus, time.monotonic() + 10)
    stamp = datetime.now().astimezone()
    p = b.save(r, stamp, stamp)
    data = p.read_bytes()
    assert list(b.verify(data).values()) == bus.m
    assert p.stat().st_mode & 0o777 == 0o600
    assert "23:00   01:00" in data.decode()
    for bad in (data[:-2], data.replace(b"0xFFFF", b"0xFFFFF"), data.replace(b"55", b"99")):
        with pytest.raises(ValueError):
            b.verify(bad)
    with pytest.raises(FileExistsError):
        b.save(r, stamp, stamp)
    assert p.read_bytes() == data and list(tmp_path.iterdir()) == [p]
    with patch.object(b, "verify", side_effect=ValueError), pytest.raises(ValueError):
        b.save(r, stamp, stamp)
    assert list(tmp_path.iterdir()) == [p]


@pytest.mark.parametrize("failure", ["timeout", "partial", "serial", "expired", "drift"])
def test_abort(failure, tmp_path, monkeypatch):
    monkeypatch.setattr(b, "ROOT", tmp_path)
    bus = Bus()
    if failure == "serial":
        bus.m[3] = 0
    get = bus.read_holding_registers

    def read(i, n):
        if failure == "timeout" and i == 500:
            raise TimeoutError
        if failure == "drift" and i == 200:
            bus.m[230] = 42
        return get(i, n - 1 if failure == "partial" and i == 800 else n)

    bus.read_holding_registers = read
    with pytest.raises((TimeoutError, ValueError)):
        b.read_all(bus, 0 if failure == "expired" else time.monotonic() + 10)
    assert not list(tmp_path.iterdir())
