"""PostgreSQL's lexical rules (src/backend/parser/scan.l) and a reader for the result."""

import re
from collections.abc import Collection, Iterable, Iterator, Sequence
from string import ascii_lowercase, ascii_uppercase
from typing import NamedTuple

from sidewit.postgres.errors import SqlSyntaxError

# Any character outside ASCII belongs to a name, even a wide space: PostgreSQL works on bytes.
_NAME = r"[A-Za-z_\x80-\U0010ffff][\w$\x80-\U0010ffff]*"
_SPACE = r"[ \t\n\r\f\v]"
# String constants separated by a line break are one constant.
_BREAK = rf"(?:[ \t\f\v]|--[^\n\r]*)*+[\n\r](?:{_SPACE}|--[^\n\r]*[\n\r])*+"
_QUOTED = r"'(?:[^']|'')*+'"
_ESCAPED = r"'(?:[^'\\]|\\.|'')*+'"
_LEXEME = re.compile(
    rf"""
      (?P<space> {_SPACE}+ | --[^\n\r]* )
    | (?P<comment> /\* )
    | (?P<string> [eE]{_ESCAPED}(?:{_BREAK}{_ESCAPED})*
                | (?:[bBxX]|[uU]&)?{_QUOTED}(?:{_BREAK}{_QUOTED})* )
    | (?P<national> [nN](?=') )
    | (?P<name> "(?:[^"]|"")*+" )
    | (?P<unicode> [uU]&" )
    | (?P<unclosed> (?:[bBeExX]|[uU]&)?' | " )
    | (?P<dollar> \$ (?:[A-Za-z_\x80-\U0010ffff][\w\x80-\U0010ffff]*)? \$ )
    | (?P<word> {_NAME} )
    | (?P<number> \.?[0-9][\w.]*(?:(?<=[eE])[+-][0-9]\w*)? )
    | (?P<cast> :[:=] )
    | (?P<parameter> :{_NAME} | \$[0-9]+ )
    | (?P<operator> [~!@\#^&|`?+\-*/%<>=]+ )
    | (?P<meta> \\[^\n]* )
    | (?P<symbol> . )
    """,
    re.VERBOSE | re.DOTALL,
)
_COMMENT_MARK = re.compile(r"/\*|\*/")
_COMPARED_PLACEHOLDER = re.compile(r"(<>|[<>!]=|[<>=])[?%]")
_STRING_PART = re.compile(rf"(?:{_BREAK})?({_QUOTED})")
_FOLDED = str.maketrans(ascii_uppercase, ascii_lowercase)
_PLAIN = re.compile(r"[a-z_][a-z0-9_]*")


def folded(name: str) -> str:
    """An unquoted name as the database stores it. Only ASCII letters have a lower case here
    (in a UTF-8 database), unlike in str.lower()."""
    return name.translate(_FOLDED)


def quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def needs_quotes(name: str, keywords: Collection[str]) -> bool:
    """Without them PostgreSQL reads another name than this stored one, or one of these
    keywords, which are not names where it is used."""
    return not _PLAIN.fullmatch(name) or name.upper() in keywords


def spelled(name: str, keywords: Collection[str]) -> str:
    """A stored name in SQL."""
    return quoted(name) if needs_quotes(name, keywords) else name


class Token(NamedTuple):
    # word (unquoted), name (quoted), string, number, parameter, symbol or meta (a psql command)
    kind: str
    text: str
    start: int
    line: int

    def __str__(self) -> str:
        """For messages."""
        text = self.text if len(self.text) <= 40 else self.text[:40] + "..."
        return text if text[0] in "'\"" else f"'{text}'"

    def is_word(self, word: str) -> bool:
        return self.kind == "word" and self.text.upper() == word

    def stored_name(self) -> str:
        """What a word or a quoted name refers to."""
        if self.kind == "name":
            return self.text[1:-1].replace('""', '"')
        return folded(self.text)

    def string_value(self) -> str | None:
        """What a string constant stands for. None if it has a prefix (E'...', U&'...', B'...'):
        those are not decoded."""
        if self.text.startswith("$"):
            tag = self.text[: self.text.index("$", 1) + 1]
            return self.text[len(tag) : -len(tag)]
        if not self.text.startswith("'"):
            return None
        parts = _STRING_PART.findall(self.text)
        return "".join(part[1:-1] for part in parts).replace("''", "'")


class Lexer:
    """The tokens of a text, without white space and comments. `:name` is Sidewit's
    placeholder; `$1` is PostgreSQL's."""

    def __init__(self, text: str) -> None:
        self._text = text
        self._position = 0
        self._line = 1

    def __iter__(self) -> Iterator[Token]:
        while self._position < len(self._text):
            match = _LEXEME.match(self._text, self._position)
            assert match is not None and match.lastgroup  # `symbol` matches any character
            kind, text, end = match.lastgroup, match.group(), match.end()
            if kind == "comment":
                end = self._comment_end()
            elif kind == "dollar":
                kind, end = "string", self._closing(text, end)
            elif kind == "operator":
                kind, end = "symbol", self._position + len(_operator(text))
            elif kind == "cast":
                kind = "symbol"
            elif kind == "unicode":
                raise SqlSyntaxError('Unicode names (U&"...") are not supported.', self._line)
            elif text == '""':
                raise SqlSyntaxError("a name in double quotes must not be empty.", self._line)
            elif kind == "unclosed":
                raise self._unclosed(text[-1])
            text = self._text[self._position : end]
            if kind == "national":  # PostgreSQL reads N'a' as NCHAR 'a'
                kind, text = "word", "nchar"
            token = Token(kind, text, self._position, self._line)
            self._move(end)
            if kind not in {"space", "comment"}:
                yield token

    def skip_past(self, pattern: re.Pattern[str]) -> None:
        """Continues after the next match, or at the end of the text."""
        match = pattern.search(self._text, self._position)
        self._move(match.end() if match else len(self._text))

    def _move(self, end: int) -> None:
        self._line += self._text.count("\n", self._position, end)
        self._position = end

    def _closing(self, tag: str, start: int) -> int:
        end = self._text.find(tag, start)
        if end < 0:
            raise self._unclosed(tag)
        return end + len(tag)

    def _comment_end(self) -> int:
        """PostgreSQL nests /* block /* comments */ */."""
        depth = 0
        for match in _COMMENT_MARK.finditer(self._text, self._position):
            depth += 1 if match.group() == "/*" else -1
            if depth == 0:
                return match.end()
        raise self._unclosed("/*")

    def _unclosed(self, mark: str) -> SqlSyntaxError:
        return SqlSyntaxError(f"the text opened by {mark} is not closed.", self._line)


def _operator(text: str) -> str:
    """The operator a run of operator characters starts with. A comment ends it, and `+` or `-`
    does not (`a *-1`), unless it has a character that standard operators do not use (`@-`).
    `a=?` and `a=%s` hold no such operator but a placeholder of another tool."""
    text = re.split(r"/\*|--", text, maxsplit=1)[0]
    if match := _COMPARED_PLACEHOLDER.fullmatch(text):
        return match.group(1)
    if set(text) & set("~!@#^&|`?%"):
        return text
    return text[0] + text[1:].rstrip("+-")


def written(tokens: Sequence[Token]) -> str:
    """The source text of tokens in a row, with one space for white space and comments."""
    pieces: list[str] = []
    end = tokens[0].start if tokens else 0
    for token in tokens:
        pieces += [" "] if token.start > end else []
        pieces.append(token.text)
        end = token.start + len(token.text)
    return "".join(pieces)


class TokenReader:
    """Walks tokens. Keywords are given in upper case."""

    def __init__(self, tokens: Sequence[Token]) -> None:
        self._tokens = tokens
        self._position = 0

    def __bool__(self) -> bool:
        return self._position < len(self._tokens)

    @property
    def token(self) -> Token | None:
        """The next one."""
        return self._tokens[self._position] if self else None

    def at(self, *words: str) -> bool:
        """These keywords come next."""
        coming = self._tokens[self._position : self._position + len(words)]
        return len(coming) == len(words) and all(
            token.is_word(word) for token, word in zip(coming, words, strict=True)
        )

    def accept(self, *words: str) -> bool:
        """Moves past these keywords if they come next."""
        found = self.at(*words)
        self._position += len(words) if found else 0
        return found

    def at_symbol(self, text: str) -> bool:
        token = self.token
        return token is not None and token.kind == "symbol" and token.text == text

    def accept_symbol(self, text: str) -> bool:
        found = self.at_symbol(text)
        self._position += found
        return found

    def expected(self, what: str) -> SqlSyntaxError:
        return self.error(f"expected {what}, found {self.token or 'the end'}.")

    def error(self, message: str) -> SqlSyntaxError:
        """At the next token or, at the end, the last one."""
        here = self.token or (self._tokens[-1] if self._tokens else None)
        return SqlSyntaxError(message, here.line if here else 1)

    def _accept_one(self, words: Iterable[str]) -> bool:
        return any(self.accept(word) for word in words)

    def _accept_kind(self, kind: str) -> bool:
        token = self.token
        found = token is not None and token.kind == kind
        self._position += found
        return found

    def _accept_word(self, *excluded: Collection[str]) -> bool:
        """A quoted name, or a word in none of these keyword categories."""
        token = self.token
        if token is None or token.kind not in {"name", "word"}:
            return False
        found = token.kind == "name" or not any(token.text.upper() in words for words in excluded)
        self._position += found
        return found
