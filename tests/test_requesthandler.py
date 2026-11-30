"""Overlapping requests on one Modbus TCP connection (issue #10)."""
import asyncio
import struct

import pytest
from pymodbus.datastore import (
    ModbusDeviceContext,
    ModbusSequentialDataBlock,
    ModbusServerContext,
)

from unipi_one_modbus.modbus.requesthandler import UnipiModbusTcpServer

HOST = "127.0.0.1"
SLOW = 0.2


class SlowDeviceContext(ModbusDeviceContext):
    """Device context with a delayed read, to keep a request in flight."""

    async def async_getValues(self, func_code, address, count=1):
        await asyncio.sleep(SLOW)
        return self.getValues(func_code, address, count)


def read_hr_frame(tid, unit, address, count):
    pdu = struct.pack(">BHH", 3, address, count)
    return struct.pack(">HHHB", tid, 0, len(pdu) + 1, unit) + pdu


async def read_reply(reader):
    tid, _pid, length, unit = struct.unpack(">HHHB", await reader.readexactly(7))
    pdu = await reader.readexactly(length - 1)
    fcode, nbytes = pdu[0], pdu[1]
    assert fcode == 3, f"exception response {pdu.hex()}"
    regs = list(struct.unpack(f">{nbytes // 2}H", pdu[2:2 + nbytes]))
    return tid, unit, regs


async def start_server():
    devices = {
        0: SlowDeviceContext(hr=ModbusSequentialDataBlock(0, list(range(100, 140)))),
        1: ModbusDeviceContext(hr=ModbusSequentialDataBlock(0, list(range(200, 240)))),
    }
    context = ModbusServerContext(devices=devices, single=False)
    srv = UnipiModbusTcpServer(context, address=(HOST, 0))
    task = asyncio.create_task(srv.serve_forever())
    for _ in range(100):
        if srv.transport is not None:
            break
        await asyncio.sleep(0.01)
    port = srv.transport.sockets[0].getsockname()[1]
    return srv, task, port


async def exchange(port, split):
    reader, writer = await asyncio.open_connection(HOST, port)
    first = read_hr_frame(11, 0, 0, 31)   # slow
    second = read_hr_frame(12, 1, 1, 1)   # fast
    try:
        if split:
            writer.write(first)
            await writer.drain()
            await asyncio.sleep(0.05)
            writer.write(second)
        else:
            writer.write(first + second)
        await writer.drain()
        replies = [
            await asyncio.wait_for(read_reply(reader), 2 * SLOW + 1)
            for _ in range(2)
        ]
    finally:
        writer.close()
    return {tid: (unit, regs) for tid, unit, regs in replies}


async def run_case(split):
    srv, task, port = await start_server()
    try:
        return await exchange(port, split)
    finally:
        await srv.shutdown()
        task.cancel()


@pytest.mark.parametrize("split", [False, True], ids=["one-segment", "two-segments"])
def test_overlapping_requests(split):
    replies = asyncio.run(run_case(split))
    # ModbusDeviceContext adds 1 to the requested address
    assert replies == {
        11: (0, list(range(101, 132))),
        12: (1, [202]),
    }
