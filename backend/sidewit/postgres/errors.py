"""Why a text is not accepted as SQL."""

COMPLEXITY_MESSAGE = "SQL exceeds the supported nesting or complexity limit."


class SqlError(ValueError):
    """The message is for whoever wrote the SQL, a person or a model."""


class SqlSyntaxError(SqlError):
    """Text PostgreSQL's parser rejects."""

    def __init__(self, message: str, line: int) -> None:
        super().__init__(f"Line {line}: {message}")


class StatementNotAllowedError(SqlError):
    """SQL that does more than read, wherever in the statement."""


class MultipleStatementsError(SqlError):
    pass


class UnsupportedStringError(SqlError):
    pass


class SqlComplexityError(SqlError):
    def __init__(self) -> None:
        super().__init__(COMPLEXITY_MESSAGE)
