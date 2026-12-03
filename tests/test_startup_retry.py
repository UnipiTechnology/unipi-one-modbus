"""Devices appearing late during boot (issue #9)."""
import asyncio
import functools
import sys
import types

import pytest

from unipi_one_modbus import retry
from unipi_one_modbus.rpcmethods import Units

fast_retry = functools.partial(retry.open_with_retry, first_delay=0.01, max_delay=0.01)


@pytest.fixture(autouse=True)
def clean_units():
    yield
    Units.clear()


class Flaky:
    """Callable failing `fails` times before returning `result`."""

    def __init__(self, fails, result, exc=FileNotFoundError):
        self.fails, self.result, self.exc = fails, result, exc
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        if self.calls <= self.fails:
            raise self.exc("not yet")
        return self.result


def test_open_with_retry():
    opener = Flaky(2, "dev")

    async def aopener():
        return opener()

    assert asyncio.run(fast_retry("dev", aopener)) == "dev"
    assert opener.calls == 3


def test_gpiochip_waits_for_chip(monkeypatch):
    gpiod = pytest.importorskip("gpiod")
    from gpiod.line import Value
    from unipi_one_modbus.gpiod import gpiochip

    class FakeRequest:
        def get_values(self, lines):
            return [Value.ACTIVE for _ in lines]

    request = FakeRequest()
    request_lines = Flaky(2, request)
    monkeypatch.setattr(gpiod, "request_lines", request_lines)
    monkeypatch.setattr(gpiochip, "open_with_retry", fast_retry)

    seen = []

    async def callback(values):
        seen.append(dict(values))

    chip = gpiochip.GpioChip("GPIOTEST", "/run/unipi-plc/by-sys/RO_EMO1/gpiochip")
    chip.register_callback([0, 1], callback)
    asyncio.run(chip.run())

    assert request_lines.calls == 3
    assert chip.request is request
    assert seen == [{0: 1, 1: 1}]


def test_mcp342x_waits_for_adc(monkeypatch):
    class Attr:
        def __init__(self, value):
            self.value = value

    class Channel:
        attrs = {"sampling_frequency": Attr("3"), "scale": Attr("0.5"), "raw": Attr("4")}

    device = types.SimpleNamespace(channels=[Channel(), Channel()])
    lookups = []

    class LocalContext:
        def find_device(self, name):
            # driver binds the ADC only on the third lookup
            lookups.append(name)
            return device if len(lookups) >= 3 else None

    monkeypatch.setitem(sys.modules, "iio", types.SimpleNamespace(LocalContext=LocalContext))
    monkeypatch.delitem(sys.modules, "unipi_one_modbus.iio.mcp342x", raising=False)
    from unipi_one_modbus.iio import mcp342x
    monkeypatch.setattr(mcp342x, "open_with_retry", fast_retry)

    async def scenario():
        adc = mcp342x.Mcp342x("ADCTEST", "1-0068")
        results = asyncio.Queue()

        async def port():
            await results.put(await adc.measure_port(0, 18, 1))

        adc.register_port(port)
        task = asyncio.create_task(adc.run())
        try:
            return await asyncio.wait_for(results.get(), 2)
        finally:
            task.cancel()

    assert asyncio.run(scenario()) == 2.0  # raw 4 * scale 0.5
    assert lookups == ["1-0068"] * 3


def test_exit_code_on_unit_failure(monkeypatch):
    from unipi_one_modbus import starter

    class Broken:
        name = "BROKEN"

        async def run(self):
            raise RuntimeError("boom")

    class Fine:
        name = "FINE"

        async def run(self):
            return None

    Units.append(Fine())
    assert asyncio.run(starter.run()) is True
    Units.append(Broken())
    assert asyncio.run(starter.run()) is False
