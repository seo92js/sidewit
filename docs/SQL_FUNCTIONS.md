# SQL function policy

Sidewit checks every function and operator against closed lists, including those inside
subqueries, CTEs and FROM sources. The check applies to /validate, generated SQL,
Tool saves and Tool invocations. It is independent of the model and cannot be changed by
instructions in a question.

Common aggregates, string, numeric, date/time, window and JSON functions are supported.
The authoritative lists are in [postgres/functions.py](../backend/sidewit/postgres/functions.py),
written as PostgreSQL function names (for example `unnest`, `json_agg`, `var_pop`,
`date_trunc`, `string_agg`) with the number of arguments they take. A call with any other
number, such as `lower(a, b)`, is a `sql_parse_error`.

A call is identified by the name PostgreSQL resolves. An unquoted name folds to lower case;
a quoted name is used exactly as written, so `"lower"(x)` is lower but `"LOWER"(x)` names a
different (possibly user-defined) function and is rejected. Names SQLGlot understands but
PostgreSQL does not provide, such as `median` or `timestamp_trunc`, are rejected too.
`date(x)` and `uuid(x)` are the only types that can be called like a function; write a cast for
the others. SQL syntax (CASE, CAST, COLLATE, ARRAY, EXISTS, the row constructor `ROW(a, b)`) is no
function; a quoted `"row"(...)` is a function call.

Operators are listed as `OPERATORS` in the same file: comparison, arithmetic, bit, text matching,
JSON, containment and distance (`<->`) operators. PostgreSQL reads operator characters without a
space between them as one operator, so `a|-1` asks for an operator `|-` and is rejected; write
`a | -1`.

Unknown functions and schema-qualified calls are rejected with function_not_allowed, as are
casts to object identifier types that look names up in the system catalogs (`regclass`,
`regrole`, `regproc`, `regtype`, `regnamespace` and the other `reg*` types): `'pg_authid'::regclass`
reveals objects outside the Context. A cast to `oid` itself is a plain number.
This includes pg_sleep, pg_read_file, lo_import, set_config, sequence mutation,
administrative functions, query_to_xml and dblink. Supported table functions such as
unnest, generate_series, JSON array-element and entry functions remain available.
There is no prefix-based permission or arbitrary custom-function override.

## PostGIS

In the Context editor, enable **Allow supported PostGIS functions**, then save. API clients
can include **"sql_extensions": ["postgis"]** in the Context definition.

Merge this field into the rest of your existing definition when updating a Context; it is
not a patch request. The default is []. Both DDL import modes preserve the setting.

This enables a limited set of spatial functions, including ST_DWithin, ST_Distance,
ST_Contains, ST_Intersects, ST_MakePoint, ST_SetSRID and ST_Transform.
Unknown ST_* names are still rejected. PostGIS must already exist in the executing
database; Sidewit does not install extensions or verify function signatures.

## Strings and time

Dollar-quoted strings participate in the same placeholder and value checks as ordinary
strings. PostgreSQL escape, Unicode and bit strings (E'...', U&'...', B'...', X'...') are rejected
with unsupported_string_literal: decoding them incompletely would permit bypasses. Bind the
value as a parameter instead.

Generate continues to reject database-clock expressions. This includes the special date words
`now`, `today`, `tomorrow` and `yesterday` wherever PostgreSQL reads the text as a date: in casts,
and where a constant or string parameter takes the type of a date it is used with (a comparison,
`greatest(created_at, 'today')`, `ARRAY[created_at, 'today']`, a UNION column), also through
aliases, CTEs and subqueries. Text that the query puts together is rejected with
relative_time_unverifiable if it could spell one of the words, such as `('to' || 'day')::date`;
`(year || '-01-01')::date` is fine. Supply an absolute date/date-time parameter instead. Ordinary
text such as name = 'today' remains valid. The rules are in [the specification](SPEC.md#72-policies-and-checks).
Saved Tools retain the existing default policy that permits clock functions.

## Upgrade and execution boundary

Previously saved Tools may no longer pass. Revalidate them after upgrading; invocation
always checks the current policy. Replace unsupported calls or rewrite escape strings as
parameters. A Context-version mismatch is displayed as stale, without an old success
verdict.

An allowlisted name does not prove execution safety: database overloads, custom casts,
operators, search paths, privileges, resource cost and business meaning are outside static
validation. Use a least-privilege execution role, trusted schemas/search paths and execution
limits in the application that runs the returned operation.
