from typing import Any, Literal

from pydantic import BaseModel

from sidewit.domain.dialect import Dialect
from sidewit.domain.params import InputType


class SqlOperation(BaseModel):
    type: Literal["sql"] = "sql"
    dialect: Dialect
    statement: str
    # An omitted optional Tool input is bound as null; array types come only from Tools.
    parameters: dict[str, Any]
    parameter_types: dict[str, InputType]
