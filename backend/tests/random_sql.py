"""Random SQL for the tests that compare Sidewit's reader with PostgreSQL's parser."""

import re
from collections import Counter
from collections.abc import Callable
from random import Random

from sidewit.postgres.grammar import read_query
from sidewit.postgres.tokens import Lexer

BINARY_OPERATORS = (
    "= <> != < > <= >= + - * / % ^ & | # << >> || ~ ~* !~ !~* ~~ ~~* !~~ !~~* "
    "-> ->> #> #>> #- @> <@ ? ?| ?& @? @@ && -|- &< &> <->"
).split()
PREFIX_OPERATORS = "+ - ~ |/ ||/".split()
_TESTS = "NULL,NOT NULL,TRUE,NOT TRUE,FALSE,UNKNOWN,NOT UNKNOWN".split(",")


def operation(rng: Random, depth: int) -> str:
    """Operators on the columns a to e in any order, without the parentheses a careful author
    would write."""
    if depth <= 0:
        return rng.choice("abcde")

    def operand() -> str:
        return operation(rng, depth - 1 - (rng.random() < 0.3))

    def negation() -> str:
        return rng.choice(["", "NOT "])

    forms: list[tuple[int, Callable[[], str]]] = [
        (46, lambda: f"{operand()} {rng.choice(BINARY_OPERATORS)} {operand()}"),
        (10, lambda: f"{operand()} {rng.choice(['AND', 'OR'])} {operand()}"),
        (6, lambda: f"NOT {operand()}"),
        (6, lambda: f"{rng.choice(PREFIX_OPERATORS)} {operand()}"),
        (8, lambda: f"{operand()} IS {rng.choice(_TESTS)}"),
        (2, lambda: f"{operand()} {rng.choice(['ISNULL', 'NOTNULL'])}"),
        (4, lambda: f"{operand()} IS {negation()}DISTINCT FROM {operand()}"),
        (
            5,
            lambda: (
                f"{operand()} {negation()}{rng.choice(['LIKE', 'ILIKE', 'SIMILAR TO'])} {operand()}"
            ),
        ),
        (3, lambda: f"{operand()} {negation()}IN ({operand()}, {operand()})"),
        (4, lambda: f"{operand()} {negation()}BETWEEN {operand()} AND {operand()}"),
        (4, lambda: f"{operand()}::boolean"),
        (2, lambda: f"{operand()} AT TIME ZONE {operand()}"),
        (2, lambda: f"({operand()})"),
    ]
    weights, choices = zip(*forms, strict=True)
    return rng.choices(choices, weights)[0]()


TABLES = """
CREATE TABLE orders (id int, status text, note text, amount numeric, qty int, paid boolean,
    created_at timestamptz, day date, tags text[], doc jsonb, customer_id int);
CREATE TABLE customers (id int, name text, region text, status text, joined date);
"""
_NUMBERS = """
id;qty;customer_id;1;2;-1;1.5e2;1.;amount;amount * 1.5;length(note);qty % 3;array_length(tags, 1)
round(amount, 2);extract(year from created_at);abs(qty);power(2, qty);ceil(amount);floor(amount)
cast('5' as integer);int '5';qty::double precision;(doc ->> 'n')::numeric(10, 2)
"""
_TEXTS = """
status;note;'A';'it''s';upper(status);note || 'x';doc ->> 'k';'a'::text;cast(id as text)
coalesce(note, status, 'x');substring(note from 2 for 3);trim(both ' ' from note);trim(note)
left(note, 2);case when paid then status else note end;case status when 'A' then 'b' end;tags[1]
$$x$$;(array['a', 'b'])[1];status::character varying(3);varchar(2) 'abc'
"""
_TIMES = """
created_at;now();current_timestamp;created_at + interval '1 day';created_at - interval '1' day
timestamptz '2026-01-01';'2026-01-01'::timestamptz;date_trunc('day', created_at);day + 1
created_at at time zone 'UTC' at time zone 'Asia/Seoul';current_date;date '2026-01-01'
day - interval '1 month' * 2;interval '1 day' * 2 + created_at;make_date(2026, 1, 1)
localtimestamp;to_timestamp(0);timestamp(3) with time zone '2026-01-01'
"""
_SOURCES = """
orders;orders AS o;orders o;ONLY orders;orders *;(SELECT * FROM orders) o
orders o LEFT JOIN (SELECT id AS cid, region FROM customers) q ON o.customer_id = q.cid
orders INNER JOIN (SELECT id AS cid FROM customers) q ON customer_id = cid
orders CROSS JOIN (SELECT 1 AS one) u;orders, (SELECT 1 AS one) u;orders, unnest(tags) AS tag
orders o, LATERAL (SELECT o.amount * 2 AS twice) l;orders, generate_series(1, 3) g
orders, generate_series(1, 3) WITH ORDINALITY AS g(n, i);orders TABLESAMPLE system (10)
(orders CROSS JOIN (SELECT 2 AS two) u);orders NATURAL JOIN (SELECT 5 AS qty) z
orders JOIN (SELECT 5 AS qty) z USING (qty)
orders, generate_series(1, 3) AS g, (SELECT 1 AS one) u, (SELECT 2 AS two) v
"""


def _choices(text: str) -> list[str]:
    return [choice for line in text.strip().splitlines() for choice in line.split(";")]


NUMBERS, TEXTS, TIMES, SOURCES = map(_choices, (_NUMBERS, _TEXTS, _TIMES, _SOURCES))


def _number(rng: Random, depth: int) -> str:
    if depth <= 0 or rng.random() < 0.6:
        return rng.choice(NUMBERS)
    return f"{_number(rng, depth - 1)} {rng.choice('+-*')} {_number(rng, depth - 1)}"


def _text(rng: Random, depth: int) -> str:
    if depth <= 0 or rng.random() < 0.75:
        return rng.choice(TEXTS)
    return f"{_text(rng, depth - 1)} || {_text(rng, depth - 1)}"


def _comparison(rng: Random) -> str:
    left, right = _text(rng, 1), _text(rng, 1)
    return rng.choice(
        [
            f"{_number(rng, 1)} {rng.choice(['=', '<>', '<', '>', '<=', '!='])} {_number(rng, 1)}",
            f"{left} {rng.choice(['=', '<>', '<', 'LIKE', 'ILIKE', '~', 'NOT LIKE'])} {right}",
            f"{rng.choice(TIMES)} {rng.choice(['>=', '<', '<=', '>'])} {rng.choice(TIMES)}",
            f"{left} IN ({right}, {rng.choice(TEXTS)})",
            f"{_number(rng, 1)} BETWEEN {_number(rng, 1)} AND {_number(rng, 1)}",
            f"{left} = ANY ({rng.choice(['tags', 'array[status, note]'])})",
            f"doc {rng.choice(['?', '@>', '<@'])} '{{}}'",
            "tags && array['x']",
            "paid",
        ]
    )


def condition(rng: Random, depth: int) -> str:
    if depth <= 0:
        return _comparison(rng)

    def term() -> str:
        return condition(rng, depth - 1)

    forms: list[tuple[int, Callable[[], str]]] = [
        (35, lambda: _comparison(rng)),
        (15, lambda: f"{term()} AND {term()}"),
        (10, lambda: f"{term()} OR {term()}"),
        (8, lambda: f"NOT {term()}"),
        (6, lambda: f"({term()})"),
        (8, lambda: f"{value(rng)} IS {rng.choice(['', 'NOT '])}NULL"),
        (4, lambda: f"{_comparison(rng)} IS {rng.choice(['TRUE', 'FALSE'])}"),
        (4, lambda: f"{_text(rng, 0)} IS NOT DISTINCT FROM {_text(rng, 0)}"),
        (4, lambda: "NOT EXISTS (SELECT * FROM customers c WHERE c.id = customer_id)"),
        (4, lambda: "customer_id IN (SELECT c.id FROM customers c ORDER BY 1 LIMIT 3)"),
    ]
    weights, choices = zip(*forms, strict=True)
    return rng.choices(choices, weights)[0]()


def value(rng: Random) -> str:
    return rng.choice([_number(rng, 2), _text(rng, 2), rng.choice(TIMES), _comparison(rng)])


def _aggregate(rng: Random) -> str:
    call = rng.choice(
        [
            f"count(DISTINCT {_text(rng, 0)})",
            f"sum({_number(rng, 1)})",
            f"max({rng.choice(TIMES)})",
            f"string_agg({_text(rng, 0)}, ',' ORDER BY id DESC)",
            "percentile_cont(0.5) WITHIN GROUP (ORDER BY amount)",
            "count(*)",
        ]
    )
    return f"{call} FILTER (WHERE {_comparison(rng)})" if rng.random() < 0.3 else call


def _window(rng: Random) -> str:
    call = rng.choice(["row_number()", "sum(amount)", "lag(amount, 1)", "count(*)"])
    frame = rng.choice(["", " ROWS BETWEEN 1 PRECEDING AND CURRENT ROW"])
    window = rng.choice(["PARTITION BY status", f"PARTITION BY status, paid ORDER BY id{frame}"])
    return f"{call} OVER ({window})"


def _grouped(rng: Random, source: str) -> str:
    keys = rng.sample(
        ["status", "paid IS NULL", "date_trunc('month', created_at)", "qty % 2 = 0"], 2
    )
    columns = [f"{key} AS k{i}" for i, key in enumerate(keys)] + [f"{_aggregate(rng)} AS total"]
    sets = rng.choice(["ROLLUP", "CUBE", "GROUPING SETS"])
    group = rng.choice(["1, 2", ", ".join(keys), f"{sets} ({', '.join(keys)})"])
    having = rng.choice(["", " HAVING count(*) > 1", " HAVING sum(amount) >= 10 AND count(*) < 5"])
    order = rng.choice(["", " ORDER BY 1", " ORDER BY k0 DESC NULLS LAST", " ORDER BY count(*), 1"])
    return f"SELECT {', '.join(columns)} FROM {source} GROUP BY {group}{having}{order}"


def statement(rng: Random) -> str:
    """A query on TABLES."""
    common = "WITH w AS NOT MATERIALIZED (SELECT * FROM orders) " if rng.random() < 0.1 else ""
    return common + _select(rng, "w" if common else rng.choice(SOURCES))


def _select(rng: Random, source: str) -> str:
    if rng.random() < 0.7:
        source += f" WHERE {condition(rng, rng.choice([1, 2, 3]))}"
    kind = rng.random()
    if kind < 0.1:
        operation = rng.choice(["UNION", "UNION ALL", "INTERSECT", "EXCEPT"])
        order = rng.choice(["", " ORDER BY x", " ORDER BY 1 DESC LIMIT 5"])
        return f"SELECT id AS x FROM {source} {operation} SELECT id FROM customers{order}"
    if kind < 0.35:
        return _grouped(rng, source)
    columns = [f"{value(rng)} AS c{i}" for i in range(rng.choice([1, 2, 3]))]
    if rng.random() < 0.2:
        columns.append(f"{_window(rng)} AS w")
    distinct = rng.choice(["", "", "DISTINCT ", "DISTINCT ON (status) "])
    tail = rng.choice(["", " LIMIT 10", " OFFSET 2 ROWS FETCH FIRST 3 ROWS ONLY", " LIMIT 2 + 3"])
    return f"SELECT {distinct}{', '.join(columns)} FROM {source}{tail}"


_PIECE = re.compile(r"'(?:[^']|'')*'|\$\$.*?\$\$|::|<=|>=|<>|!=|\|\||->>|\w+|\S")
_EXTRA = (
    "SELECT FROM WHERE GROUP BY ORDER LIMIT OFFSET HAVING UNION ALL INTERSECT EXCEPT DISTINCT ON "
    "AS JOIN LEFT CROSS NATURAL USING AND OR NOT IN IS NULL LIKE BETWEEN EXISTS CASE WHEN THEN "
    "ELSE END INTERVAL DAY DATE TRUE ANY ARRAY WITH ORDINALITY LATERAL VALUES ASC DESC NULLS FIRST "
    "FETCH ROWS ONLY OVER PARTITION FILTER WINDOW CAST COLLATE AT TIME ZONE ESCAPE ROLLUP TOP "
    "REPLACE EXCLUDE QUALIFY x 1 'a' ( ) , . * + - = < [ ] :: ; || / % ^ ~ @> -> ! & | # @ { }"
).split()


def damaged(rng: Random, sql: str) -> str:
    """The statement with one or two words taken out, doubled, swapped, added or replaced."""
    pieces = _PIECE.findall(sql)
    for _ in range(rng.choice([1, 1, 2])):
        place, change = rng.randrange(len(pieces)), rng.random()
        if change < 0.3 and len(pieces) > 1:
            del pieces[place]
        elif change < 0.45:
            pieces.insert(place, pieces[place])
        elif change < 0.6:
            other = rng.randrange(len(pieces))
            pieces[place], pieces[other] = pieces[other], pieces[place]
        elif change < 0.85:
            pieces.insert(place, rng.choice(_EXTRA))
        else:
            pieces[place] = rng.choice(_EXTRA)
    return " ".join(pieces)


def parenthesised(sql: str) -> str:
    """The query with the parentheses that the grammar's reading implies."""
    tokens = list(Lexer(sql))
    before: Counter[int] = Counter()
    after: Counter[int] = Counter()
    for operand in read_query(tokens).operands:
        before[operand.start] += 1
        after[operand.end - 1] += 1
    return " ".join("(" * before[i] + token.text + ")" * after[i] for i, token in enumerate(tokens))


# ORDER BY, GROUP BY and DISTINCT ON on the tables of test_postgres_parity.py: a FROM clause and
# what a query can select from it. The names of outputs are columns of FROM, or not.
_LISTED_SOURCES = {
    "orders": "id status amount orders.id * orders.*",
    "orders o": "id status o.id o.amount o.x *",
    "customers c": "id name c.id c.name *",
    "orders o, customers c": "status o.id c.id c.name o.* *",
    "orders o JOIN customers c USING (id)": "id o.id c.id status name *",
    "orders o NATURAL JOIN customers c": "id o.id c.id name c.*",
    "orders o JOIN customers c ON o.customer_id = c.id": "o.id c.id status c.name",
    "orders a JOIN orders b USING (id, status)": "id status a.id b.status a.amount",
    "(orders o JOIN customers c USING (id)) AS j": "id j.id status j.name o.id j.*",
    "(SELECT id, status AS x FROM orders) q": "id x q.x status *",
    "(SELECT id AS x, id AS x FROM orders) q": "x q.x *",
    "(VALUES (1, 'a')) AS v(id, x)": "id x v.x column1 *",
    "generate_series(1, 3) AS id": "id id.id *",
    "generate_series(1, 3) AS g(x)": "x g.x g *",
    "unnest(ARRAY[1, 2]) WITH ORDINALITY AS u(x, n)": "x n u.n *",
}
_LISTED_NAMES = "id id status amount x n name count".split()
_LISTED_CONSTANTS = "1;1;1;1;1;2;2;2;3;4;0;-1;- 2;'x';'1';1.5;NULL;99999999999;9::int".split(";")


class _Listed:
    def __init__(self, rng: Random):
        self.rng = rng
        self.source, columns = rng.choice(list(_LISTED_SOURCES.items()))
        self.stars = [column for column in columns.split() if column.endswith("*")]
        self.columns = [column for column in columns.split() if not column.endswith("*")]

    def _one_of(self, *forms: tuple[int, Callable[[], str]]) -> str:
        weights, choices = zip(*forms, strict=True)
        return self.rng.choices(choices, weights)[0]()

    def _name(self) -> str:
        return self.rng.choice(_LISTED_NAMES if self.rng.random() < 0.2 else self.columns)

    def item(self) -> str:
        name = self.rng.choice([self._name(), self.rng.choice(_LISTED_NAMES)])
        constant = self.rng.choice(_LISTED_CONSTANTS)
        return self._one_of(
            (55, lambda: name),
            (25, lambda: constant),
            (5, lambda: f"({self.rng.choice([name, constant])})"),
            (4, lambda: f"{name} + 1"),
            (3, lambda: f"count({name})"),
            (3, lambda: f'{name} COLLATE "C"'),
            (3, lambda: f"(SELECT {name})"),
        )

    def group(self) -> str:
        return self._one_of(
            (75, self.item),
            (5, lambda: f"({self.item()}, {self.item()})"),
            (5, lambda: f"ROLLUP ({self.item()}, {self.item()})"),
            (5, lambda: f"CUBE ({self.item()}, ({self.item()}, {self.item()}))"),
            (5, lambda: f"GROUPING SETS (({self.item()}), {self.item()}, ())"),
        )

    def projection(self) -> str:
        if self.stars and self.rng.random() < 0.1:
            return self.rng.choice(self.stars)
        name = self._name()
        projection = self._one_of(
            (60, lambda: name),
            (5, lambda: f"({name})"),
            (8, lambda: f"{name} + 1"),
            (10, lambda: f"{self.rng.choice(['count', 'max'])}({name})"),
            (4, lambda: f"row_number() OVER (ORDER BY {self.item()})"),
            (4, lambda: f"(SELECT max(z.id) FROM customers z WHERE z.id = {name})"),
            # Of no column's type: PostgreSQL drops a cast that changes nothing.
            (4, lambda: f"{name}::smallint"),
            (2, lambda: "1"),
        )
        return projection + self.rng.choice(["", f" AS {self.rng.choice(_LISTED_NAMES)}"])

    def some(self, part: Callable[[], str], most: int) -> str:
        return ", ".join(part() for _ in range(self.rng.randint(1, most)))


def listed(rng: Random) -> str:
    make = _Listed(rng)
    distinct = f"DISTINCT ON ({make.some(make.item, 2)}) " if rng.random() < 0.2 else ""
    query = f"SELECT {distinct}{make.some(make.projection, 3)} FROM {make.source}"
    if rng.random() < 0.35:
        query += f" GROUP BY {make.some(make.group, 2)}"
    order = f" ORDER BY {make.some(make.item, 2)}{rng.choice(['', ' DESC', ' NULLS LAST'])}"
    shape = rng.random()
    if shape < 0.1:
        both = rng.choice(["UNION", "UNION ALL", "EXCEPT"])
        columns = f"{rng.choice(make.columns)} AS id, {make.projection()}"
        return f"SELECT {columns} FROM {make.source} {both} SELECT 1, id AS n FROM orders{order}"
    if shape < 0.15:
        return f"SELECT o.id, ({query}{order} LIMIT 1) FROM orders o"
    if shape < 0.2:
        return f"({query}){order}"
    if shape < 0.25:
        return f"SELECT * FROM ({query}{order}) t"
    return query + (order if rng.random() < 0.6 else "")
