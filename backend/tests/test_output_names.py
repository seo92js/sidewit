"""Differential test: the names of unaliased columns against PostgreSQL's."""

import re

from sidewit.sql import parse_query
from sidewit.validation.output_names import output_name

EXPRESSIONS = """
a; t.a; "A b"; ((a)); d[1]; (d)[1:2]; a + 1; -a; 1; 'x'; NULL; :x; true; NOT true; a IS NULL; a > 1
a = ANY (d); b COLLATE "C"; b || 'x'; b LIKE 'x'; b ~ 'x'; e -> 'a'; a ^ 2; |/ 4; ||/ 8
count(*); sum(a); min(DISTINCT a); lower(b); "lower"(b); pg_catalog.lower(b); ceil(1.5)
ceiling(1.5); log(2.0); log10(2.0); length(b); char_length(b); character_length(b); pow(2, 3)
power(2, 3); var_samp(a); variance(a); stddev(a); stddev_samp(a); every(true); bool_and(true)
strpos(b, 'x'); position('x' IN b); substr(b, 1); substring(b, 1); substring(b FROM 1 FOR 2)
trim(b); trim(b, 'x'); trim(BOTH 'x' FROM b); trim(LEADING 'x' FROM b); trim(TRAILING FROM b)
btrim(b); ltrim(b); rtrim(b); extract(year FROM c); date_part('year', c); date_trunc('day', c)
to_char(c, 'YYYY'); json_extract_path(e::json, 'a'); json_extract_path_text(e::json, 'a')
uuid('6f1b0e0e-0000-4000-8000-000000000000'); date(c); now(); current_timestamp
current_timestamp(3); current_date; current_time; localtime; localtimestamp(0)
generate_series(1, 2); unnest(d); string_agg(b, ',' ORDER BY b); json_agg(a); jsonb_agg(a)
array_agg(a); coalesce(a, 1); greatest(a, 1); least(a, 1); nullif(a, 1)
count(*) FILTER (WHERE a > 1); row_number() OVER (); lag(a, 1, 2) OVER (ORDER BY a)
percentile_cont(0.5) WITHIN GROUP (ORDER BY a); rank(1) WITHIN GROUP (ORDER BY a)
a::text; 'x'::text; 1::int; 1::bigint; '1'::numeric(10, 2); '1'::decimal; '1'::float; '1'::real
'1'::double precision; 'x'::varchar(3); 'x'::char(3); 'x'::"char"; 'x'::bpchar; '1'::varbit
now()::date; '10:00'::time with time zone; '2024-01-01'::timestamp(3); date '2024-01-01'
interval '1' day; '1'::interval day to second(3); '{1}'::int[]; '1'::oid; true::text
(a + 1)::text; (1::int)::text; (a::int)::text; CAST(lower(b) AS varchar); ('{1}'::int[])[1]
CASE WHEN true THEN 1 END; CASE WHEN true THEN 1 ELSE a END; CASE WHEN true THEN 1 ELSE a + 1 END
CASE WHEN true THEN '1' ELSE '2'::text END; (CASE WHEN true THEN 1 END)::text
CASE WHEN true THEN 1 ELSE CASE WHEN true THEN 1 END END; CASE WHEN true THEN true ELSE false END
ARRAY[1]; ARRAY(SELECT 1); (ARRAY[1])[1]; EXISTS (SELECT 1); (SELECT 1); (SELECT 1)::text
(SELECT a FROM t); (SELECT count(*) FROM t); (SELECT a AS z FROM t); (SELECT a FROM t) + 1
(SELECT a FROM t UNION SELECT 2); (SELECT 1 AS n)::text; (SELECT true)::int; 1 IN (SELECT 1)
(SELECT x FROM (VALUES (1)) v(x)); (WITH q AS (SELECT 1 AS k) SELECT k FROM q)
ROW(1, 2); (1, 2); ROW(1); (1, 2) = (1, 2); c AT TIME ZONE 'UTC'; (c AT TIME ZONE 'UTC')::date
(c, c) OVERLAPS (c, c); b IS DISTINCT FROM 'x'; b BETWEEN 'a' AND 'b'; b SIMILAR TO 'x'
a AS z; a z; lower(b) "Lower"
"""


async def test_columns_have_the_names_postgresql_gives_them(connection):
    await connection.execute(
        'CREATE TEMP TABLE t (a int, "A b" int, b text, c timestamptz, d int[], e jsonb)'
    )
    expressions = [text.strip() for text in re.split("[;\n]", EXPRESSIONS) if text.strip()]
    expected, found = {}, {}
    for text in expressions:
        sql = f"SELECT {text} FROM t"
        prepared = await connection.prepare(sql.replace(":x", "$1"))
        expected[text] = prepared.get_attributes()[0].name
        found[text] = output_name(parse_query(sql, "postgresql").tree.selects[0]) or "?column?"
    if connection.get_server_version().major < 15:  # TRUE is 't'::bool there
        expected |= {"true": "?column?", "(SELECT true)::int": "?column?"}
    assert found == expected
