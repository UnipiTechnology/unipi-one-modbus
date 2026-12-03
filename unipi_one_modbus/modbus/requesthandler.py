"""Request handler fixing overlapping requests on one connection.

Backport of the request dispatch from newer pymodbus (>= 3.12) onto
pymodbus 3.11.4. The stock ServerRequestHandler has two problems
(see issue #10):

- it schedules handle_request(), which later reads the shared
  ``self.last_pdu``; a following frame can overwrite it, so one request
  is answered twice (with the wrong transaction id) and the other never,
- it processes only one frame per receive callback, so a second frame
  in the same TCP segment waits in the buffer until more data arrives.

This handler dispatches every complete frame in the received data and
passes the decoded request to the coroutine explicitly.
"""
import logging
import traceback

from pymodbus.constants import ExcCodes
from pymodbus.exceptions import ModbusIOException, NoSuchIdException
from pymodbus.pdu import ExceptionResponse
from pymodbus.server import ModbusTcpServer
from pymodbus.server.requesthandler import ServerRequestHandler


class UnipiRequestHandler(ServerRequestHandler):
    """Server request handler safe for pipelined requests."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # keep references to running tasks, otherwise they can be
        # garbage-collected before they finish
        self._tasks = set()

    def callback_data(self, data: bytes, addr: tuple | None = None) -> int:
        """Handle received data, dispatch all complete frames."""
        consumed = 0
        while consumed < len(data):
            try:
                size = super(ServerRequestHandler, self).callback_data(
                    data[consumed:], addr
                )
            except ModbusIOException:
                response = ExceptionResponse(
                    40, exception_code=ExcCodes.ILLEGAL_FUNCTION
                )
                self.server_send(response, 0)
                return len(data)

            if not size:
                # partial frame, keep it buffered
                break
            request, peer = self.last_pdu, self.last_addr
            if request is not None:
                task = self.loop.create_task(self.handle_request(request, peer))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            consumed += size
        return consumed

    async def handle_request(self, request, peer):  # pylint: disable=arguments-differ
        """Handle one request; reply with its own transaction and unit ids."""
        try:
            if self.server.broadcast_enable and not request.dev_id:
                # broadcast: execute on all device contexts, no response
                for dev_id in self.server.context.device_ids():
                    await request.update_datastore(self.server.context[dev_id])
                return

            context = self.server.context[request.dev_id]
            response = await request.update_datastore(context)

        except NoSuchIdException:
            if self.server.ignore_missing_devices:
                logging.debug("ignoring request for unknown device id: %s", request.dev_id)
                return  # the client will simply timeout waiting for a response
            logging.error("requested device id does not exist: %s", request.dev_id)
            response = ExceptionResponse(request.function_code, ExcCodes.GATEWAY_NO_RESPONSE)
        except Exception as exc:  # pylint: disable=broad-except
            logging.error(
                "Datastore unable to fulfill request: %s; %s",
                exc,
                traceback.format_exc(),
            )
            response = ExceptionResponse(request.function_code, ExcCodes.DEVICE_FAILURE)
        response.transaction_id = request.transaction_id
        response.dev_id = request.dev_id
        self.server_send(response, peer)


class UnipiModbusTcpServer(ModbusTcpServer):
    """ModbusTcpServer using UnipiRequestHandler for each connection."""

    def callback_new_connection(self):
        """Handle incoming connect."""
        return UnipiRequestHandler(
            self,
            self.trace_packet,
            self.trace_pdu,
            self.trace_connect,
        )
