"""LLM providers for answer generation.

Only a local Ollama server is supported (decision D44). The provider is a plain
HTTP client of Ollama's ``/api/chat`` endpoint. Prompts and completions are
never logged: they contain company content.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import urlsplit

import httpx

from open_context.core.config import LLMConfig
from open_context.core.interfaces import LLMProvider

log = logging.getLogger(__name__)

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


class LLMError(RuntimeError):
    """Answer generation failed. ``str(err)`` is safe to show to a user."""


def _safe_url(url: str) -> str:
    """``url`` without credentials (for messages and logs)."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}"


class OllamaProvider:
    """Chat completion against a local Ollama server (non-streaming)."""

    def __init__(self, config: LLMConfig, http: httpx.Client | None = None) -> None:
        self._cfg = config
        self._http = http or httpx.Client(base_url=config.base_url, timeout=config.timeout_s)
        host = urlsplit(config.base_url).hostname or ""
        if host not in _LOOPBACK:
            log.warning(
                "LLM server %s is not on this machine: permitted passages will be sent there",
                _safe_url(config.base_url),
            )

    @property
    def model_id(self) -> str:
        return f"ollama:{self._cfg.model}"

    def complete(self, system: str, user: str) -> str:
        payload = {
            "model": self._cfg.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "options": {
                "temperature": self._cfg.temperature,
                "num_ctx": self._cfg.num_ctx,
                "num_predict": self._cfg.max_output_tokens,
            },
        }
        where = _safe_url(self._cfg.base_url)
        try:
            resp = self._http.post("/api/chat", json=payload)
        except httpx.TimeoutException:
            raise LLMError(
                f"the LLM server at {where} did not answer within {self._cfg.timeout_s:g} s"
            ) from None
        except httpx.HTTPError as e:
            log.warning("LLM request failed: %s", type(e).__name__)
            raise LLMError(
                f"the LLM server at {where} is not reachable (is Ollama running?)"
            ) from None
        if resp.status_code == 404:
            raise LLMError(
                f"model '{self._cfg.model}' is not available in Ollama; "
                f"run `ollama pull {self._cfg.model}`"
            )
        if not resp.is_success:
            log.warning("LLM server returned HTTP %s", resp.status_code)
            raise LLMError(f"the LLM server returned an error ({resp.status_code})")
        try:
            content = resp.json()["message"]["content"]
        except (ValueError, KeyError, TypeError):
            raise LLMError("the LLM server returned an unexpected response") from None
        if not isinstance(content, str):
            raise LLMError("the LLM server returned an unexpected response")
        # Reasoning models put their scratchpad in <think> tags; never return it.
        return _THINK_RE.sub("", content).strip()

    def close(self) -> None:
        """Close the HTTP client."""
        self._http.close()


def build_llm(config: LLMConfig) -> LLMProvider | None:
    """The configured provider, or None when answer generation is disabled."""
    if config.provider == "ollama":
        return OllamaProvider(config)
    return None


__all__ = ["LLMError", "OllamaProvider", "build_llm"]
