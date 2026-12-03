"""Modbus exceptions when hardware cannot be reached (issue #3)."""
import asyncio
import functools

import pytest

pytest.importorskip("gpiod")
from gpiod.line import Value
from pymodbus.client import AsyncModbusTcpClient
from pymodbus.constants import ExcCodes

from unipi_one_modbus import rpcmethods as virtual
from unipi_one_modbus.gpiod.gpiochip import GpioChip
from unipi_one_modbus.gpiod.regcoils import RegCoils
from unipi_one_modbus.modbus.registers import ModbusRegisters
from unipi_one_modbus.modbus.server import ModbusServer
from unipi_one_modbus.modbus.slavemap import ModbusSlaveMap
from unipi_one_modbus.rpcmethods import Units

UNIT = 1
RELAY_REG = 1
DUMMY_REG = 2


@pytest.fixture(autouse=True)
def clean_units():
    yield
    Units.clear()


class FakeRequest:
    """gpiod line request of an I2C expander which can stop responding."""

    def __init__(self):
        self.state = {}
        self.fail = False
        self.ignore_set = False

    def get_values(self, lines):
        if self.fail:
            raise OSError(110, "Connection timed out")
        return [Value.ACTIVE if self.state.get(pin) else Value.INACTIVE for pin in lines]

    def set_values(self, linedata):
        if self.fail:
            raise OSError(110, "Connection timed out")
        if not self.ignore_set:
            self.state.update(((pin, value == Value.ACTIVE) for pin, value in linedata.items()))

    def release(self):
        pass


class Dummy(virtual.RegisterProvider):
    """Register provider without hardware, always available."""

    name = "DUMMY"

    def create_register_map(self, datastore):
        datastore[DUMMY_REG] = 42
        return {DUMMY_REG: None}


async def start(monkeypatch):
    request = FakeRequest()

    async def fake_open(self):
        return request

    monkeypatch.setattr(GpioChip, "_open", fake_open)
    monkeypatch.setattr(GpioChip, "_recover",
                        functools.partialmethod(GpioChip._recover, first_delay=0.05, max_delay=0.05))

    server = ModbusServer("MBTEST", host="127.0.0.1", port=0)
    slavemap = ModbusSlaveMap("MAPTEST", server, slaveid=UNIT)
    chip = GpioChip("CHIPTEST", "/run/unipi-plc/by-sys/RO/gpiochip")
    relays = RegCoils("ROTEST", chip, pins=[7, 6, 5, 4, 3, 2, 1, 0], register=RELAY_REG, start_coil=0)
    regs = ModbusRegisters("REGTEST", slavemap, "registers", devs=[relays, Dummy()])
    coils = ModbusRegisters("COILTEST", slavemap, "coils", devs=[relays])
    for unit in (slavemap, relays, regs, coils):
        unit.check()

    tasks = [asyncio.create_task(server.run()), asyncio.create_task(chip.run())]
    for _ in range(100):
        if getattr(getattr(server, "server", None), "transport", None) and chip.request:
            break
        await asyncio.sleep(0.01)
    port = server.server.transport.sockets[0].getsockname()[1]
    client = AsyncModbusTcpClient("127.0.0.1", port=port, timeout=1, retries=0)
    await client.connect()

    async def stop():
        client.close()
        await chip.stop()
        await server.stop()
        for task in tasks:
            task.cancel()

    return client, request, chip, stop


def run(monkeypatch, scenario):
    async def main():
        client, request, chip, stop = await start(monkeypatch)
        try:
            await scenario(client, request, chip)
        finally:
            await stop()
    asyncio.run(main())


async def read(client, address, count=1):
    return await client.read_holding_registers(address, count=count, device_id=UNIT)


def test_read_ok(monkeypatch):
    async def scenario(client, request, chip):
        rr = await read(client, RELAY_REG, 2)
        assert not rr.isError()
        assert rr.registers == [0, 42]
    run(monkeypatch, scenario)


def test_read_unmapped_address(monkeypatch):
    async def scenario(client, request, chip):
        rr = await read(client, 50)
        assert rr.isError() and rr.exception_code == ExcCodes.ILLEGAL_ADDRESS
    run(monkeypatch, scenario)


def test_write_unmapped_address(monkeypatch):
    async def scenario(client, request, chip):
        rr = await client.write_register(50, 1, device_id=UNIT)
        assert rr.isError() and rr.exception_code == ExcCodes.ILLEGAL_ADDRESS
    run(monkeypatch, scenario)


def test_write_relay_ok(monkeypatch):
    async def scenario(client, request, chip):
        rr = await client.write_coil(0, True, device_id=UNIT)
        assert not rr.isError()
        assert request.state[7] is True
        rr = await read(client, RELAY_REG)
        assert rr.registers == [1]
    run(monkeypatch, scenario)


def test_unreachable_chip(monkeypatch):
    async def scenario(client, request, chip):
        request.fail = True
        rr = await client.write_coil(0, True, device_id=UNIT)
        assert rr.isError() and rr.exception_code == ExcCodes.DEVICE_FAILURE
        assert not chip.available

        # registers of the failed chip, also as part of a block
        rr = await read(client, RELAY_REG)
        assert rr.isError() and rr.exception_code == ExcCodes.DEVICE_FAILURE
        rr = await read(client, RELAY_REG, 2)
        assert rr.isError() and rr.exception_code == ExcCodes.DEVICE_FAILURE
        rr = await client.read_coils(0, count=8, device_id=UNIT)
        assert rr.isError() and rr.exception_code == ExcCodes.DEVICE_FAILURE
        # other providers still work
        rr = await read(client, DUMMY_REG)
        assert rr.registers == [42]

        # chip responds again -> probe marks it available
        request.fail = False
        for _ in range(50):
            if chip.available:
                break
            await asyncio.sleep(0.02)
        rr = await read(client, RELAY_REG, 2)
        assert not rr.isError()
        assert rr.registers == [0, 42]
    run(monkeypatch, scenario)


def test_write_not_applied(monkeypatch):
    """gpiolib may not report I2C write errors; detected by read-back."""
    async def scenario(client, request, chip):
        request.ignore_set = True
        rr = await client.write_coil(0, True, device_id=UNIT)
        assert rr.isError() and rr.exception_code == ExcCodes.DEVICE_FAILURE
        rr = await client.read_coils(0, count=1, device_id=UNIT)
        assert not rr.isError() and rr.bits[0] is False
    run(monkeypatch, scenario)
