"""Playbook rule validator: exactly six fields, and a machine-evaluable condition."""

from datetime import UTC, date
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from app.playbook.conditions import parse_condition

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Action(_Strict):
    """`escalate` and `flag` both reach the named role. `pass` never clears another rule's escalation."""

    type: Literal["escalate", "flag", "pass"]
    assign_to: Text | None = None

    @model_validator(mode="after")
    def _role(self) -> "Action":
        if (self.type == "pass") == (self.assign_to is not None):
            raise ValueError("escalate and flag need assign_to; pass must not have it")
        return self


class EffectiveWindow(_Strict):
    """Both dates are inclusive, in UTC."""

    start: date
    end: date

    @model_validator(mode="after")
    def _order(self) -> "EffectiveWindow":
        if self.end < self.start:
            raise ValueError("effective_window ends before it starts")
        return self


class Authority(_Strict):
    approver_name: Text
    timestamp: AwareDatetime


class RuleSpec(_Strict):
    rule_id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")]
    condition: str
    action: Action
    precedence: Annotated[int, Field(strict=True, ge=1, le=1_000_000)]  # 1 is the strongest
    effective_window: EffectiveWindow
    authority: Authority

    @field_validator("condition")
    @classmethod
    def _evaluable(cls, value: str) -> str:
        parse_condition(value)
        return value.strip()

    @model_validator(mode="after")
    def _approved_before_effective(self) -> "RuleSpec":
        if self.authority.timestamp.astimezone(UTC).date() > self.effective_window.start:
            raise ValueError("a rule cannot take effect before the date it was approved")
        return self
