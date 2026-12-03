import os
import sys
#import struct
import asyncio
#import socket
import logging

import gpiod
#import select

from gpiod.line import Bias, Edge, Value, Direction

from ..rpcmethods import DevMeta, get_kwargs, check_dev_type
from ..retry import open_with_retry

class GpioChip(metaclass=DevMeta):

    def __init__(self, name, chip_path):

        self.name = name
        self.chip_path = chip_path
        self.request = None
        self.pins = set()
        self.notify_callbacks = list()
        self.values = {}
        self.failed = False
        self._probe = None


    @property
    def available(self):
        """Chip is opened and the last operation on it succeeded."""
        return self.request is not None and not self.failed


    def register_callback(self, pins, callback):
        self.pins |= set(pins)
        self.notify_callbacks.append(callback)

    #def check(self):
    #    pass
        #device = check_dev_type(self.channel, PigBus, 'Chip %s'%self.name, 'channel')
        #self.channel = device
        #self.channel.register_start_callback(self._start)
        #self.channel.register_stop_callback(self._stop)

    def _read_ready(self):
        ''' callback from loop 
        '''
        logging.debug(f"Notify data received")
        for event in self.request.read_edge_events():
            if event.event_type is event.Type.RISING_EDGE:
                level = 1
            elif event.event_type is event.Type.FALLING_EDGE:
                level = 0
            else:
                continue
            try:
                fun = self.notify_callbacks.get(event.line_offset, None)
                if fun:
                    coro = fun(level, event.line_offset, event.timestamp_ns)
                    if asyncio.iscoroutine(coro):
                        asyncio.create_task(coro)
                logging.debug(f"gpio.event: {event.line_offset}  type: {level}")
            except Exception as E:
                logging.error(f"Notify data error: {E}")


    async def sendbits(self, values):
        if not self.request:
            raise ConnectionError(f"Gpiochip {self.chip_path} not opened")
        wanted = dict(self.values)
        wanted.update(((pin, 1 if value else 0) for pin, value in values.items()))
        linedata = dict(((pin, Value.ACTIVE if value else Value.INACTIVE) for pin,value in wanted.items()))
        try:
            await asyncio.to_thread(self.request.set_values,linedata)
            # gpiolib does not always report write errors of I2C expanders,
            # read the real state back
            await self._read_back()
        except Exception as E:
            logging.error(f"Gpiochip {self.chip_path} set data error: {E}")
            self._set_failed()
            raise
        mismatch = [pin for pin, value in wanted.items() if self.values.get(pin) != value]
        if mismatch:
            raise OSError(f"Gpiochip {self.chip_path}: pins {mismatch} not set")


    async def _read_back(self):
        """Read output state from the chip and pass it to callbacks."""
        lines = list(self.pins)
        values = await asyncio.to_thread(self.request.get_values, lines)
        self.values = dict(zip(lines, ((1 if value == Value.ACTIVE else 0) for value in values)))
        self.failed = False
        try:
            async with asyncio.TaskGroup() as tg:
                for coro in filter(lambda cor: asyncio.iscoroutine(cor),
                           (cb(self.values) for cb in self.notify_callbacks)):
                    tg.create_task(coro)
        except Exception as E:
            logging.error(f"Gpiochip {self.chip_path} connect callback error: {str(E)}")


    def _set_failed(self):
        """Mark chip unavailable and probe it until it responds again."""
        self.failed = True
        if self._probe is None or self._probe.done():
            self._probe = asyncio.create_task(self._recover())


    async def _recover(self, first_delay=0.5, max_delay=10.0):
        delay = first_delay
        while self.failed and self.request:
            await asyncio.sleep(delay)
            delay = min(delay * 2, max_delay)
            try:
                await self._read_back()
            except Exception as E:
                logging.debug(f"Gpiochip {self.chip_path} still unavailable: {E}")
            else:
                logging.info(f"Gpiochip {self.chip_path} is available again")


    async def _open(self):
        config = dict(((pin, gpiod.LineSettings(direction=Direction.OUTPUT)
                       ) for pin in self.pins))
        logging.debug(f"Open gpio chip {self.chip_path}")
        return gpiod.request_lines(self.chip_path, consumer="unipi-one-modbus", config=config) #, output_values={0:0,1:0})


    async def run(self):
        # chip (e.g. EMO-R8 expander) can appear later during boot
        self.request = await open_with_retry(f"Gpiochip {self.chip_path}", self._open)
        try:
            await self._read_back()
        except Exception as E:
            logging.error(f"Gpiochip {self.chip_path} connect error: {str(E)}")
            self._set_failed()


    async def stop(self):
        """Release pigpio resources.
        """
        if self._probe:
            self._probe.cancel()
        if self.request:
            logging.debug(f"Close gpiochip {self.chip_path}")
            self.request.release()
            self.request = None


Foptions = {
    #'channel': {'type': 'node', 'help': 'Link to Pigpio bus' },
    'chip_path': {'type': str, 'help': 'Gpiochip device. Default /dev/gpiochip0', 'default':'/dev/gpiochip0' },
}

def YFactory(Node, devname, parent = None):
    kwargs = get_kwargs(Foptions, Node, parent)
    return GpioChip(devname, **kwargs)


