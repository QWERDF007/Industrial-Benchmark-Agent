import time
from datetime import timezone
from email.utils import parsedate_to_datetime

import httpx
from tenacity import RetryCallState, retry, retry_if_exception, retry_if_exception_type, stop_after_attempt
from tenacity.wait import wait_exponential, wait_exponential_jitter

from iad_core.workbench.calls import ModelCalls
from iad_core.workbench.completion import RetryableModelError


class ModelRetryWait(wait_exponential_jitter):
    transient_wait = wait_exponential(multiplier=1, max=2)

    def __call__(self, retry_state: RetryCallState) -> float:
        error = retry_state.outcome.exception()
        if not isinstance(error, httpx.HTTPStatusError):
            return self.transient_wait(retry_state)
        delay = super().__call__(retry_state)
        value = error.response.headers.get('Retry-After', '').strip()
        if value.isascii() and value.isdigit():
            return max(delay, int(value))
        if value:
            try:
                deadline = parsedate_to_datetime(value)
                if deadline.tzinfo is None:
                    deadline = deadline.replace(tzinfo=timezone.utc)
                return max(delay, deadline.timestamp() - time.time())
            except (ValueError, TypeError, OverflowError):
                pass
        return delay


retry_model_request = retry(
    retry=(retry_if_exception_type((RetryableModelError, httpx.NetworkError, httpx.RemoteProtocolError,
        httpx.TimeoutException)) | retry_if_exception(lambda error:
            isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 429)),
    stop=stop_after_attempt(3), wait=ModelRetryWait(multiplier=5, max=60, jitter=5),
    sleep=ModelCalls.wait, reraise=True)
