from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


Query = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
Quantity = Annotated[int, Field(gt=0, lt=2**63)]
Notes = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1024)]


class _Intent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class AddIntent(_Intent):
    kind: Literal["add"] = "add"
    query: Query
    quantity: Quantity
    notes: Notes


class ChangeIntent(_Intent):
    kind: Literal["change"] = "change"
    item_query: Query
    quantity: Quantity


class RemoveIntent(_Intent):
    kind: Literal["remove"] = "remove"
    item_query: Query


class Clarify(_Intent):
    kind: Literal["clarify"] = "clarify"
    question: str


class NoIntent(_Intent):
    kind: Literal["none"] = "none"


IntentResult = Annotated[
    AddIntent | ChangeIntent | RemoveIntent | Clarify | NoIntent,
    Field(discriminator="kind"),
]


def clarification(locale: str, *, ru: str, en: str) -> Clarify:
    return Clarify(question=en if locale.partition("-")[0].lower() == "en" else ru)
