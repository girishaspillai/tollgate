"""Per-model prices in USD per million tokens (input, output).

Anthropic first-party list prices. Update this table when prices change;
unknown models are priced at zero and flagged in the ledger.
"""

PRICES_PER_MTOK: dict[str, tuple[float, float]] = {
    "claude-fable-5-2": (8.00, 40.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
    # The offline "fake" provider is priced like Haiku so demos show real-looking numbers.
    "fake-model": (0.10, 0.50),
}


def is_priced(model: str) -> bool:
    return model in PRICES_PER_MTOK


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    price_in, price_out = PRICES_PER_MTOK.get(model, (0.0, 0.0))
    return round((input_tokens * price_in + output_tokens * price_out) / 1_000_000, 8)
