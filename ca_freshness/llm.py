"""OpenAI-compatible chat client for the freshness swarm.

The persistent job defaults to Ollama Cloud. Another provider is used only
when the operator sets the provider, base URL, key environment name, and
model. Paid providers also need CA_FRESHNESS_LLM_ALLOW_PAID=1. There is no
silent fallback.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Callable, Mapping
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from ca_freshness.safety import FreshnessError, redact

DEFAULT_PROVIDER = "ollama"
DEFAULT_BASE_URL = "https://ollama.com/v1"
DEFAULT_MODEL = "deepseek-v4.1-flash"
DEFAULT_KEY_ENV = "OLLAMA_API_KEY"

# Optional Ollama Cloud models. Used only when OLLAMA_MODEL or
# CA_FRESHNESS_LLM_MODEL names one of them.
OPTIONAL_OLLAMA_MODELS = (
    "deepseek-v4.1-flash:1017",
    "deepseek-v4-pro:0813",
)

_PAID_PROVIDERS = frozenset({"xai", "grok", "openai", "anthropic", "gemini", "google"})
_PAID_HOST_SUFFIXES = (
    "x.ai",
    "openai.com",
    "anthropic.com",
    "googleapis.com",
)
_PAID_MODEL_MARKERS = ("grok", "gpt-", "gpt_", "claude", "gemini")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,80}")


class LLMError(FreshnessError):
    pass


@dataclass(frozen=True)
class LLMConfig:
    provider: str
    base_url: str
    api_key_env: str
    model: str
    allow_paid: bool = False


def resolve_llm_config(environ: Mapping[str, str] | None = None) -> LLMConfig:
    """Resolve the swarm client. Ignores xAI environment variables."""
    env = os.environ if environ is None else environ
    provider = (env.get("CA_FRESHNESS_LLM_PROVIDER") or DEFAULT_PROVIDER).strip().lower()
    if provider in {"ollama", "ollama-cloud", "ollama_cloud"}:
        base = _clean_base_url(
            env.get("CA_FRESHNESS_LLM_BASE_URL") or env.get("OLLAMA_BASE_URL") or DEFAULT_BASE_URL
        )
        model = (env.get("CA_FRESHNESS_LLM_MODEL") or env.get("OLLAMA_MODEL") or DEFAULT_MODEL).strip()
        key_env = (env.get("CA_FRESHNESS_LLM_API_KEY_ENV") or DEFAULT_KEY_ENV).strip()
        _require_model(model)
        _require_key_env(key_env)
        if _is_paid_host(base) or _model_looks_paid(model):
            raise LLMError(
                "The ollama provider does not call a paid API. "
                "Set CA_FRESHNESS_LLM_PROVIDER, CA_FRESHNESS_LLM_BASE_URL, "
                "CA_FRESHNESS_LLM_API_KEY_ENV, CA_FRESHNESS_LLM_MODEL, and "
                "CA_FRESHNESS_LLM_ALLOW_PAID=1 to use one. No fallback is applied."
            )
        return LLMConfig(
            provider=DEFAULT_PROVIDER,
            base_url=base,
            api_key_env=key_env,
            model=model,
            allow_paid=False,
        )

    allow_paid = (env.get("CA_FRESHNESS_LLM_ALLOW_PAID") or "").strip() == "1"
    paid = provider in _PAID_PROVIDERS
    if paid and not allow_paid:
        raise LLMError(
            "That provider is paid and is not used unless CA_FRESHNESS_LLM_ALLOW_PAID=1 "
            "and CA_FRESHNESS_LLM_BASE_URL, CA_FRESHNESS_LLM_API_KEY_ENV, and "
            "CA_FRESHNESS_LLM_MODEL are set. No fallback is applied."
        )
    base_raw = (env.get("CA_FRESHNESS_LLM_BASE_URL") or "").strip()
    model = (env.get("CA_FRESHNESS_LLM_MODEL") or "").strip()
    key_env = (env.get("CA_FRESHNESS_LLM_API_KEY_ENV") or "").strip()
    missing = []
    if not base_raw:
        missing.append("CA_FRESHNESS_LLM_BASE_URL")
    if not model:
        missing.append("CA_FRESHNESS_LLM_MODEL")
    if not key_env:
        missing.append("CA_FRESHNESS_LLM_API_KEY_ENV")
    if missing:
        raise LLMError(
            "provider "
            + provider
            + " needs "
            + ", ".join(missing)
            + ". No fallback is applied."
        )
    base = _clean_base_url(base_raw)
    _require_model(model)
    _require_key_env(key_env)
    if (_is_paid_host(base) or _model_looks_paid(model) or paid) and not allow_paid:
        raise LLMError(
            "That provider is paid and is not used unless CA_FRESHNESS_LLM_ALLOW_PAID=1 "
            "and the base URL, key environment, and model are set. No fallback is applied."
        )
    return LLMConfig(
        provider=provider,
        base_url=base,
        api_key_env=key_env,
        model=model,
        allow_paid=allow_paid,
    )


def ensure_runtime_model(config: LLMConfig, model: str) -> None:
    """Reject a paid model override on the default provider."""
    chosen = (model or "").strip()
    _require_model(chosen)
    if config.provider == DEFAULT_PROVIDER and _model_looks_paid(chosen):
        raise LLMError(
            "The ollama provider does not use a paid model. "
            "Set an explicit provider to use that model. No fallback is applied."
        )
    if config.provider in _PAID_PROVIDERS and not config.allow_paid:
        raise LLMError(
            "That provider is paid and is not used unless it is explicitly configured. "
            "No fallback is applied."
        )


class OpenAICompatibleClient:
    """POST {base_url}/chat/completions. The key stays in the Authorization header."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        api_key_env: str = DEFAULT_KEY_ENV,
        timeout: int = 120,
        opener: Callable = urlopen,
        allow_paid: bool = False,
    ) -> None:
        self.api_key = api_key
        self.api_key_env = api_key_env
        self.base_url = _clean_base_url(base_url or DEFAULT_BASE_URL)
        self.timeout = timeout
        self.opener = opener
        self.allow_paid = allow_paid
        if _is_paid_host(self.base_url) and not allow_paid:
            raise LLMError("Refusing a paid API host. No fallback is applied.")

    def chat(self, messages: list[dict], *, model: str) -> str:
        key = self.api_key if self.api_key is not None else os.environ.get(self.api_key_env)
        if not key:
            raise LLMError(f"{self.api_key_env} is not set")
        if not self.allow_paid and _model_looks_paid(model):
            raise LLMError("Refusing a paid model on this client. No fallback is applied.")
        payload = {
            "model": model,
            "temperature": 0,
            "max_tokens": 2000,
            "response_format": {"type": "json_object"},
            "messages": messages,
        }
        request = Request(
            self.base_url + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
            method="POST",
        )
        try:
            with self.opener(request, timeout=self.timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            detail = redact(exc.read().decode("utf-8", "replace")[:400], key)
            raise LLMError(f"chat request failed status={exc.code} body={detail}") from None
        except LLMError:
            raise
        except Exception:
            raise LLMError("chat request failed") from None
        try:
            content = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise LLMError("chat response did not include a message") from None
        if not isinstance(content, str):
            raise LLMError("chat response content was not text")
        return content


def _clean_base_url(value: str) -> str:
    base = (value or "").strip().rstrip("/")
    parsed = urlparse(base)
    host = (parsed.hostname or "").lower()
    if parsed.username or parsed.password:
        raise LLMError("LLM base URL must not include credentials")
    if parsed.query or parsed.fragment:
        raise LLMError("LLM base URL must not include a query or fragment")
    loopback = host in {"127.0.0.1", "localhost"}
    if parsed.scheme == "https" and host:
        return base
    if parsed.scheme == "http" and loopback:
        return base
    raise LLMError("LLM base URL must be https, or http on localhost")


def _require_model(model: str) -> None:
    if not model or any(char.isspace() for char in model):
        raise LLMError("LLM model is empty or invalid")


def _require_key_env(name: str) -> None:
    if not _ENV_NAME.fullmatch(name):
        raise LLMError("LLM API key setting must be an environment variable name")


def _is_paid_host(base: str) -> bool:
    host = (urlparse(base).hostname or "").lower()
    return any(host == suffix or host.endswith("." + suffix) for suffix in _PAID_HOST_SUFFIXES)


def _model_looks_paid(model: str) -> bool:
    lowered = model.lower()
    return any(marker in lowered for marker in _PAID_MODEL_MARKERS)
