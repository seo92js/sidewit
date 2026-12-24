"""A DDL script is split into statements by psql's rules, whatever the statements contain."""

import pytest

from sidewit.ddl.script import split_script
from sidewit.postgres.errors import SqlSyntaxError
from sidewit.postgres.tokens import written


def texts(script: str) -> list[str]:
    return [written(statement) for statement in split_script(script)]


@pytest.mark.parametrize(
    "statement",
    [
        "COMMENT ON TABLE t IS 'a; b'",
        "COMMENT ON TABLE t IS 'it''s; (fine'",
        r"COMMENT ON TABLE t IS E'it\'s; (fine'",
        r"COMMENT ON TABLE t IS 'ends with a backslash\'",
        "COMMENT ON TABLE t IS 'a;\n\\d+ -- ; /*\n'",
        'CREATE TABLE "a; ""b"" (" (id int)',
        "DO $$ BEGIN PERFORM 1; END $$",
        "DO $한글_1$ BEGIN; $$ ' $x$; $한글_1$",
        "CREATE RULE r AS ON INSERT TO t DO (DELETE FROM a; DELETE FROM b)",
        "CREATE FUNCTION f() RETURNS int BEGIN ATOMIC SELECT 1; SELECT 2; END",
        "create or replace procedure p() begin atomic select case when a then 1 end; end",
    ],
)
def test_a_semicolon_inside_a_statement_does_not_end_it(statement):
    assert texts(f"SELECT 0;{statement};\nSELECT 1") == ["SELECT 0", statement, "SELECT 1"]


def test_begin_and_case_open_a_block_only_in_a_function():
    script = "BEGIN; SELECT CASE WHEN a THEN 1 END; CREATE TABLE t (id int); END; COMMIT;"
    assert texts(script) == [
        "BEGIN",
        "SELECT CASE WHEN a THEN 1 END",
        "CREATE TABLE t (id int)",
        "END",
        "COMMIT",
    ]


@pytest.mark.parametrize(
    "script",
    [
        "SELECT 1 -- ; '\n+ 2;",
        "SELECT/* ; ' */1/* a /* nested; */ b; */+ 2;",
        "\ufeffSELECT 1\r\n+ 2;\r\n",
        "\\restrict a;b'c\nSELECT 1\n+ 2;\n\\unrestrict",
        "\\connect db\n\n;;SELECT 1 + 2",
        "SELECT 1 + 2 -- no semicolon",
    ],
)
def test_comments_and_psql_commands_are_not_part_of_a_statement(script):
    assert texts(script) == ["SELECT 1 + 2"]


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("COPY public.t (a) FROM stdin;\n1;\t'\n\\N\n\\.\nSELECT 1;", ["COPY", "SELECT"]),
        ('copy t from STDIN with (format csv);\n"a;\n\\.\r\nSELECT 1;', ["copy", "SELECT"]),
        ("COPY t FROM stdin;\n1;\n2;\n", ["COPY"]),
        ("COPY t FROM '/data.csv'; SELECT 1;", ["COPY", "SELECT"]),
        ("COPY t TO stdout; SELECT 1;", ["COPY", "SELECT"]),
    ],
)
def test_rows_after_copy_from_stdin_are_not_statements(script, expected):
    assert [text.split()[0] for text in texts(script)] == expected


@pytest.mark.parametrize(
    ("script", "message"),
    [
        ("SELECT 1;\nSELECT 'a;\nSELECT 2;", "Line 2: the text opened by ' is not closed."),
        ('SELECT 1;\n\nSELECT "a;', 'Line 3: the text opened by " is not closed.'),
        ("/* a /* b */\nSELECT 1;", "Line 1: the text opened by /* is not closed."),
        ("DO $a$ x $b$;\n", "Line 1: the text opened by $a$ is not closed."),
    ],
)
def test_an_unclosed_text_is_reported_where_it_starts(script, message):
    with pytest.raises(SqlSyntaxError) as error:
        texts(script)
    assert str(error.value) == message


def test_tokens_know_their_line_in_the_script():
    script = "/* 1\n2 */ SELECT 'a\nb', c;\r\n\\echo x\nCOPY t FROM stdin;\n1\n\\.\nSELECT 2;"
    lines = [(token.text, token.line) for s in split_script(script) for token in s]
    assert lines[:4] == [("SELECT", 2), ("'a\nb'", 2), (",", 3), ("c", 3)]
    assert lines[4] == ("COPY", 5) and lines[-2:] == [("SELECT", 8), ("2", 8)]
