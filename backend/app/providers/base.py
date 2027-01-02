import abc
import time
import asyncio
from dataclasses import dataclass
from typing import AsyncGenerator, Dict, Any, List, Optional
from app.models.schemas import ProviderResponse


@dataclass
class StreamEvent:
    """Structured streaming event carrying text deltas, terminal finish reason, or explicit errors."""

    delta: str = ""
    finish_reason: Optional[str] = None
    error: Optional[str] = None


def build_chat_messages(
    prompt: str,
    system_prompt: Optional[str] = None,
    messages: Optional[List[Dict[str, str]]] = None,
) -> List[Dict[str, str]]:
    """
    Build an OpenAI-style chat messages list.
    Preserves caller-supplied role-tagged turns when `messages` is provided;
    otherwise constructs a single user turn with an optional system message.
    """
    if messages:
        return [{"role": m["role"], "content": m["content"]} for m in messages]
    out: List[Dict[str, str]] = []
    if system_prompt:
        out.append({"role": "system", "content": system_prompt})
    out.append({"role": "user", "content": prompt})
    return out


class ModelProvider(abc.ABC):
    """
    Abstract Base Class for all Model Providers (Mock, Ollama, OpenAI, Anthropic, Gemini, etc.)
    Ensures complete provider decoupling from routing logic.
    """

    def __init__(self, provider_id: str, name: str, base_url: Optional[str] = None):
        self.provider_id = provider_id
        self.name = name
        self.base_url = base_url

    @abc.abstractmethod
    async def generate(
        self,
        prompt: str,
        model_id: str,
        system_prompt: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
        messages: Optional[List[Dict[str, str]]] = None,
    ) -> ProviderResponse:
        """Execute a text generation call against the model provider."""
        pass

    @abc.abstractmethod
    async def stream(
        self,
        prompt: str,
        model_id: str,
        system_prompt: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
        messages: Optional[List[Dict[str, str]]] = None,
    ) -> AsyncGenerator[str, None]:
        """Stream generated response chunks."""
        pass

    async def stream_events(
        self,
        prompt: str,
        model_id: str,
        system_prompt: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
        messages: Optional[List[Dict[str, str]]] = None,
    ) -> AsyncGenerator[StreamEvent, None]:
        """
        Stream structured events carrying deltas, terminal finish_reason, and explicit errors.
        Default implementation wraps `stream()` for adapters without custom metadata extraction.
        """
        kwargs: Dict[str, Any] = {
            "prompt": prompt,
            "model_id": model_id,
            "system_prompt": system_prompt,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if messages is not None:
            kwargs["messages"] = messages
        async for chunk in self.stream(**kwargs):
            if chunk:
                yield StreamEvent(delta=chunk)
        yield StreamEvent(finish_reason="stop")

    @abc.abstractmethod
    async def check_health(self) -> Dict[str, Any]:
        """Check provider connectivity, status, and loaded models."""
        pass
