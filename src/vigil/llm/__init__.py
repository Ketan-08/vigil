from vigil.config import Settings
from vigil.llm.base import LLMClient, LLMResponse, ToolCall, ToolSpec


def build_llm(settings: Settings) -> LLMClient:
    if settings.llm_provider == "anthropic":
        if not settings.anthropic_api_key:
            raise RuntimeError("VIGIL_ANTHROPIC_API_KEY is not set")
        from vigil.llm.anthropic_client import AnthropicClient

        return AnthropicClient(settings.anthropic_api_key, settings.llm_model, settings.llm_max_tokens)
    if settings.llm_provider == "openai":
        from vigil.llm.openai_client import OpenAIClient

        return OpenAIClient(settings.openai_api_key, settings.llm_model, settings.llm_max_tokens,
                            settings.openai_base_url)
    raise RuntimeError("llm_provider=mock is only for tests; pass a ScriptedLLM explicitly")


__all__ = ["LLMClient", "LLMResponse", "ToolCall", "ToolSpec", "build_llm"]
