import json
import re

from app.ai.provider import ToolCall


_ADD = re.compile(r"(?:добавь|добавить|add)\s+([0-9]{1,19})\s+(.+)", re.IGNORECASE)
_CHANGE = re.compile(r"(?:измени|изменить|change)\s+(.+?)\s+(?:на|to)\s+([0-9]{1,19})", re.IGNORECASE)
_REMOVE = re.compile(r"(?:убери|удали|remove)\s+(.+)", re.IGNORECASE)


class MockIntentProvider:
    """Recognize simple commands locally for the demo and tests."""

    async def call(self, text: str, *, locale: str) -> tuple[ToolCall, ...]:
        if match := _ADD.fullmatch(text):
            name = "add_item"
            arguments = {"quantity": int(match[1]), "query": match[2], "notes": ""}
        elif match := _CHANGE.fullmatch(text):
            name = "change_quantity"
            arguments = {"item_query": match[1], "quantity": int(match[2])}
        elif match := _REMOVE.fullmatch(text):
            name = "remove_item"
            arguments = {"item_query": match[1]}
        else:
            name = "no_intent"
            arguments = {}
        return (ToolCall(name, json.dumps(arguments, ensure_ascii=False)),)
