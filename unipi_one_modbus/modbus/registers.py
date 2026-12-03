import asyncio
import logging

from pymodbus.constants import ExcCodes
from pymodbus.exceptions import ParameterException

from .slavemap import ModbusSlaveMap
from .. import rpcmethods as virtual
from ..rpcmethods import DevMeta, get_kwargs, check_dev_type


class OwnedValues(dict):
    """Register values remembering which providers created each address.

    While `owner` is set (during create_*_map), every stored address is
    recorded as owned by it. One address can have more owners (e.g. DI
    bits combined in one register).
    """

    def __init__(self):
        super().__init__()
        self.owner = None
        self.owners = {}

    def __setitem__(self, key, value):
        if self.owner is not None:
            owners = self.owners.setdefault(key, [])
            if self.owner not in owners:
                owners.append(self.owner)
        super().__setitem__(key, value)


class ModbusRegisters(metaclass=DevMeta):

    def __init__(self,  name, channel, mode, devs=[]):
        self.name = name
        self.channel = channel
        self.devs = devs
        if mode not in ('registers', 'coils'):
           raise Exception(f"ModbusRegisters {self.name}: bad mode {self.mode}")
        self.mode = mode

    def check(self):
        channel = check_dev_type(self.channel, ModbusSlaveMap, 'ModbusRegisters %s'%self.name, 'channell')
        self.channel = channel
        self.values = OwnedValues()
        self.setters = {}
        if self.mode == 'registers':
            for dev in self.devs:
                device = check_dev_type(dev, virtual.RegisterProvider, 'ModbusRegister %s'%self.name, 'Provider device')
                if device:
                    self.values.owner = device
                    self.setters.update(device.create_register_map(self.values))
            channel.set_datablock(('h','i'), self)
        else:
            for dev in self.devs:
                device = check_dev_type(dev, virtual.CoilProvider, 'ModbusRegister %s'%self.name, 'Provider device')
                if device:
                    self.values.owner = device
                    self.setters.update(device.create_coil_map(self.values))
            channel.set_datablock(('c','d'), self)
        self.values.owner = None


    def validate(self, address, count=1):
        """Check to see if the request is in range.

        :param address: The starting address
        :param count: The number of values to test for
        :returns: True if the request in within range, False otherwise
        """
        if not count:
            return False
        handle = set(range(address, address + count))
        return handle.issubset(set(iter(self.values.keys())))

    async def async_getValues(self, address: int, count=1):
        """Return the requested values from the datastore.

        :param address: The starting address
        :param count: The number of values to retrieve
        :raises TypeError:
        """
        return self.getValues(address, count)

    def getValues(self, address, count=1):
        """Return the requested values of the datastore.

        :param address: The starting address
        :param count: The number of values to retrieve
        :returns: The requested values from a:a+c, or ExcCodes when
                  an address is not mapped or its hardware does not respond
        """
        addresses = range(address, address + count)
        if not all(i in self.values for i in addresses):
            return ExcCodes.ILLEGAL_ADDRESS
        for i in addresses:
            for owner in self.values.owners.get(i, ()):
                if not owner.available:
                    logging.debug(f"ModbusRegisters: address {i} of unavailable {owner.name}")
                    return ExcCodes.DEVICE_FAILURE
        return [self.values[i] for i in addresses]

    async def async_setValues(self, address, values, use_as_default=False):
        """Set the requested values of the datastore.

        :param address: The starting address
        :param values: The new values to be set
        :param use_as_default: Use the values as default
        :raises ParameterException:
        """
        if not isinstance(values, list):
            values = [values]
        coros = []
        exc = None
        try:
            leader = None
            for idx in range(len(values)):
                if address + idx not in self.setters:
                    raise ParameterException("Offset {address+idx} not in range")
                if self.setters[address+idx] != leader:
                    leader = self.setters[address+idx]
                    if leader:
                        logging.debug(f'ModbusRegiser: Calling setter {leader} with address={address + idx}, vals={values}')
                        coro = leader(address + idx, values[idx:])
                        if asyncio.iscoroutine(coro): coros.append(coro)
        except Exception as E:
            exc = E
        async with asyncio.TaskGroup() as tg:
            for coro in coros:
                tg.create_task(coro)
        if exc:
            raise exc

    def __iter__(self):
        """Iterate over the data block data.

        :returns: An iterator of the data block data
        """
        if isinstance(self.values, dict):
            return iter(self.values.items())
        return iter({})

Foptions = {
    'channel': {'type': 'node', 'help': 'Link to Modbus slave map' },
    'mode': {'type': str, 'help': 'Kind of map. Can be coils or registers' },
    'devs':  {'types': 'node', 'help': 'List of devices providing some registers. Default empty', 'default': [] },
}

def YFactory(Node, devname, parent = None):
    kwargs = get_kwargs(Foptions, Node, parent)
    return  ModbusRegisters(devname, **kwargs)

