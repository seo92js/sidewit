from typing import Any, Literal

from pydantic import BaseModel

from sidewit.domain.dialect import Dialect
from sidewit.domain.params import InputType

MAX_STATEMENT_CHARACTERS = 64_000
MAX_PLAN_OPERATIONS = 5
# What a step id looks like. Whether a plan has that step is checked against the plan, so
# stored Tools stay readable when the maximum changes.
STEP_ID_PATTERN = r"^step_[1-9][0-9]*$"


def step_id(position: int) -> str:
    """The id of a plan's step, counted from 1."""
    return f"step_{position}"


class SqlOperation(BaseModel):
    type: Literal["sql"] = "sql"
    dialect: Dialect
    statement: str
    # An omitted optional Tool input is bound as null; array types come only from Tools.
    parameters: dict[str, Any]
    parameter_types: dict[str, InputType]
