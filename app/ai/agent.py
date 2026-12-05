import asyncio
import json
import re

from pydantic import ValidationError

from app.ai.mock import MockIntentProvider
from app.ai.provider import EDIT_TOOLS, IntentProvider, IntentProviderUnavailable, OpenAIIntentProvider
from app.ai.schemas import AddIntent, IntentResult, NoIntent, clarification
from app.catalog.search import normalize_catalog_name
from app.config import Settings
from app.contracts import InvalidInput


def _unique_arguments(fields: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(fields)
    if len(result) != len(fields):
        raise ValueError("Duplicate tool arguments.")
    return result


class IntentExtractor:
    def __init__(self, provider: IntentProvider, *, timeout: float = 10) -> None:
        self._provider = provider
        self._timeout = timeout

    async def extract(self, text: str, *, locale: str) -> IntentResult:
        text = text.strip()
        if not text:
            return NoIntent()
        fallback = clarification(
            locale,
            ru="Уточните одно действие с заказом, название позиции и количество, если оно меняется.",
            en="Specify one order edit, the item name and the quantity if it changes.",
        )
        if len(text) > 4096:
            return fallback
        try:
            async with asyncio.timeout(self._timeout):
                calls = await self._provider.call(text, locale=locale)
        except TimeoutError:
            raise IntentProviderUnavailable("The model provider timed out.") from None
        if len(calls) != 1:
            return fallback

        call = calls[0]
        if len(call.arguments) > 8192:
            return fallback
        try:
            arguments = json.loads(call.arguments, object_pairs_hook=_unique_arguments)
            if not isinstance(arguments, dict) or "kind" in arguments:
                return fallback
            if call.name == "no_intent" and not arguments:
                return NoIntent()
            model = EDIT_TOOLS.get(call.name)
            if model is not None:
                result = model.model_validate(arguments)
                query = result.query if isinstance(result, AddIntent) else result.item_query
                normalized_query = re.escape(normalize_catalog_name(query))
                source = normalize_catalog_name(text)
                notes = normalize_catalog_name(result.notes) if isinstance(result, AddIntent) else ""
                if re.search(rf"(?<!\w){normalized_query}(?!\w)", source) and notes in source:
                    return result
        except (ValidationError, ValueError, RecursionError):
            return fallback
        return fallback


def build_intent_extractor(settings: Settings) -> IntentExtractor:
    if settings.llm_provider == "mock":
        return IntentExtractor(MockIntentProvider())
    if settings.llm_api_key is None or not settings.llm_api_key.get_secret_value().strip():
        raise InvalidInput("OpenAI intent extraction requires YOCASSA_LLM_API_KEY.")
    return IntentExtractor(OpenAIIntentProvider(settings.llm_model, settings.llm_api_key))
