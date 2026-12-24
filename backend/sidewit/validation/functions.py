"""Closed policy for SQL functions and operators, by the names PostgreSQL resolves.

This limits the operations Sidewit returns; it is not a database privilege boundary.
An application's search_path, overloads, casts and operators remain its responsibility.
"""

from sqlglot import exp

from sidewit.domain.issue import Issue
from sidewit.postgres.functions import AGGREGATES, OPERATORS, POSTGIS, POSTGRES_FUNCTIONS
from sidewit.sql import Query

# Called without a name of their own to look up.
_SYNTAX = frozenset(
    {
        *("current_date", "current_time", "current_timestamp", "localtime", "localtimestamp"),
        *("tablesample bernoulli", "tablesample system"),
    }
)


def function_name(node: exp.Expression) -> str | None:
    """PostgreSQL's name of the function that `node` calls."""
    if isinstance(node, exp.Anonymous):
        return node.name
    if isinstance(node, exp.StrPosition):
        return "position"
    if not isinstance(node, exp.Func):
        return None
    return node.meta.get("name") or node.sql_name().lower()  # an aggregate, or a form: EXTRACT


def arguments(node: exp.Expression) -> list[exp.Expression]:
    """The arguments of a function that is no form of its own, as written."""
    return node.expressions if isinstance(node, exp.Anonymous) else [node.this, *node.expressions]


def is_aggregate(node: exp.Expression) -> bool:
    return function_name(node) in AGGREGATES


def function_issues(query: Query, extensions: list[str]) -> list[Issue]:
    allowed = POSTGRES_FUNCTIONS | _SYNTAX | (POSTGIS if "postgis" in extensions else frozenset())
    refused = {
        name: f"Function '{name}' is not supported by the SQL function policy."
        for name in sorted(query.functions - allowed)
    }
    refused |= {
        name: f"Operator '{name}' is not supported by the SQL function policy. PostgreSQL reads "
        "operator characters without a space between them as one operator."
        for name in sorted(query.operators - OPERATORS)
    }
    refused |= {
        name: f"Casts to '{name}' look up database objects by name, outside the Context, and are "
        "not supported."
        for name in sorted({type_.name for type_ in query.types} & _CATALOG_LOOKUP_TYPES)
    }
    return [
        Issue(code="function_not_allowed", message=message, ref=name)
        for name, message in refused.items()
    ]


# Object identifier types whose input function resolves a name in the system catalogs
# (`'pg_authid'::regclass`): existence and OIDs of objects outside the Context. `oid` itself
# is a plain number.
_CATALOG_LOOKUP_TYPES = frozenset(
    """
regclass regcollation regconfig regdictionary regnamespace regoper regoperator regproc
regprocedure regrole regtype
""".split()
)
