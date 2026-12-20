"""What a run cost, in US dollars.

A provider that reports the cost of each request (OpenRouter does) is believed first. Otherwise the cost is
computed from prices set in the configuration, in dollars per million tokens:

    price_input        uncached prompt tokens
    price_output       completion tokens (reasoning included)
    price_cache_read   prompt tokens read from a cache (defaults to price_input)
    price_cache_write  prompt tokens written to a cache (defaults to price_input)

or the ``KIDO_PRICE_INPUT``, ``KIDO_PRICE_OUTPUT``, ``KIDO_PRICE_CACHE_READ`` and ``KIDO_PRICE_CACHE_WRITE``
variables. With neither, the cost is unknown (``None``): Kido does not guess prices.
"""

PRICE_KEYS = ("price_input", "price_output", "price_cache_read", "price_cache_write")


def prices_from(config):
    """The configured prices, or None when input and output prices are not both set."""
    prices = {}
    for key in PRICE_KEYS:
        value = config.get(key)
        if value in (None, ""):
            continue
        try:
            prices[key] = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a number of dollars per million tokens") from None
        if prices[key] < 0:
            raise ValueError(f"{key} must not be negative")
    if "price_input" not in prices or "price_output" not in prices:
        return None
    prices.setdefault("price_cache_read", prices["price_input"])
    prices.setdefault("price_cache_write", prices["price_input"])
    return prices


def run_cost(usage, prices):
    """``{"cost_usd", "cost_source"}`` for a usage report; source is "provider", "prices" or None."""
    reported = usage.get("reported_cost")
    if reported is not None and not usage.get("estimated"):
        return {"cost_usd": round(float(reported), 6), "cost_source": "provider"}
    if not prices:
        return {"cost_usd": None, "cost_source": None}
    read = int(usage.get("cache_read_tokens") or 0)
    written = int(usage.get("cache_write_tokens") or 0)
    uncached = max(0, int(usage.get("prompt_tokens") or 0) - read - written)
    total = (uncached * prices["price_input"] + read * prices["price_cache_read"] + written * prices["price_cache_write"]
             + int(usage.get("completion_tokens") or 0) * prices["price_output"]) / 1_000_000
    return {"cost_usd": round(total, 6), "cost_source": "prices"}
