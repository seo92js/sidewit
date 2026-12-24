"""Splits a DDL script into statements the way psql does, without parsing them.

pg_dump writes scripts for psql, not plain SQL: besides statements they hold meta-commands
(`\\restrict`, `\\connect`) and COPY data. A statement ends at a semicolon outside quotes,
comments, parentheses and a function's BEGIN ATOMIC ... END, so one this project does not
read cannot affect the others.
"""

import re
from collections.abc import Iterator

from sidewit.postgres.tokens import Lexer, Token, TokenReader

_COPY_END = re.compile(r"^\\\.[ \t\r]*$", re.MULTILINE)


def split_script(script: str) -> Iterator[list[Token]]:
    lexer = Lexer(script.removeprefix("\ufeff"))
    statement: list[Token] = []
    parentheses = blocks = 0
    for token in lexer:
        if token.kind == "meta":
            continue
        if token.kind == "symbol" and token.text == ";" and not parentheses and not blocks:
            if statement:
                yield statement
                if _reads_copy_data(statement):
                    lexer.skip_past(_COPY_END)
            statement = []
            continue
        statement.append(token)
        if token.kind == "symbol":
            parentheses = max(0, parentheses + (token.text == "(") - (token.text == ")"))
        elif token.kind == "word" and not parentheses and _is_routine(statement):
            blocks += _block_change(token.text.upper(), blocks)
    if statement:
        yield statement


def _reads_copy_data(statement: list[Token]) -> bool:
    """`COPY t FROM stdin;` is followed by its rows, up to a line holding `\\.`."""
    pairs = zip(statement, statement[1:], strict=False)
    return statement[0].is_word("COPY") and any(
        a.is_word("FROM") and b.is_word("STDIN") for a, b in pairs
    )


def _is_routine(statement: list[Token]) -> bool:
    reader = TokenReader(statement[:4])
    if not reader.accept("CREATE"):
        return False
    reader.accept("OR", "REPLACE")
    return reader.at("FUNCTION") or reader.at("PROCEDURE")


def _block_change(word: str, blocks: int) -> int:
    """psql's rule for the body of an SQL-standard function: BEGIN ATOMIC ... END may hold
    semicolons, and CASE also closes with END."""
    if word == "BEGIN" or (word == "CASE" and blocks):
        return 1
    return -1 if word == "END" and blocks else 0
