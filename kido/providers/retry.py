"""Retry a model request that failed for a reason that passes: a rate limit, an overloaded or
restarting upstream, or a dropped connection.

A wait the server asks for (``Retry-After``, or OpenRouter's ``X-RateLimit-Reset``) is honoured;
otherwise the wait doubles from 2 s, with jitter, up to 60 s. A request is never retried for an error
that would repeat (a bad request, a missing key, no credits), and a server that asks for a longer wait
than ``max_retry_wait`` (a daily quota, say) ends the request at once instead of stalling the run.

Failed attempts are not billed by OpenRouter, so retrying costs time, not tokens.
"""

import email.utils
import random
import time

import httpx

from kido.providers.base import ProviderUnavailable, StreamCancelled

# 529 is Anthropic's "overloaded".
RETRY_STATUSES = {408, 429, 500, 502, 503, 504, 529}
BASE_DELAY = 2.0
MAX_DELAY = 60.0
WAIT_SLICE = 0.5  # cancellation is checked this often while waiting


def server_wait(response, now=None):
    """Seconds the server asked the client to wait, or None when it did not say."""
    now = time.time() if now is None else now
    retry_after = response.headers.get("retry-after")
    if retry_after:
        try:
            return max(0.0, float(retry_after))
        except ValueError:
            try:
                return max(0.0, email.utils.parsedate_to_datetime(retry_after).timestamp() - now)
            except (TypeError, ValueError):
                pass
    reset = response.headers.get("x-ratelimit-reset")
    if reset:
        try:
            reset = float(reset)
        except ValueError:
            return None
        if reset > 1e12:  # milliseconds since the epoch, as OpenRouter sends it
            reset /= 1000
        return max(0.0, reset - now) if reset > 1e9 else max(0.0, reset)
    return None


def describe(error):
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    return type(error).__name__


def _duration(seconds):
    if seconds >= 3600:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 60:.1f} min" if seconds >= 120 else f"{seconds:.0f} s"


def wait(provider, seconds):
    """Sleep in short slices so a cancelled run stops waiting at once."""
    sleep = getattr(provider, "sleep", None) or time.sleep
    should_stop = getattr(provider, "should_stop", None)
    remaining = seconds
    while remaining > 0:
        if should_stop and should_stop():
            raise StreamCancelled("Cancelled while waiting to retry")
        step = min(WAIT_SLICE, remaining)
        sleep(step)
        remaining -= step
    if should_stop and should_stop():
        raise StreamCancelled("Cancelled while waiting to retry")


def with_retries(provider, send):
    """Call ``send()`` (one complete request) until it succeeds, retrying passing failures."""
    retries = max(0, int(getattr(provider, "max_retries", 0) or 0))
    longest = float(getattr(provider, "max_retry_wait", MAX_DELAY) or 0)
    provider.last_retries = 0
    waited = 0.0
    for attempt in range(retries + 1):
        try:
            return send()
        except (httpx.HTTPStatusError, httpx.TransportError) as error:
            status_error = isinstance(error, httpx.HTTPStatusError)
            if status_error and error.response.status_code not in RETRY_STATUSES:
                raise
            asked = server_wait(error.response) if status_error else None
            if asked is not None and asked > longest:
                raise ProviderUnavailable(
                    f"{describe(error)}: the provider asked to wait {_duration(asked)}, longer than "
                    f"max_retry_wait ({_duration(longest)}); a quota may be used up") from error
            if attempt == retries:
                raise ProviderUnavailable(
                    f"{describe(error)} after {retries} retries over {_duration(waited)}") from error
            if asked is None:
                asked = min(MAX_DELAY, BASE_DELAY * 2 ** attempt) * random.uniform(0.8, 1.2)
            delay = min(asked, longest)
            provider.last_retries += 1
            hook = getattr(provider, "on_retry", None)
            if hook:
                hook({"attempt": attempt + 1, "of": retries, "reason": describe(error), "wait": round(delay, 1)})
            wait(provider, delay)
            waited += delay
