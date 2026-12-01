"""LLM providers. Each one turns a rendered prompt into text plus token usage."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Completion:
    text: str
    model: str  # the model that actually answered (may differ after a fallback)
    input_tokens: int
    output_tokens: int


class ProviderError(Exception):
    """The upstream LLM failed. `status` is the HTTP status Tollgate should return."""

    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


class Provider(Protocol):
    def complete(self, model: str, prompt: str, max_tokens: int) -> Completion: ...


class FakeProvider:
    """Deterministic, offline provider for tests and demos. No API key needed.

    Token counts use the rough rule of thumb of ~4 characters per token.
    """

    def complete(self, model: str, prompt: str, max_tokens: int) -> Completion:
        words = prompt.split()
        text = " ".join(reversed(words))[: max_tokens * 4]
        return Completion(
            text=f"[{model}] {text}",
            model=model,
            input_tokens=math.ceil(len(prompt) / 4),
            output_tokens=math.ceil(len(text) / 4),
        )


# Models that accept Anthropic's server-side refusal fallback.
_FALLBACK_MODELS = {
    "claude-fable-5-2",
    "claude-fable-5-1",
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-sonnet-5-5",
}


class AnthropicProvider:
    """Calls Claude through the official Anthropic SDK.

    Credentials come from the environment (ANTHROPIC_API_KEY or an `ant auth login` profile).
    """

    def __init__(self) -> None:
        import anthropic  # imported lazily so the fake provider works without the package

        self._anthropic = anthropic
        self._client = anthropic.Anthropic()

    def complete(self, model: str, prompt: str, max_tokens: int) -> Completion:
        a = self._anthropic
        request = {"model": model, "max_tokens": max_tokens, "messages": [{"role": "user", "content": prompt}]}
        try:
            if model in _FALLBACK_MODELS:
                # If a safety classifier declines, the API retries on a fallback model in the same call.
                response = self._client.beta.messages.create(
                    **request, betas=["server-side-fallback-2026-07-01"], fallbacks="default"
                )
            else:
                response = self._client.messages.create(**request)
        except a.RateLimitError as e:
            raise ProviderError(f"upstream rate limited: {e.message}", status=429) from e
        except a.APIStatusError as e:
            raise ProviderError(f"upstream error {e.status_code}: {e.message}") from e
        except a.APIConnectionError as e:
            raise ProviderError(f"could not reach upstream: {e}") from e

        if response.stop_reason == "refusal":
            category = getattr(response.stop_details, "category", None) if response.stop_details else None
            raise ProviderError(f"model declined the request (category: {category})", status=422)

        text = "".join(block.text for block in response.content if block.type == "text")
        return Completion(
            text=text,
            model=response.model,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )


def make_provider(name: str) -> Provider:
    if name == "fake":
        return FakeProvider()
    if name == "anthropic":
        return AnthropicProvider()
    raise ValueError(f"unknown provider {name!r}; use 'fake' or 'anthropic'")
