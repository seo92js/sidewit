from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from sidewit.domain.operation import MAX_STATEMENT_CHARACTERS

TOOL_NAME_PATTERN = r"^[a-z][a-z0-9_]{0,63}$"
# The planner's catalog carries every description in full.
MAX_TOOL_DESCRIPTION = 4000
ToolStatus = Literal["valid", "invalid", "stale"]


class ToolOperation(BaseModel):
    """Operation template stored on a Tool: no values; dialect comes from the Context."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["sql"] = "sql"
    statement: str = Field(min_length=1, max_length=MAX_STATEMENT_CHARACTERS)
