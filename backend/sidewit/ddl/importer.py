"""Turns DDL into a ContextDefinition preview (SPEC §5.1 import-ddl)."""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from sidewit.ddl.checks import CheckValueError, ValueList, value_lists
from sidewit.ddl.script import split_script
from sidewit.ddl.statements import (
    AlterEnum,
    AlterTable,
    Check,
    Column,
    Constraint,
    CreateEnum,
    CreateTable,
    ForeignKey,
    Like,
    NotNull,
    PrimaryKey,
    QualifiedName,
    SetSearchPath,
    read_statement,
)
from sidewit.domain.context import (
    ContextDefinition,
    ContextField,
    Relation,
    Resource,
    allowed_value_issues,
    check_field_count,
    definition_issues,
    misfit_aliases,
)
from sidewit.domain.dialect import Dialect, user_type_identity
from sidewit.domain.issue import Issue
from sidewit.domain.metric import field_type
from sidewit.postgres.errors import SqlError, SqlSyntaxError
from sidewit.postgres.keywords import COMMANDS
from sidewit.postgres.tokens import Token, written
from sidewit.sql import AnalysisBudget

__all__ = ["DdlParseError", "ImportMode", "ImportResult", "PendingForeignKey", "import_ddl"]

ImportMode = Literal["merge", "replace"]

# Not types in PostgreSQL but shorthands for a NOT NULL column with a sequence.
_SERIAL = {
    "smallserial": "smallint",
    "serial2": "smallint",
    "serial": "int",
    "serial4": "int",
    "bigserial": "bigint",
    "serial8": "bigint",
}


class DdlParseError(Exception):
    """DDL that PostgreSQL would reject or a Context cannot hold."""


class PendingForeignKey(BaseModel):
    """A foreign key whose tables are not in the Context yet, named as in the DDL: `users`, or
    `auth.users` for one that names its schema."""

    model_config = ConfigDict(extra="forbid")

    table: str = Field(min_length=1, max_length=256)
    column: str = Field(min_length=1, max_length=256)
    ref_table: str = Field(min_length=1, max_length=256)
    ref_column: str | None = Field(default=None, min_length=1, max_length=256)


@dataclass
class _Table:
    name: QualifiedName
    fields: dict[str, ContextField] = field(default_factory=dict)  # by lower-cased name
    # What CHECKs allow for a field; those with NO INHERIT hold for this table only.
    lists: dict[str, ValueList] = field(default_factory=dict)
    own_lists: dict[str, ValueList] = field(default_factory=dict)


@dataclass
class _Parsed:
    dialect: Dialect
    # Tables this DDL creates, by lower-cased name: a Context has one table per name, whatever
    # its schema.
    tables: dict[str, _Table] = field(default_factory=dict)
    enums: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    foreign_keys: list[PendingForeignKey] = field(default_factory=list)
    # ADD PRIMARY KEY for tables this DDL does not create (pg_dump --section=post-data):
    # applied to the merged Context.
    other_keys: list[tuple[QualifiedName, list[str]]] = field(default_factory=list)
    unqualified: set[QualifiedName] = field(default_factory=set)
    warnings: list[Issue] = field(default_factory=list)
    # A short script can ask for much work: tables copy each other's columns and values.
    budget: AnalysisBudget = field(default_factory=AnalysisBudget)

    def warn(self, code: str, message: str, ref: str | None = None) -> None:
        self.warnings.append(Issue(code=code, message=message, ref=ref))


@dataclass
class ImportResult:
    definition: ContextDefinition
    warning_details: list[Issue]
    pending_foreign_keys: list[PendingForeignKey] = field(default_factory=list)


def import_ddl(
    existing: ContextDefinition,
    ddl: str,
    dialect: Dialect,
    mode: ImportMode,
    pending_foreign_keys: list[PendingForeignKey] | None = None,
) -> ImportResult:
    try:
        parsed = _parse(ddl, dialect)
        resources = [_resource(table, parsed) for table in parsed.tables.values()]
    except (SqlError, CheckValueError) as e:
        raise DdlParseError(str(e)) from e
    except ValidationError as e:
        details = "; ".join(f"{error['input']!r}: {error['msg']}" for error in e.errors())
        raise DdlParseError(
            f"DDL contains a name or value unsupported by Context: {details}"
        ) from e
    merge = mode == "merge"
    draft = ContextDefinition(
        resources=_merge_resources(existing.resources, resources, parsed) if merge else resources,
        relations=list(existing.relations) if merge else [],
        rules=existing.rules,
        metrics=existing.metrics,
        sql_extensions=existing.sql_extensions,
    )
    foreign_keys = [*(pending_foreign_keys or []), *parsed.foreign_keys]
    names = [QualifiedName.parse(name) for fk in foreign_keys for name in (fk.table, fk.ref_table)]
    names += [name for name, _ in parsed.other_keys]
    ambiguous = _ambiguous_names(names, parsed)
    for name, columns in parsed.other_keys:
        if name.name.lower() in ambiguous:
            parsed.warn("ambiguous_table", f"Ignored PRIMARY KEY on '{name}': {_AMBIGUOUS}")
        elif not merge or (resource := draft.find_resource(name.name)) is None:
            parsed.warn(
                "unsupported_alter",
                f"Ignored PRIMARY KEY on '{name}': the table is not in the DDL or the Context.",
            )
        else:
            _drop_schema(name, parsed)
            _replace_primary_key(draft, resource, columns, parsed)
    pending = _add_relations(draft, foreign_keys, ambiguous, parsed)
    _make_savable(draft, parsed)
    return ImportResult(draft, parsed.warnings, pending)


# script -> tables -------------------------------------------------------------------------


def _parse(ddl: str, dialect: Dialect) -> _Parsed:
    parsed = _Parsed(dialect=dialect)
    script = [(statement, read_statement(statement)) for statement in split_script(ddl)]
    # Enum types first, so columns can use types declared later in the script.
    for _, read in script:
        if isinstance(read, CreateEnum):
            parsed.enums[read.name.identity] = list(read.labels)
        elif isinstance(read, AlterEnum) and read.name.identity in parsed.enums:
            _alter_enum(parsed.enums[read.name.identity], read)
    created = {read.name.identity for _, read in script if isinstance(read, CreateTable)}
    # pg_dump creates a partition as a table and then attaches it. Queries read its rows through
    # the partitioned table, so it is left out like CREATE TABLE ... PARTITION OF.
    partitions = {
        partition.identity
        for _, read in script
        if isinstance(read, AlterTable) and read.name.identity in created
        for partition in read.partitions
    }
    for statement, read in script:
        if isinstance(read, CreateTable | AlterTable) and read.name.identity in partitions:
            _ignore(statement, parsed)
        elif isinstance(read, CreateTable):
            _create_table(read, parsed)
        elif isinstance(read, AlterTable):
            _alter_table(read, statement, parsed)
        elif isinstance(read, SetSearchPath):
            # Not evaluated: unqualified tables and types are read as schema public.
            parsed.warn(
                "ignored_statement",
                "Ignored SET search_path: names without a schema are read as "
                "schema public. Qualify them (as pg_dump does) if they live elsewhere.",
            )
        elif read is None or read.name.identity not in parsed.enums:
            _ignore(statement, parsed)
    return parsed


def _alter_enum(labels: list[str], change: AlterEnum) -> None:
    index = labels.index(change.other) if change.other in labels else len(labels)
    if change.place == "instead of":
        labels[index : index + 1] = [change.label]
    elif change.label not in labels:  # else ADD VALUE IF NOT EXISTS
        labels.insert(index + (change.place == "after"), change.label)


def _ignore(statement: list[Token], parsed: _Parsed) -> None:
    first = statement[0]
    if first.text.upper() not in COMMANDS | {"("}:
        raise SqlSyntaxError(f"'{first.text}' does not start a PostgreSQL command.", first.line)
    parsed.warn("ignored_statement", f"Ignored statement: {_snippet(written(statement))}")


def _snippet(text: str) -> str:
    line = " ".join(text.split())
    return line if len(line) <= 80 else line[:77] + "..."


def _create_table(read: CreateTable, parsed: _Parsed) -> None:
    name = read.name.name
    previous = parsed.tables.get(name.lower())
    if previous is not None:
        if previous.name.identity != read.name.identity:
            raise DdlParseError(
                f"Tables '{previous.name}' and '{read.name}' collapse to the same Context name. "
                "Import them into separate Contexts."
            )
        parsed.warn("duplicate_table", f"Table '{name}' is defined more than once; kept the first.")
        return
    fields = sum(len(table.fields) for table in parsed.tables.values())
    check_field_count(len(parsed.tables) + 1, fields + len(read.columns))
    _drop_schema(read.name, parsed)
    table = _Table(read.name)
    for parent in read.parents:
        if (source := _source(parent, "inherits", name, parsed)) is not None:
            _copy_columns(source, table, parsed)
            _limit(table.lists, source.lists, parsed)
    inherited = set(table.fields)
    constraints: list[Constraint] = list(read.constraints)
    for column in read.columns:
        if isinstance(column, Column):
            _add_column(column, table, inherited, parsed)
        elif (source := _source(column.table, "copies", name, parsed)) is not None:
            constraints += _copy_like(source, column, table, parsed)
    for constraint in constraints:
        _add_constraint(constraint, table, parsed)
    _report_unknown(f"CREATE TABLE '{name}'", read.unknown, parsed)
    parsed.tables[name.lower()] = table


def _report_unknown(place: str, clauses: list[str], parsed: _Parsed) -> None:
    if clauses:
        parsed.warn("ignored_clause", f"Ignored in {place}: {_snippet('; '.join(clauses))}")


def _source(name: QualifiedName, verb: str, table: str, parsed: _Parsed) -> _Table | None:
    """The table whose columns another one takes over with INHERITS or LIKE."""
    source = parsed.tables.get(name.name.lower())
    if source is not None and source.name.identity == name.identity:
        return source
    parsed.warn(
        "missing_source_table",
        f"Table '{table}' {verb} the columns of '{name}', which is not created before it in the "
        "DDL. They were not imported.",
    )
    return None


def _copy_columns(source: _Table, table: _Table, parsed: _Parsed) -> None:
    """Names, types and NOT NULL. A column found twice (two parents) is one column."""
    parsed.budget.consume(len(source.fields))
    for key, field_ in source.fields.items():
        copy = ContextField(name=field_.name, type=field_.type, nullable=field_.nullable)
        kept = table.fields.setdefault(key, copy)
        kept.nullable = kept.nullable and copy.nullable


def _copy_like(source: _Table, like: Like, table: _Table, parsed: _Parsed) -> list[Constraint]:
    _copy_columns(source, table, parsed)
    if like.includes("CONSTRAINTS"):
        _limit(table.lists, source.lists, parsed)
        _limit(table.own_lists, source.own_lists, parsed)
    key = [f.name for f in source.fields.values() if f.primary_key]
    return [PrimaryKey(key)] if key and like.includes("INDEXES") else []


def _add_column(column: Column, table: _Table, inherited: set[str], parsed: _Parsed) -> None:
    key = column.name.lower()
    if key in inherited:  # PostgreSQL merges it with the parent's column
        inherited.discard(key)
        table.fields[key].nullable = table.fields[key].nullable and column.nullable
        return
    if key in table.fields:
        parsed.warn(
            "duplicate_column",
            f"Column '{table.name.name}.{column.name}' is defined more than once; kept the first.",
        )
        return
    type_ = str(column.type)
    table.fields[key] = ContextField(
        name=column.name,
        type=_SERIAL.get(type_, type_),
        nullable=column.nullable and type_ not in _SERIAL,
    )


def _add_constraint(constraint: Constraint, table: _Table, parsed: _Parsed) -> None:
    if isinstance(constraint, PrimaryKey):
        _set_primary_key(table.fields, table.name.name, constraint.columns, parsed)
    elif isinstance(constraint, ForeignKey):
        _add_foreign_key(table.name, constraint, parsed)
    elif isinstance(constraint, Check):
        _add_check(constraint, table, parsed)
    elif isinstance(constraint, NotNull) and constraint.column.lower() in table.fields:
        table.fields[constraint.column.lower()].nullable = False


def _add_check(check: Check, table: _Table, parsed: _Parsed) -> None:
    parsed.budget.consume(10 + len(check.condition) // 10)
    try:
        found = value_lists(check.condition, parsed.dialect, parsed.enums)
    except SqlError:
        parsed.warn(
            "unsupported_check",
            f"A CHECK on '{table.name.name}' could not be read: {_snippet(check.condition)}",
        )
        return
    lists = {
        column.lower(): limit if check.enforced else ValueList(None, True)
        for column, limit in found.items()
        if column.lower() in table.fields and table.fields[column.lower()].name == column
    }
    _limit(table.lists if check.inherited else table.own_lists, lists, parsed)


def _limit(lists: dict[str, ValueList], others: Mapping[str, ValueList], parsed: _Parsed) -> None:
    """All conditions on a field hold at once."""
    for key, limit in others.items():
        parsed.budget.consume(1 + len(limit.values or []) // 10)
        lists[key] = lists[key].and_(limit) if key in lists else limit


def _set_primary_key(
    fields: Mapping[str, ContextField], table: str, columns: list[str], parsed: _Parsed
) -> None:
    for column in columns:
        if (field_ := fields.get(column.lower())) is None:
            parsed.warn(
                "unsupported_alter",
                f"Ignored PRIMARY KEY column '{table}.{column}': no such column.",
            )
            continue
        field_.primary_key = True
        field_.nullable = False


def _add_foreign_key(table: QualifiedName, key: ForeignKey, parsed: _Parsed) -> None:
    if len(key.columns) != 1 or len(key.ref_columns) > 1:
        parsed.warn(
            "unsupported_composite_foreign_key",
            f"Skipped composite foreign key on '{table.name}' ({', '.join(key.columns)}); "
            "v0.1 relations are single-field.",
        )
        return
    parsed.foreign_keys.append(
        PendingForeignKey(
            table=str(table),
            column=key.columns[0],
            ref_table=str(key.table),
            ref_column=key.ref_columns[0] if key.ref_columns else None,
        )
    )


def _alter_table(read: AlterTable, statement: list[Token], parsed: _Parsed) -> None:
    for constraint in read.added:
        if isinstance(constraint, ForeignKey):
            _add_foreign_key(read.name, constraint, parsed)
        elif not constraint.columns:
            parsed.warn(
                "unsupported_alter",
                f"Ignored PRIMARY KEY on '{read.name}': USING INDEX does not name its columns.",
            )
        elif (table := parsed.tables.get(read.name.name.lower())) is None:
            parsed.other_keys.append((read.name, constraint.columns))
        elif (other := _other_table(read.name, parsed)) is not None:
            parsed.warn("schema_mismatch", f"Ignored PRIMARY KEY on '{read.name}': {other}")
        else:
            _set_primary_key(table.fields, read.name.name, constraint.columns, parsed)
    _report_unknown(f"ALTER TABLE '{read.name}'", read.unknown, parsed)
    if not read.ignored:
        return
    only = "only FOREIGN KEY and PRIMARY KEY are imported."
    on = f"ALTER TABLE on '{read.name.name}'"
    if read.added:
        count = f"{read.ignored} of {read.ignored + len(read.added)} changes"
        parsed.warn("unsupported_alter", f"Ignored {count} in {on}: {only}")
    elif read.changes_columns:
        parsed.warn("unsupported_alter", f"Ignored {on}: {only}")
    else:
        _ignore(statement, parsed)


def _drop_schema(name: QualifiedName, parsed: _Parsed) -> None:
    """Says once per table that the Context name leaves out its schema."""
    if name.schema is not None and name not in parsed.unqualified:
        parsed.unqualified.add(name)
        parsed.warn(
            "schema_qualifier_removed",
            f"Schema qualifier removed: '{name}' → '{name.name}'.",
        )


def _resource(table: _Table, parsed: _Parsed) -> Resource:
    """A field's allowed values are what its enum type and its CHECKs have in common."""
    lists: dict[str, ValueList] = {}
    for key, field_ in table.fields.items():
        if (identity := user_type_identity(field_.type)) in parsed.enums:
            assert identity is not None
            _limit(lists, {key: ValueList(list(parsed.enums[identity]))}, parsed)
    _limit(lists, table.lists, parsed)
    _limit(lists, table.own_lists, parsed)
    for key, limit in lists.items():
        ref = f"{table.name.name}.{table.fields[key].name}"
        if limit.unreadable:
            parsed.warn(
                "unsupported_check",
                f"CHECK on '{ref}' lists values that are not plain literals or not enforced; "
                "they were not imported. Add them to the Context if they matter.",
            )
        if limit.values == []:
            parsed.warn(
                "conflicting_check",
                f"CHECK constraints on '{ref}' allow no common value; "
                "allowed_values were not imported.",
            )
        table.fields[key].allowed_values = limit.values or []
    return Resource(name=table.name.name, fields=list(table.fields.values()))


# tables -> Context ------------------------------------------------------------------------


def _merge_resources(
    existing: list[Resource], imported: list[Resource], parsed: _Parsed
) -> list[Resource]:
    """Same-name resources/fields (case-insensitive) keep their description; the DDL wins for
    the stored name, type, primary_key and nullable, and for allowed_values when it declares
    them (ENUM/CHECK). Existing items absent from the DDL are kept with a warning."""
    imported_by_name = {r.name.lower(): r for r in imported}
    merged: list[Resource] = []

    for old in existing:
        new = imported_by_name.pop(old.name.lower(), None)
        if new is None:
            parsed.warn(
                "resource_preserved", f"Resource '{old.name}' is not in the DDL; kept as is."
            )
            merged.append(old)
            continue

        new_fields = {f.name.lower(): f for f in new.fields}
        # DDL without any primary key says nothing about it: keep the keys set by hand.
        declares_key = any(f.primary_key for f in new.fields)
        fields: list[ContextField] = []
        for old_field in old.fields:
            new_field = new_fields.pop(old_field.name.lower(), None)
            if new_field is None:
                parsed.warn(
                    "field_preserved",
                    f"Field '{old.name}.{old_field.name}' is not in the DDL; kept.",
                )
                # A key declared by the DDL replaces a hand-set one here too.
                if declares_key and old_field.primary_key:
                    old_field = old_field.model_copy(update={"primary_key": False})
                fields.append(old_field)
            else:
                primary_key = new_field.primary_key if declares_key else old_field.primary_key
                fields.append(
                    old_field.model_copy(
                        update={
                            "name": new_field.name,
                            "type": new_field.type,
                            "primary_key": primary_key,
                            "nullable": new_field.nullable and not primary_key,
                            "allowed_values": new_field.allowed_values or old_field.allowed_values,
                        }
                    )
                )
        fields.extend(new_fields.values())
        merged.append(old.model_copy(update={"name": new.name, "fields": fields}))

    merged.extend(imported_by_name.values())
    return merged


def _replace_primary_key(
    draft: ContextDefinition, resource: Resource, columns: list[str], parsed: _Parsed
) -> None:
    """ADD PRIMARY KEY for a table already in the Context: the listed columns become its key."""
    # A copy: merged resources absent from the DDL are the caller's objects.
    copy = resource.model_copy(deep=True)
    for field_ in copy.fields:
        field_.primary_key = False
    _set_primary_key({f.name.lower(): f for f in copy.fields}, copy.name, columns, parsed)
    draft.resources[draft.resources.index(resource)] = copy


_AMBIGUOUS = (
    "the DDL names tables of several schemas this way without creating them, and a Context does "
    "not record schemas."
)


def _ambiguous_names(names: Iterable[QualifiedName], parsed: _Parsed) -> set[str]:
    """Lower-cased names the DDL uses for several tables, none of which it creates."""
    tables = defaultdict(set)
    for name in names:
        if name.name.lower() not in parsed.tables:
            tables[name.name.lower()].add(name.identity)
    return {name for name, identities in tables.items() if len(identities) > 1}


def _other_table(name: QualifiedName, parsed: _Parsed) -> str | None:
    """Why a name is not the table the Context has under it, or None if it may be."""
    table = parsed.tables.get(name.name.lower())
    if table is None or table.name.identity == name.identity:
        return None
    return f"in this Context, '{table.name.name}' is '{'.'.join(table.name.identity)}'."


def _add_relations(
    draft: ContextDefinition,
    foreign_keys: list[PendingForeignKey],
    ambiguous: set[str],
    parsed: _Parsed,
) -> list[PendingForeignKey]:
    """Adds a relation for each foreign key; returns those a later import may still resolve."""
    known = {(r.from_.lower(), r.to.lower()) for r in draft.relations}
    pending: list[PendingForeignKey] = []
    for fk in foreign_keys:
        table, ref_table = QualifiedName.parse(fk.table), QualifiedName.parse(fk.ref_table)
        skipped = f"Skipped foreign key '{fk.table}.{fk.column}' → '{fk.ref_table}"
        if other := _other_table(table, parsed) or _other_table(ref_table, parsed):
            parsed.warn("schema_mismatch", f"{skipped}': {other}")
            continue
        ref_column = fk.ref_column
        if {table.name.lower(), ref_table.name.lower()} & ambiguous:
            reason: str | None = f"{skipped}': {_AMBIGUOUS}"
        elif ref_column is None and (ref_column := _single_key(draft, ref_table.name)) is None:
            reason = f"{skipped}': cannot determine a single referenced primary key."
        elif not draft.has_field(f"{table.name}.{fk.column}") or not draft.has_field(
            f"{ref_table.name}.{ref_column}"
        ):
            reason = f"{skipped}.{ref_column}': endpoint is not in the context."
        else:
            reason = None
        if reason is not None:
            parsed.warn("pending_foreign_key", reason)
            if fk not in pending:
                pending.append(fk)
            continue
        _drop_schema(table, parsed)
        _drop_schema(ref_table, parsed)
        relation = Relation(from_=f"{table.name}.{fk.column}", to=f"{ref_table.name}.{ref_column}")
        key = (relation.from_.lower(), relation.to.lower())
        if key not in known:
            known.add(key)
            draft.relations.append(relation)
    return pending


def _single_key(definition: ContextDefinition, table: str) -> str | None:
    resource = definition.find_resource(table)
    keys = [f.name for f in resource.fields if f.primary_key] if resource else []
    return keys[0] if len(keys) == 1 else None


def _make_savable(draft: ContextDefinition, parsed: _Parsed) -> None:
    """Drops what the import made invalid, with a reason. What is left (a Rule or metric that
    needs the user's decision) is reported, because saving the preview would fail on it."""
    for resource in draft.resources:
        for field_ in resource.fields:
            if field_.allowed_values and (issues := allowed_value_issues(resource, field_)):
                parsed.warn(
                    "allowed_values_rejected",
                    f"allowed_values of '{resource.name}.{field_.name}' were not imported: "
                    f"{issues[0].message}",
                )
                field_.allowed_values = []
            _reconcile_value_hints(resource, field_, parsed)
    for issue in definition_issues(draft):
        if issue.code == "invalid_metric_contract":
            parsed.warn("metric_invalid", f"Metric {issue.ref}: {issue.message}")
        elif issue.code == "invalid_rule_condition":
            parsed.warn(
                "rule_condition_invalid",
                f"Rule condition {issue.ref}: {issue.message} Fix or remove the "
                "condition before saving.",
                issue.ref,
            )
        else:
            parsed.warnings.append(issue)


def _reconcile_value_hints(resource: Resource, field_: ContextField, parsed: _Parsed) -> None:
    """Keeps known values and aliases consistent with the merged type and allowed values: a
    complete DDL list supersedes known values, a non-text type drops both, and aliases that no
    longer fit the stored values are removed."""
    ref = f"{resource.name}.{field_.name}"
    if not field_.known_values and not field_.value_aliases:
        return
    if field_type(field_) not in (None, "string"):
        field_.known_values, field_.value_aliases = [], {}
        parsed.warn(
            "value_hints_dropped",
            f"Known values and aliases of '{ref}' were removed: it is not text.",
        )
        return
    if field_.allowed_values and field_.known_values:
        field_.known_values = []
        parsed.warn(
            "value_hints_dropped",
            f"Known values of '{ref}' were replaced by its DDL allowed values.",
        )
    if misfits := sorted({alias for aliases in misfit_aliases(field_) for alias in aliases}):
        field_.value_aliases = {
            alias: value for alias, value in field_.value_aliases.items() if alias not in misfits
        }
        parsed.warn(
            "value_hints_dropped",
            f"Aliases of '{ref}' that no longer fit its stored values were removed: "
            + ", ".join(misfits),
        )
