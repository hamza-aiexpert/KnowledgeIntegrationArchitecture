"""LLM providers for answer generation.

``OllamaProvider`` talks to a local Ollama server (``/api/chat``, D44);
``OpenAIProvider`` to the OpenAI Chat Completions API (D46). Both are plain HTTP
clients. Prompts, completions and API keys are never logged.
"""

from __future__ import annotations

import logging
import os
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
        self._http = http or httpx.Client(base_url=config.ollama_url, timeout=config.timeout_s)
        host = urlsplit(config.ollama_url).hostname or ""
        if host not in _LOOPBACK:
            log.warning(
                "LLM server %s is not on this machine: permitted passages will be sent there",
                _safe_url(config.ollama_url),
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
        where = _safe_url(self._cfg.ollama_url)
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


class OpenAIProvider:
    """Chat Completions against the OpenAI API (non-streaming).

    The key is read from the environment variable named by
    ``llm.openai_api_key_env`` and only ever sent in the Authorization header.
    """

    def __init__(self, config: LLMConfig, http: httpx.Client | None = None) -> None:
        self._cfg = config
        self._key = os.environ.get(config.openai_api_key_env, "")
        self._http = http or httpx.Client(
            base_url=config.openai_base_url.rstrip("/"), timeout=config.timeout_s
        )
        log.warning(
            "LLM answers use %s: permitted passages are sent to it",
            _safe_url(config.openai_base_url),
        )

    @property
    def model_id(self) -> str:
        return f"openai:{self._cfg.model}"

    def complete(self, system: str, user: str) -> str:
        if not self._key:
            raise LLMError(f"{self._cfg.openai_api_key_env} is not set on the server")
        payload = {
            "model": self._cfg.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": self._cfg.temperature,
            "max_completion_tokens": self._cfg.max_output_tokens,
        }
        try:
            resp = self._http.post(
                "/chat/completions",
                json=payload,
                headers={"Authorization": f"Bearer {self._key}"},
            )
        except httpx.TimeoutException:
            raise LLMError(f"OpenAI did not answer within {self._cfg.timeout_s:g} s") from None
        except httpx.HTTPError as e:
            log.warning("LLM request failed: %s", type(e).__name__)
            raise LLMError("OpenAI is not reachable from the server") from None
        if resp.status_code == 401:
            raise LLMError(f"OpenAI rejected the API key in {self._cfg.openai_api_key_env}")
        if resp.status_code == 404:
            raise LLMError(f"model '{self._cfg.model}' is not available for this OpenAI key")
        if resp.status_code == 429:
            raise LLMError("OpenAI rate limit or quota reached; try again later")
        if not resp.is_success:
            log.warning("LLM server returned HTTP %s", resp.status_code)
            raise LLMError(f"OpenAI returned an error ({resp.status_code})")
        try:
            message = resp.json()["choices"][0]["message"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise LLMError("OpenAI returned an unexpected response") from None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            # A refusal (``message.refusal``) or an empty reply: nothing to cite.
            return ""
        return content.strip()

    def close(self) -> None:
        """Close the HTTP client."""
        self._http.close()


def build_llm(config: LLMConfig) -> LLMProvider | None:
    """The configured provider, or None when answer generation is disabled."""
    if config.provider == "ollama":
        return OllamaProvider(config)
    if config.provider == "openai":
        return OpenAIProvider(config)
    return None


__all__ = ["LLMError", "OllamaProvider", "OpenAIProvider", "build_llm"]
