import asyncio
import logging


async def open_with_retry(what, opener, first_delay=0.5, max_delay=10.0):
    """Call async `opener` until it succeeds and return its result.

    Devices on I2C (gpio expanders, ADC) can appear later than the
    service starts during boot. Retry with exponential backoff instead
    of giving up. The first failure is logged as an error, further
    attempts only on debug level.
    """
    delay = first_delay
    attempt = 0
    while True:
        try:
            result = await opener()
        except asyncio.CancelledError:
            raise
        except Exception as E:
            attempt += 1
            if attempt == 1:
                logging.error(f"{what} open error: {E}; retrying")
            else:
                logging.debug(f"{what} open error (attempt {attempt}): {E}")
            await asyncio.sleep(delay)
            delay = min(delay * 2, max_delay)
            continue
        if attempt:
            logging.info(f"{what} opened after {attempt + 1} attempts")
        return result
