"""Differential test: the structural validator must accept exactly the SQL PostgreSQL itself
accepts. Each statement is planned with EXPLAIN (never executed) against tables that mirror
the Context, in a throwaway schema of the test database.

Only structural verdicts are compared. Context value rules (value_not_allowed) are stricter
than PostgreSQL on purpose, so they are left out. When adding a validator rule about names,
columns or query shape, add the statements that motivated it here.
"""

import asyncio
import re
from random import Random

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from sidewit.domain.context import ContextDefinition
from sidewit.validation.sql_validator import validate_sql_operation
from tests.random_sql import listed

SCHEMA = "sidewit_parity"
DDL = f"""
CREATE SCHEMA {SCHEMA};
CREATE TABLE {SCHEMA}.orders (
    id bigint, status text, flag boolean, amount numeric, tags text[], customer_id bigint
);
CREATE TABLE {SCHEMA}.customers (id bigint, name text);
"""
CONTEXT = ContextDefinition.model_validate(
    {
        "resources": [
            {
                "name": "orders",
                "fields": [
                    {"name": "id", "type": "bigint"},
                    {"name": "status", "type": "text", "allowed_values": ["ACTIVE"]},
                    {"name": "flag", "type": "boolean", "allowed_values": [True]},
                    {"name": "amount", "type": "numeric"},
                    {"name": "tags", "type": "text[]"},
                    {"name": "customer_id", "type": "bigint"},
                ],
            },
            {
                "name": "customers",
                "fields": [{"name": "id", "type": "bigint"}, {"name": "name", "type": "text"}],
            },
        ]
    }
)
# Context value rules, deliberately stricter than PostgreSQL.
VALUE_RULES = {"value_not_allowed", "value_unverifiable"}

STATEMENTS = [
    "SELECT q.now FROM (SELECT now() FROM orders) q",
    "SELECT length(name) FROM customers ORDER BY length",
    # JOIN USING / NATURAL
    "SELECT * FROM orders o JOIN customers c USING (id) "
    "UNION ALL SELECT o.id, status, flag, amount, tags, customer_id, name FROM orders o, customers",
    "SELECT * FROM orders o JOIN customers c USING (id) "
    "UNION ALL SELECT o.id, status, flag, amount, tags, customer_id, name, name "
    "FROM orders o, customers",
    "SELECT id FROM orders JOIN customers USING (id)",
    "SELECT id, name FROM orders NATURAL JOIN customers",
    "SELECT o.id, c.id FROM orders o JOIN customers c USING (id)",
    "SELECT c.name FROM orders o JOIN customers c USING (id) WHERE id > 0",
    "SELECT q.id FROM (SELECT * FROM orders JOIN customers USING (id)) q",
    "SELECT q.name FROM (SELECT * FROM orders o JOIN customers c USING (id)) q",
    "SELECT 1 FROM orders o JOIN customers c USING (missing)",
    "SELECT 1 FROM orders o JOIN customers c USING (status)",
    "SELECT 1 FROM orders a JOIN orders b ON true JOIN customers c USING (id)",
    # visibility: correlation and LATERAL
    "SELECT 1 FROM orders o WHERE EXISTS (SELECT 1 FROM customers c WHERE c.id = o.customer_id)",
    "SELECT c.id, (SELECT SUM(o.amount) FROM orders o WHERE o.customer_id = c.id) FROM customers c",
    "SELECT 1 FROM orders o JOIN LATERAL (SELECT o.id) q ON true",
    "SELECT x FROM orders o, LATERAL (SELECT o.amount AS x) l",
    "SELECT 1 FROM orders o WHERE EXISTS (SELECT 1 FROM (SELECT o.id) q)",
    "SELECT 1 FROM orders o JOIN (SELECT o.id) q ON true",
    "SELECT 1 FROM orders o JOIN (SELECT id) q ON true",
    "WITH q AS (SELECT o.id FROM customers) SELECT 1 FROM orders o, q",
    # stars, aliases, ambiguity
    "SELECT o.* FROM orders o",
    "SELECT missing.* FROM orders",
    "SELECT id FROM orders, customers",
    "SELECT status FROM (SELECT status, status FROM orders) q",
    "SELECT q.missing FROM (SELECT * FROM orders) q",
    'SELECT id FROM "ORDERS"',
    "SELECT ID FROM ORDERS",
    "SELECT status AS s FROM orders ORDER BY s",
    "SELECT status AS s, COUNT(*) FROM orders GROUP BY s",
    "SELECT status AS s FROM orders WHERE s = 'ACTIVE'",
    # output aliases only as whole ORDER BY / GROUP BY items
    "SELECT amount AS a FROM orders ORDER BY a + 1",
    "SELECT amount AS a FROM orders GROUP BY a + 1",
    'SELECT status AS s FROM orders ORDER BY s COLLATE "C"',
    "SELECT amount AS a FROM orders ORDER BY (a)",
    "SELECT amount AS a FROM orders ORDER BY a DESC NULLS LAST",
    "SELECT status AS s, COUNT(*) FROM orders GROUP BY ROLLUP (s)",
    "SELECT status AS s, COUNT(*) FROM orders GROUP BY GROUPING SETS ((s), ())",
    "SELECT status AS s, COUNT(*) FROM orders GROUP BY (s)",
    # table functions, recursion, set operations
    "SELECT id FROM orders CROSS JOIN LATERAL unnest(tags) AS t",
    "SELECT o.id, t FROM orders o CROSS JOIN LATERAL unnest(o.tags) AS t",
    "SELECT t.x FROM unnest(ARRAY[1, 2]) AS t(x)",
    "SELECT t.y FROM unnest(ARRAY[1, 2]) AS t(x)",
    "SELECT d FROM generate_series(1, 3) AS d",
    "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 3) SELECT n FROM r",
    "WITH c(x) AS (SELECT id FROM orders) SELECT x FROM c",
    "WITH c(x) AS (SELECT id FROM orders) SELECT id FROM c",
    "SELECT 1 UNION ALL SELECT 1, 2",
    "SELECT id FROM (SELECT 1 AS id UNION ALL SELECT 1, 2) q",
    "SELECT column1 FROM (VALUES (1), (2)) v",
    # casts and literals (structure only; value rules are excluded)
    "SELECT s FROM (SELECT status::text AS s FROM orders) q WHERE s = 'X'",
    "SELECT id FROM orders WHERE status::varchar(1) = 'A'",
    "SELECT id FROM orders WHERE flag::text = 'true'",
    "SELECT id FROM orders WHERE flag = 'true'",
    "SELECT COUNT(*) FILTER (WHERE status = 'ACTIVE') FROM orders",
    "SELECT id FROM orders WHERE status != ALL(ARRAY['ACTIVE'])",
    "SELECT id FROM orders WHERE status = SOME(ARRAY['ACTIVE'])",
    # position: LATERAL items, table functions and ON see only what precedes them
    "SELECT q.id FROM orders o, LATERAL (SELECT c.id) q, customers c",
    "SELECT q.id FROM customers c, orders o, LATERAL (SELECT c.id) q",
    "SELECT o.id FROM orders o JOIN customers c ON x.id = o.id JOIN customers x ON true",
    "SELECT o.id FROM orders o JOIN customers c ON c.id = o.customer_id",
    "SELECT t FROM orders o, unnest(o.tags) AS t",
    "SELECT t FROM unnest(o.tags) AS t, orders o",
    "SELECT 1 FROM orders o WHERE o.id IN (SELECT c.id FROM customers c WHERE c.id = o.id)",
    # join trees: JOIN binds tighter than a comma; RIGHT/FULL JOIN LATERAL sees no left side
    "SELECT o.id FROM orders o, customers c JOIN customers x ON o.id = x.id",
    "SELECT o.id FROM orders o JOIN customers c ON true JOIN customers x ON o.id = x.id",
    "SELECT * FROM orders o RIGHT JOIN LATERAL (SELECT o.id) q ON true",
    "SELECT * FROM orders o FULL JOIN LATERAL (SELECT o.id) q ON true",
    "SELECT * FROM orders o LEFT JOIN LATERAL (SELECT o.id) q ON true",
    "SELECT 1 FROM orders o, customers c JOIN LATERAL (SELECT o.id) q ON true",
    "SELECT 1 FROM orders o, customers c CROSS JOIN LATERAL (SELECT c.id) q",
    "SELECT 1 FROM orders o, customers c RIGHT JOIN LATERAL (SELECT o.id) q ON true",
    "SELECT 1 FROM orders o, customers c RIGHT JOIN LATERAL (SELECT c.id) q ON true",
    "SELECT 1 FROM orders o, customers c, LATERAL (SELECT o.id, c.id) q",
    "SELECT id FROM orders a, customers JOIN orders b USING (id)",
    "SELECT name FROM orders a, customers JOIN orders b USING (id)",
    "SELECT o.id FROM orders o JOIN customers c ON status = 'ACTIVE' JOIN orders x USING (status)",
    "SELECT o.id FROM orders o JOIN orders x USING (status) JOIN customers c ON status = 'ACTIVE'",
    # parenthesized join trees
    "SELECT o.id FROM (orders o JOIN customers c ON o.id = c.id)",
    "SELECT id FROM (orders o JOIN customers c USING (id))",
    "SELECT 1 FROM customers x, (orders o JOIN customers c ON o.id = c.id) "
    "JOIN customers t ON t.id = o.id",
    "SELECT 1 FROM customers x JOIN (orders o JOIN customers c ON x.id = c.id) ON true",
    "SELECT 1 FROM customers x JOIN (orders o JOIN customers c ON o.id = c.id) ON x.id = o.id",
    "SELECT o.id FROM (orders o JOIN customers c ON true) JOIN customers x USING (id)",
    "SELECT q.id FROM (orders o JOIN LATERAL (SELECT o.id) q ON true)",
    # set operations: ORDER BY takes output names, as whole items only
    "SELECT id FROM orders UNION SELECT id FROM customers ORDER BY id",
    "SELECT id AS x FROM orders UNION SELECT id FROM customers ORDER BY x",
    "SELECT id AS x FROM orders UNION SELECT id FROM customers ORDER BY id",
    "SELECT id FROM orders UNION SELECT id FROM customers ORDER BY id + 1",
    "SELECT id FROM orders UNION SELECT id FROM customers ORDER BY orders.id",
    # aliased parenthesized join trees
    "SELECT * FROM (customers c JOIN LATERAL (SELECT c.id AS z) s ON true) AS j",
    "SELECT j.z FROM (customers c JOIN LATERAL (SELECT c.id AS z) s ON true) AS j",
    "SELECT * FROM (customers c JOIN LATERAL (SELECT x.id) s ON true) AS j",
    "SELECT c.id FROM (customers c JOIN orders o ON true) AS j",
    # table column alias lists rename columns
    "SELECT o.x FROM orders AS o(x, s)",
    "SELECT o.id FROM orders AS o(x, s)",
    "SELECT o.amount FROM orders AS o(x, s)",
    "SELECT x FROM orders AS o(x)",
    "SELECT 1 FROM customers AS c(a, b, extra)",
    "SELECT * FROM orders AS o(x) UNION ALL SELECT id, status, flag, amount, tags, customer_id "
    "FROM orders",
    # basic output shape
    "SELECT * FROM (VALUES (1), (1, 2)) q",
    "SELECT * FROM (VALUES (1, 2), (3, 4)) q",
    "SELECT *",
    "SELECT * FROM (SELECT 1) q(a, b)",
    # names PostgreSQL gives unaliased output columns
    "SELECT status, count(*) FROM orders GROUP BY status ORDER BY count DESC",
    "SELECT sum(amount) FROM orders ORDER BY sum",
    "SELECT upper(name) FROM customers ORDER BY upper",
    "SELECT q.count FROM (SELECT count(*) FROM orders) q",
    "SELECT q.count FROM (SELECT count(*) OVER () FROM orders) q",
    "SELECT q.count FROM (SELECT count(*) FILTER (WHERE flag) FROM orders) q",
    "SELECT q.coalesce FROM (SELECT coalesce(amount, 0) FROM orders) q",
    "SELECT q.nullif FROM (SELECT nullif(status, 'x') FROM orders) q",
    "SELECT q.greatest FROM (SELECT greatest(id, 1) FROM orders) q",
    "SELECT q.current_date FROM (SELECT current_date FROM orders) q",
    "SELECT q.exists FROM (SELECT EXISTS (SELECT 1) FROM orders) q",
    "SELECT q.tags FROM (SELECT tags[1] FROM orders) q",
    "SELECT q.amount FROM (SELECT amount::text FROM orders) q",
    "SELECT q.case FROM (SELECT CASE WHEN flag THEN 1 END FROM orders) q",
    "SELECT q.amount FROM (SELECT CASE WHEN flag THEN 0 ELSE amount END FROM orders) q",
    "SELECT q.case FROM (SELECT CASE WHEN flag THEN 0 ELSE amount END FROM orders) q",
    "SELECT q.max FROM (SELECT (SELECT max(id) FROM customers) FROM orders) q",
    "SELECT q.id FROM (SELECT (SELECT max(id) FROM customers) FROM orders) q",
    "SELECT q.year FROM (SELECT extract(year FROM current_date) FROM orders) q",
    "SELECT q.mod FROM (SELECT amount % 2 FROM orders) q",
    "SELECT id AS x, amount AS x FROM orders ORDER BY x",
    "SELECT status AS s, count(*) FROM orders GROUP BY s",
    "SELECT count(*) FROM orders GROUP BY count",
    "SELECT count(*) AS c FROM orders GROUP BY c",
    "SELECT row_number() OVER () AS r FROM orders GROUP BY r",
    # join syntax SQLGlot reads leniently
    "SELECT 1 FROM orders JOIN customers",
    "SELECT 1 FROM orders LEFT JOIN customers",
    "SELECT 1 FROM orders INNER JOIN customers",
    "SELECT 1 FROM orders CROSS JOIN customers ON true",
    "SELECT 1 FROM orders NATURAL JOIN customers ON true",
    "SELECT 1 FROM orders NATURAL JOIN customers USING (id)",
    "SELECT 1 FROM orders CROSS JOIN customers",
    "SELECT 1 FROM orders o CROSS JOIN LATERAL (SELECT 1) s",
    "SELECT 1 FROM orders o, LATERAL (SELECT 1) s",
    "SELECT 1 FROM (orders, customers)",
    "SELECT 1 FROM orders a JOIN customers b, customers c ON true",
    "SELECT 1 FROM orders a JOIN (customers b, customers c) ON true",
    # parentheses in FROM: only a join or a query
    "SELECT 1 FROM ((orders JOIN customers USING (id))) WHERE missing = 1",
    "SELECT o.status FROM (((orders o JOIN customers c ON o.customer_id = c.id)))",
    "SELECT 1 FROM ((orders o JOIN customers c ON true)) AS j",
    "SELECT 1 FROM (orders o JOIN customers c ON true) JOIN customers d ON true",
    "SELECT 1 FROM (orders)",
    "SELECT 1 FROM (orders o)",
    "SELECT 1 FROM ((SELECT 1) q)",
    "SELECT 1 FROM ((SELECT 1)) q",
    "SELECT 1 FROM (generate_series(1, 2))",
    # adjacent string constants continue only across a newline
    "SELECT 'a' 'b' FROM orders",
    "SELECT 'a'\n'b' FROM orders",
    "SELECT 'a' -- c\n'b' FROM orders",
    "SELECT 'a' /* c */\n'b' FROM orders",
    # WITH names, positions, scalar subqueries
    "WITH a AS (SELECT 1 AS x), a AS (SELECT 2 AS x) SELECT x FROM a",
    "WITH a AS (SELECT 1 AS x), b AS (WITH a AS (SELECT 2 AS x) SELECT x FROM a) SELECT x FROM b",
    "SELECT id, status FROM orders ORDER BY 3",
    "SELECT id FROM orders ORDER BY 0",
    "SELECT status, count(*) FROM orders GROUP BY 3",
    "SELECT * FROM orders ORDER BY 6",
    "SELECT * FROM orders ORDER BY 7",
    "SELECT id FROM orders UNION SELECT id FROM orders ORDER BY 2",
    "SELECT (SELECT id, status FROM orders LIMIT 1)",
    "SELECT (SELECT FROM orders)",
    "SELECT (SELECT * FROM customers LIMIT 1)",
    "SELECT id FROM orders WHERE id = (SELECT id, customer_id FROM orders LIMIT 1)",
    "SELECT id FROM orders WHERE (id, customer_id) IN (SELECT id, customer_id FROM orders)",
    "SELECT id FROM orders WHERE EXISTS (SELECT FROM customers)",
    "SELECT ARRAY(SELECT id, status FROM orders)",
    "SELECT 1 FROM orders WHERE id IN (SELECT id, name FROM customers)",
    "SELECT 1 FROM orders WHERE (id, customer_id) IN (SELECT id FROM customers)",
    "SELECT 1 FROM orders WHERE (id, customer_id) IN ((SELECT id, id FROM customers))",
    "SELECT 1 FROM orders WHERE id = ANY (SELECT id, name FROM customers)",
    "SELECT 1 FROM orders o WHERE (o.customer_id, o.id) = (SELECT id, id FROM customers LIMIT 1)",
    "SELECT 1 FROM orders o WHERE (o.customer_id, o.id) > (SELECT id, id FROM customers LIMIT 1)",
    "SELECT 1 FROM orders o WHERE (o.customer_id, o.id) = (SELECT id FROM customers LIMIT 1)",
    # parenthesized queries may return any number of columns
    "(SELECT id, status FROM orders) ORDER BY 1",
    "(SELECT id, status FROM orders LIMIT 5)",
    "(SELECT status, SUM(amount) FROM orders GROUP BY status ORDER BY 2 DESC LIMIT 3) "
    "UNION ALL (SELECT 'other', SUM(amount) FROM orders)",
    "(SELECT id, customer_id FROM orders) UNION (SELECT id, id FROM customers)",
    "SELECT * FROM ((SELECT id, customer_id FROM orders)) s",
    "WITH t AS ((SELECT id, customer_id FROM orders)) SELECT * FROM t",
    "SELECT 1 FROM orders o JOIN LATERAL ((SELECT o.id, o.customer_id)) s ON true",
    "SELECT EXISTS ((SELECT 1, 2))",
    "SELECT * FROM unnest(ARRAY[1, 2]) WITH ORDINALITY AS u(x, n) ORDER BY 2",
    "SELECT n FROM ROWS FROM (generate_series(1, 2)) AS g(n)",
    # column lists on a CTE reference rename its columns for that reference
    "WITH t AS (SELECT status, amount FROM orders) SELECT x.a FROM t AS x(a)",
    "WITH t AS (SELECT status, amount FROM orders) SELECT x.status FROM t AS x(a)",
    "WITH t AS (SELECT status, amount FROM orders) SELECT x.amount FROM t AS x(a)",
    "WITH t AS (SELECT status, amount FROM orders) SELECT 1 FROM t AS x(a, b, c)",
    "WITH t(s, m) AS (SELECT status, amount FROM orders) SELECT x.m FROM t AS x(amount)",
    "WITH t(s, m) AS (SELECT status, amount FROM orders) SELECT x.s FROM t AS x(amount)",
    # operators and the row constructor
    "SELECT 1 FROM orders WHERE tags && ARRAY['a']",
    "SELECT 1 FROM orders WHERE tags <@ ARRAY['a']",
    "SELECT 1 FROM orders WHERE status ~* 'a' AND status !~* 'b'",
    "SELECT 1 FROM orders WHERE ROW(id, status) = ROW(1, 'ACTIVE')",
    # schema-qualified column references
    "SELECT x.orders.id FROM orders",
    # DISTINCT ON takes output names and positions, as ORDER BY does
    "SELECT DISTINCT ON (s) status AS s, id FROM orders ORDER BY s, id",
    "SELECT DISTINCT ON (s + 1) id AS s FROM orders",
    "SELECT DISTINCT ON (x) id AS x, amount AS x FROM orders",
    "SELECT DISTINCT ON (2) id, status FROM orders ORDER BY 2",
    "SELECT DISTINCT ON (3) id, status FROM orders",
    "SELECT DISTINCT ON (status) id FROM orders ORDER BY status",
    # an array operand of ANY is a subquery only when written as one
    "SELECT 1 FROM orders WHERE status = ANY('{ACTIVE}')",
    "SELECT 1 FROM orders WHERE status = ANY((SELECT 'ACTIVE'))",
    # a join under one name hides its tables, also from the subqueries of the query around it
    "SELECT * FROM (orders o JOIN customers c ON c.id IN (SELECT id FROM customers)) AS j",
    "SELECT * FROM (orders o JOIN customers c ON c.id IN (SELECT bogus FROM customers)) AS j",
    "SELECT * FROM (customers c JOIN orders o ON o.id = (SELECT c.id)) AS j",
    "SELECT j.status FROM (orders o JOIN customers c ON true) AS j",
    "SELECT o.status FROM (orders o JOIN customers c ON true) AS j",
    "SELECT j.id FROM (orders o JOIN customers c ON true) AS j",
    "SELECT j.id FROM (orders o JOIN customers c USING (id)) AS j",
    "SELECT x FROM (orders o JOIN customers c ON true) AS j(x)",
    # VALUES is a query like any other
    "VALUES (1, 'a'), (2, 'b') ORDER BY column2",
    "VALUES (1, 'a'), (2, 'b') ORDER BY column3",
    "SELECT 1 FROM orders o JOIN LATERAL (VALUES ((SELECT max(id) FROM customers))) v(x) ON true",
    "SELECT 1 FROM orders o JOIN LATERAL (VALUES (o.id)) v(x) ON v.x = o.id",
    "SELECT 1 FROM orders o JOIN (VALUES (o.id)) v(x) ON true",
    "SELECT 1 FROM orders WHERE id IN (VALUES (1), (2))",
    "SELECT 1 FROM orders WHERE id IN (VALUES (1, 2))",
    "SELECT 1 FROM orders WHERE (id, status) IN (VALUES (1, 'ACTIVE'))",
    "SELECT id FROM orders UNION VALUES (1) ORDER BY id",
    "SELECT id FROM orders UNION VALUES (1, 2)",
    "WITH v(a, b) AS (VALUES (1, 'x')) SELECT a, b FROM v",
    "WITH v AS (VALUES (1, 'x')) SELECT column1, column3 FROM v",
]

# The same with the code of Sidewit's error (None: valid), so also checked without a database.
VERDICTS = {
    # a constant in ORDER BY, GROUP BY and DISTINCT ON is a position
    "SELECT id, status FROM orders ORDER BY (2)": None,
    "SELECT id, status FROM orders ORDER BY 2, 3": "sql_analysis_error",
    "SELECT id, status FROM orders ORDER BY (3)": "sql_analysis_error",
    "SELECT id, status FROM orders ORDER BY -1": "sql_analysis_error",
    "SELECT id, status FROM orders ORDER BY 1.5": "sql_analysis_error",
    "SELECT id, status FROM orders ORDER BY 99999999999": "sql_analysis_error",
    "SELECT id, status FROM orders ORDER BY 'id'": "sql_analysis_error",
    "SELECT id, status FROM orders ORDER BY NULL": "sql_analysis_error",
    # since PostgreSQL 15; to 14, TRUE is 't'::bool
    "SELECT id, status FROM orders ORDER BY TRUE": "sql_analysis_error",
    "SELECT id FROM orders GROUP BY id, FALSE": "sql_analysis_error",
    "SELECT id FROM orders GROUP BY 'id'": "sql_analysis_error",
    "SELECT DISTINCT ON ('id') id FROM orders": "sql_analysis_error",
    "SELECT status, count(*) FROM orders GROUP BY ROLLUP (1)": None,
    "SELECT status, count(*) FROM orders GROUP BY CUBE (1, (3))": "sql_analysis_error",
    "SELECT status, count(*) FROM orders GROUP BY GROUPING SETS ((1), (3), ())": (
        "sql_analysis_error"
    ),
    "SELECT * FROM orders o JOIN customers c USING (id) ORDER BY 7": None,
    "SELECT * FROM orders o JOIN customers c USING (id) ORDER BY 8": "sql_analysis_error",
    # any other expression is not, nor is one in a window or an aggregate function
    "SELECT id, status FROM orders ORDER BY 5::int": None,
    "SELECT id, status FROM orders ORDER BY NOT TRUE": None,
    "SELECT row_number() OVER (ORDER BY 5) FROM orders": None,
    "SELECT string_agg(status, ',' ORDER BY 5) FROM orders": None,
    # a name in ORDER BY and DISTINCT ON is an output column first, then one of FROM
    "SELECT id AS status FROM orders ORDER BY status": None,
    "SELECT id AS status, amount AS status FROM orders ORDER BY status": "ambiguous_field",
    "SELECT DISTINCT ON (status) id AS status, amount AS status FROM orders": "ambiguous_field",
    "SELECT id AS x FROM orders ORDER BY amount": None,
    "SELECT id AS x FROM orders o, customers c ORDER BY id": "ambiguous_field",
    "SELECT count(*) AS x, row_number() OVER (ORDER BY x) FROM orders GROUP BY id": "unknown_field",
    "SELECT id AS x, string_agg(status, ',' ORDER BY x) FROM orders GROUP BY id": "unknown_field",
    # an output written twice is one
    "SELECT id, id FROM orders ORDER BY id": None,
    "SELECT o.id, id FROM orders o ORDER BY id": None,
    "SELECT (id), id AS id FROM orders ORDER BY id": None,
    "SELECT *, id FROM orders ORDER BY id": None,
    "SELECT o.*, o.id FROM orders o, customers c ORDER BY id": None,
    "SELECT amount + 1 AS x, amount + 1 AS x FROM orders ORDER BY x": None,
    "SELECT *, g AS n FROM generate_series(1, 3) AS g(n) ORDER BY n": None,
    "SELECT *, amount AS id FROM orders ORDER BY id": "ambiguous_field",
    "SELECT * FROM (SELECT id AS x, id AS x FROM orders) q ORDER BY x": "ambiguous_field",
    "SELECT amount + 1 AS x, amount + 2 AS x FROM orders ORDER BY x": "ambiguous_field",
    "SELECT * FROM orders o, customers c ORDER BY id": "ambiguous_field",
    "SELECT o.id, c.id FROM orders o JOIN customers c ON o.id = c.id ORDER BY id": (
        "ambiguous_field"
    ),
    "SELECT id, o.id FROM orders o JOIN customers c USING (id) ORDER BY id": None,
    "SELECT id, c.id FROM orders o JOIN customers c USING (id) ORDER BY id": "ambiguous_field",
    "SELECT id, c.id FROM orders o RIGHT JOIN customers c USING (id) ORDER BY id": None,
    "SELECT id, o.id FROM orders o FULL JOIN customers c USING (id) ORDER BY id": "ambiguous_field",
    # a name in GROUP BY is a column of this query's FROM first, then an output column
    "SELECT count(*) AS status FROM orders GROUP BY status": None,
    "SELECT count(*) AS name FROM orders GROUP BY name": "sql_analysis_error",
    "SELECT (SELECT count(*) AS name FROM orders GROUP BY name) FROM customers": (
        "sql_analysis_error"
    ),
    "SELECT o.id FROM orders o, customers c GROUP BY id": "ambiguous_field",
    # and never something that is computed after grouping
    "SELECT status, count(*) FROM orders GROUP BY 1, 2": "sql_analysis_error",
    "SELECT status FROM orders GROUP BY status, max(id)": "sql_analysis_error",
    "SELECT count(*) + 1 AS n FROM orders GROUP BY (n)": "sql_analysis_error",
    "SELECT every(flag) AS n FROM orders GROUP BY n": "sql_analysis_error",
    "SELECT jsonb_agg(id) AS n FROM orders GROUP BY ROLLUP (n)": "sql_analysis_error",
    "SELECT rank() OVER (ORDER BY id) AS n FROM orders GROUP BY n": "sql_analysis_error",
    "SELECT id FROM orders GROUP BY id, row_number() OVER ()": "sql_analysis_error",
    "SELECT (SELECT max(id) FROM customers) AS n FROM orders GROUP BY n": None,
    # UNION, INTERSECT and EXCEPT are ordered by their output only
    "SELECT id FROM orders UNION SELECT id FROM customers ORDER BY (1) DESC": None,
    "SELECT id FROM orders UNION SELECT id AS x FROM customers ORDER BY x": "sql_analysis_error",
    "SELECT id FROM orders UNION SELECT id FROM customers ORDER BY 'id'": "sql_analysis_error",
    "SELECT id FROM orders UNION SELECT id FROM customers ORDER BY -id": "sql_analysis_error",
    "SELECT id, id FROM orders UNION SELECT id, 1 FROM customers ORDER BY id": "ambiguous_field",
    # parentheses do not make another query of a SELECT
    "(SELECT id AS x FROM orders) ORDER BY x": None,
    "(SELECT id FROM orders) ORDER BY status": None,
    "(SELECT id FROM orders) ORDER BY missing": "unknown_field",
    "((SELECT id FROM orders)) ORDER BY 2": "sql_analysis_error",
    # columns of a function in FROM
    "SELECT key, value FROM jsonb_each('{}')": None,
    "SELECT k, e.value FROM jsonb_each('{}') AS e(k)": None,
    "SELECT e.key FROM jsonb_each('{}') AS e(k)": "unknown_field",
    "SELECT key FROM jsonb_array_elements('[]')": "unknown_field",
    "SELECT value, e, e.value FROM jsonb_array_elements('[]') AS e": None,
    "SELECT e.e FROM jsonb_array_elements('[]') AS e": "unknown_field",
    "SELECT generate_series FROM generate_series(1, 3)": None,
    "SELECT generate_series FROM generate_series(1, 3) AS g": "unknown_field",
    "SELECT g, g.g FROM generate_series(1, 3) AS g": None,
    "SELECT g, g.n FROM generate_series(1, 3) AS g(n)": None,
    "SELECT g.g FROM generate_series(1, 3) AS g(n)": "unknown_field",
    "SELECT lower, l FROM lower('A'), lower('B') AS l": None,
    "SELECT coalesce, date_trunc.date_trunc FROM coalesce(1, 2), date_trunc('day', now())": None,
    "SELECT ltrim, btrim FROM trim(leading from 'a'), trim('a')": None,
    "SELECT 1 FROM generate_series(1, 2), generate_series(3, 4)": "sql_analysis_error",
    "SELECT lower.key, ordinality FROM ROWS FROM (lower('A'), jsonb_each('{}')) "
    "WITH ORDINALITY": None,
    "SELECT lower.upper FROM ROWS FROM (lower('A'), upper('b'))": None,
    "SELECT upper.lower FROM ROWS FROM (lower('A'), upper('b'))": "unknown_resource",
    "SELECT r.lower, r.upper FROM ROWS FROM (lower('A'), upper('b')) AS r": None,
    "SELECT u, u.x FROM unnest(ARRAY[1]) AS u(x)": None,
    "SELECT u.x, y FROM unnest(ARRAY[1], ARRAY['a']) AS u(x, y)": None,
    "SELECT u.y FROM unnest(ARRAY[1]) AS u(x)": "unknown_field",
    # WITH ORDINALITY adds one
    "SELECT g.g, g.ordinality FROM generate_series(1, 3) WITH ORDINALITY AS g": None,
    "SELECT n, i FROM generate_series(1, 3) WITH ORDINALITY AS g(n, i)": None,
    "SELECT n, ordinality FROM generate_series(1, 3) WITH ORDINALITY AS g(n)": None,
    "SELECT g.ordinality FROM generate_series(1, 3) WITH ORDINALITY AS g(n, i)": "unknown_field",
    "SELECT g.ordinality FROM generate_series(1, 3) AS g": "unknown_field",
    "SELECT 1 FROM generate_series(1, 3) WITH ORDINALITY AS g(n, i, x)": "sql_analysis_error",
    "SELECT 1 FROM generate_series(1, 3) AS g(n, i)": "sql_analysis_error",
    "SELECT key, ordinality FROM jsonb_each('{}') WITH ORDINALITY": None,
    "SELECT x, ordinality FROM unnest(ARRAY[1]) WITH ORDINALITY AS u(x)": None,
    "SELECT ordinality FROM unnest(ARRAY[1]) WITH ORDINALITY AS u(x, n)": "unknown_field",
    "SELECT r.key, r.ordinality FROM ROWS FROM (generate_series(1, 2), jsonb_each('{}')) "
    "WITH ORDINALITY AS r": None,
    "SELECT r.n, r.key FROM ROWS FROM (generate_series(1, 2), jsonb_each('{}')) AS r(n, k)": (
        "unknown_field"
    ),
    # a subquery has the columns of the row on the other side of a comparison, or one
    "SELECT 1 FROM orders WHERE (id, status) = SOME (SELECT 1, 'ACTIVE')": None,
    "SELECT 1 FROM orders WHERE ROW(id, status) <> ALL (SELECT 1, 'ACTIVE')": None,
    "SELECT 1 FROM orders WHERE id = SOME (SELECT 1, 2)": "sql_analysis_error",
    "SELECT 1 FROM orders WHERE id <> ALL (SELECT 1, 2)": "sql_analysis_error",
    "SELECT 1 FROM orders WHERE (id, status) = ANY (SELECT 1)": "sql_analysis_error",
    "SELECT 1 FROM orders WHERE (id, id) IN ((SELECT 1, 2), (3, 4))": "sql_analysis_error",
    "SELECT 1 FROM orders WHERE id IN ((SELECT 1), (SELECT 2))": None,
    "SELECT 1 FROM orders WHERE (SELECT 1, 2) = (id, id)": "sql_analysis_error",
    "SELECT 1 FROM orders WHERE (SELECT 1, 2) IS NULL": "sql_analysis_error",
    # a list of column names is for those who read a query, not for the query itself
    "WITH t(a) AS (SELECT amount * 2 AS twice FROM orders ORDER BY twice) SELECT a FROM t": None,
    "WITH t(a) AS (SELECT id FROM orders UNION SELECT id FROM customers ORDER BY id) "
    "SELECT a FROM t": None,
    "WITH t(a) AS (SELECT id FROM orders UNION SELECT id FROM customers ORDER BY a) "
    "SELECT a FROM t": "sql_analysis_error",
    "SELECT a FROM (SELECT amount * 2 AS twice FROM orders ORDER BY a) q(a)": "unknown_field",
    "SELECT a, count FROM (SELECT status AS s, count(*) FROM orders GROUP BY s) q(a)": None,
    "SELECT s FROM (SELECT status AS s, count(*) FROM orders GROUP BY s) q(a)": "unknown_field",
    "SELECT x FROM (VALUES (1, 2) ORDER BY column1) v(x)": None,
    "SELECT x FROM (VALUES (1, 2) ORDER BY x) v(x)": "unknown_field",
    "SELECT l.a FROM orders o, LATERAL (SELECT o.id AS x ORDER BY x) l(a)": None,
    "SELECT x, status FROM (SELECT id, status FROM orders) t(a) JOIN customers c(x, y) ON a = x": (
        None
    ),
    "WITH t(a) AS (SELECT id, status FROM orders) SELECT x, status FROM t AS u(x)": None,
    "WITH t(a) AS (SELECT id, status FROM orders) SELECT a FROM t AS u(x)": "unknown_field",
    "WITH t(a, b) AS (SELECT id FROM orders) SELECT a FROM t": "sql_analysis_error",
    # a recursive query reads all of itself, by the names of its first arm or of the list
    "WITH RECURSIVE t AS (SELECT * FROM orders UNION ALL SELECT * FROM t) SELECT flag FROM t": None,
    "WITH RECURSIVE t AS (SELECT * FROM orders UNION ALL SELECT t.* FROM t WHERE t.missing) "
    "SELECT id FROM t": "unknown_field",
    "WITH RECURSIVE t AS (SELECT * FROM orders UNION ALL SELECT *, 1 FROM t) SELECT id FROM t": (
        "sql_analysis_error"
    ),
    "WITH RECURSIVE t(a) AS (SELECT id FROM orders UNION ALL SELECT id FROM t) SELECT a FROM t": (
        "unknown_field"
    ),
    "WITH RECURSIVE t(a) AS (SELECT id FROM orders UNION ALL SELECT y FROM t AS x(y)) "
    "SELECT a FROM t": None,
    "WITH RECURSIVE t AS ((SELECT id FROM orders UNION SELECT id FROM customers) "
    "UNION ALL SELECT t.id FROM t) SELECT id FROM t": None,
    # names of columns without an alias
    "SELECT q.ceil FROM (SELECT ceil(amount) FROM orders) q": None,
    "SELECT q.ceil FROM (SELECT ceiling(amount) FROM orders) q": "unknown_field",
    "SELECT q.extract FROM (SELECT extract(year FROM current_date) FROM orders) q": None,
    "SELECT q.now FROM (SELECT current_timestamp FROM orders) q": "unknown_field",
    "SELECT q.text FROM (SELECT 'a'::text FROM orders) q": None,
    "SELECT int4 FROM (SELECT 1::int) q": None,
    "SELECT int FROM (SELECT 1::int) q": "unknown_field",
    'SELECT "case" FROM (SELECT CASE WHEN true THEN 1 ELSE amount + 1 END FROM orders) q': None,
}

# PostgreSQL accepts these, but Sidewit cannot check what they read: whole-row references
# (every column as one value) and subqueries SQLGlot builds no scope for. They are rejected.
UNCHECKABLE = {
    "SELECT o FROM orders o": "unknown_field",
    "SELECT (o).status FROM orders o": "unknown_field",
    "SELECT count(o) FROM orders o WHERE o IS NOT NULL": "unknown_field",
    "SELECT q FROM (SELECT id FROM orders) q": "unknown_field",
    "SELECT e FROM jsonb_each('{}') AS e": "unknown_field",
    "SELECT g FROM generate_series(1, 3) WITH ORDINALITY AS g(n)": "unknown_field",
    "SELECT id FROM orders UNION SELECT id FROM orders LIMIT (SELECT max(id) FROM orders)": (
        "sql_analysis_error"
    ),
    "SELECT id FROM orders UNION SELECT id FROM orders OFFSET (SELECT 1)": "sql_analysis_error",
}


@pytest.fixture(scope="module")
def postgres_verdicts(database_url) -> dict[str, str | None]:
    """statement -> None when PostgreSQL plans it, else its error message."""

    async def plan_all() -> dict[str, str | None]:
        engine = create_async_engine(database_url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
        verdicts: dict[str, str | None] = {}
        try:
            async with engine.connect() as conn:
                await conn.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
                for statement in filter(None, (s.strip() for s in DDL.split(";"))):
                    await conn.execute(text(statement))
                await conn.execute(text(f"SET search_path TO {SCHEMA}"))
                for sql in [*STATEMENTS, *VERDICTS, *UNCHECKABLE]:
                    try:
                        await conn.exec_driver_sql("EXPLAIN " + sql)
                        verdicts[sql] = None
                    except Exception as e:  # noqa: BLE001 - any planner error is the verdict
                        verdicts[sql] = str(getattr(e, "orig", e)).splitlines()[0]
                await conn.execute(text(f"DROP SCHEMA {SCHEMA} CASCADE"))
        finally:
            await engine.dispose()
        return verdicts

    return asyncio.run(plan_all())


@pytest.mark.parametrize(("sql", "expected"), (VERDICTS | UNCHECKABLE).items())
def test_verdict(sql, expected):
    result = validate_sql_operation(sql, "postgresql", CONTEXT, {})
    codes = {e.code for e in result.errors} - VALUE_RULES
    assert codes == ({expected} if expected else set())


@pytest.mark.parametrize("sql", [*STATEMENTS, *VERDICTS])
def test_validator_matches_postgres(sql, postgres_verdicts):
    result = validate_sql_operation(sql, "postgresql", CONTEXT, {})
    structural = [f"{e.code}: {e.message}" for e in result.errors if e.code not in VALUE_RULES]
    postgres = postgres_verdicts[sql]
    assert (postgres is None) == (not structural), (
        f"PostgreSQL: {postgres or 'accepts'}; validator: {structural or 'accepts'}"
    )


@pytest.mark.parametrize("sql", UNCHECKABLE)
def test_refused_sql_is_valid_in_postgres(sql, postgres_verdicts):
    """Else it belongs to VERDICTS."""
    assert postgres_verdicts[sql] is None


# Of the rules PostgreSQL applies to these items, Sidewit checks what an item names, not that
# the other expressions of the query fit it ("must appear in the GROUP BY clause").
_ABOUT_NAMES = re.compile(
    r"^column .* does not exist|is ambiguous|is not in select list|non-integer constant|"
    r"missing FROM-clause|not allowed in GROUP BY|invalid UNION/INTERSECT/EXCEPT ORDER BY|"
    r"invalid reference"
)


async def test_list_items_are_looked_up_as_in_postgres(database_url):
    """Random ORDER BY, GROUP BY and DISTINCT ON; change the seed to look for more."""
    url = make_url(database_url).set(drivername="postgresql")
    connection = await asyncpg.connect(
        url.render_as_string(hide_password=False), statement_cache_size=0
    )
    rng = Random(20261226)
    verdicts = {True: 0, False: 0}
    try:
        async with connection.transaction():
            await connection.execute(DDL)
            await connection.execute(f"SET LOCAL search_path = {SCHEMA}")
            for _ in range(4000):
                sql, error = listed(rng), None
                try:
                    async with connection.transaction():
                        await connection.prepare(sql)
                except asyncpg.PostgresError as e:
                    error = str(e)
                    if not _ABOUT_NAMES.search(error):
                        continue
                result = validate_sql_operation(sql, "postgresql", CONTEXT, {})
                errors = [e.message for e in result.errors if e.code not in VALUE_RULES]
                assert (error is None) == (not errors), f"{sql}: {error or errors}"
                verdicts[error is None] += 1
            await connection.execute(f"DROP SCHEMA {SCHEMA} CASCADE")
    finally:
        await connection.close()
    assert min(verdicts.values()) > 500, verdicts
