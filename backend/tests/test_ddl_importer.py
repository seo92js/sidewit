from pathlib import Path

import pytest

from sidewit.ddl.importer import DdlParseError, import_ddl
from sidewit.domain.context import ContextDefinition, definition_issues

DDL = """
CREATE TABLE public.customers (
  id bigint PRIMARY KEY,
  region text NOT NULL,
  email varchar(255) NULL
);

CREATE TABLE orders (
  id bigserial,
  customer_id bigint NOT NULL REFERENCES customers(id),
  amount numeric(12,2),
  status text NOT NULL,
  created_at timestamptz DEFAULT now(),
  PRIMARY KEY (id)
);

CREATE TABLE payments (
  id bigint,
  order_id bigint,
  CONSTRAINT payments_pk PRIMARY KEY (id),
  CONSTRAINT payments_order_fk FOREIGN KEY (order_id) REFERENCES orders
);

CREATE INDEX orders_created_at_idx ON orders (created_at);
"""


def run(ddl: str, existing: ContextDefinition | None = None, mode: str = "merge"):
    return import_ddl(existing or ContextDefinition(), ddl, "postgresql", mode)  # type: ignore[arg-type]


def field(definition: ContextDefinition, ref: str):
    resource_name, _, field_name = ref.partition(".")
    resource = definition.find_resource(resource_name)
    assert resource is not None
    return next(f for f in resource.fields if f.name == field_name)


def relations(definition: ContextDefinition) -> list[tuple[str, str]]:
    return [(r.from_, r.to) for r in definition.relations]


def columns(definition: ContextDefinition, table: str) -> list[tuple[str, str]]:
    resource = definition.find_resource(table)
    assert resource is not None
    return [(f.name, f.type) for f in resource.fields]


def codes(result) -> list[str]:
    return [w.code for w in result.warning_details]


def test_parses_resources_fields_and_types():
    result = run(DDL)
    d = result.definition
    assert [r.name for r in d.resources] == ["customers", "orders", "payments"]
    assert [f.name for f in d.find_resource("orders").fields] == [
        "id",
        "customer_id",
        "amount",
        "status",
        "created_at",
    ]
    assert field(d, "orders.amount").type == "decimal(12, 2)"
    assert field(d, "orders.created_at").type == "timestamptz"
    assert definition_issues(d) == []


def test_primary_keys_inline_table_level_and_named_constraint():
    d = run(DDL).definition
    for ref in ("customers.id", "orders.id", "payments.id"):
        f = field(d, ref)
        assert f.primary_key and not f.nullable, ref
    assert not field(d, "orders.customer_id").primary_key


def test_nullability():
    d = run(DDL).definition
    assert field(d, "customers.region").nullable is False
    assert field(d, "customers.email").nullable is True
    assert field(d, "orders.amount").nullable is True


def test_foreign_keys_inline_and_constraint_referencing_primary_key():
    d = run(DDL).definition
    assert relations(d) == [
        ("orders.customer_id", "customers.id"),
        ("payments.order_id", "orders.id"),
    ]


def test_alter_table_foreign_key():
    ddl = """
    CREATE TABLE a (id int PRIMARY KEY);
    CREATE TABLE b (id int PRIMARY KEY, a_id int);
    ALTER TABLE ONLY public.b ADD CONSTRAINT b_a_fk FOREIGN KEY (a_id) REFERENCES public.a(id);
    """
    assert relations(run(ddl).definition) == [("b.a_id", "a.id")]


def test_warnings_for_schema_qualifier_and_ignored_statements():
    warnings = [w.message for w in run(DDL).warning_details]
    assert "Schema qualifier removed: 'public.customers' → 'customers'." in warnings
    assert any(w.startswith("Ignored statement: CREATE INDEX") for w in warnings)


def test_schema_qualifier_warning_is_deduplicated_without_rescanning_warnings(monkeypatch):
    from dataclasses import dataclass
    from dataclasses import field as dataclass_field

    from sidewit.ddl import importer

    scans = []

    class ScanCountingList(list):
        def __iter__(self):
            scans.append(len(self))
            return super().__iter__()

    @dataclass
    class CountingParsed(importer._Parsed):
        warnings: list = dataclass_field(default_factory=ScanCountingList)

    monkeypatch.setattr(importer, "_Parsed", CountingParsed)
    # pg_dump repeats the schema in every statement: one warning per table, while ignored
    # statements keep the warning list growing.
    tables = 40
    ddl = "\n".join(
        f"CREATE TABLE public.t{i} (id int PRIMARY KEY, prev_id int);\n"
        f"ALTER TABLE public.t{i} OWNER TO app;\n"
        + (
            f"ALTER TABLE ONLY public.t{i} ADD CONSTRAINT t{i}_fk "
            f"FOREIGN KEY (prev_id) REFERENCES public.t{i - 1}(id);"
            if i
            else ""
        )
        for i in range(tables)
    )
    messages = [w.message for w in run(ddl).warning_details]
    qualifier = [m for m in messages if m.startswith("Schema qualifier removed")]
    assert sorted(qualifier) == sorted(
        f"Schema qualifier removed: 'public.t{i}' → 't{i}'." for i in range(tables)
    )
    assert len(messages) > tables
    assert len(scans) < tables


def test_foreign_key_to_table_outside_ddl_is_skipped_with_warning():
    result = run("CREATE TABLE orders (id int, user_id int REFERENCES users(id));")
    assert result.definition.relations == []
    assert any(
        "orders.user_id" in w and "not in the context" in w
        for w in [w.message for w in result.warning_details]
    )


def test_composite_foreign_key_is_skipped():
    ddl = """
    CREATE TABLE a (x int, y int, PRIMARY KEY (x, y));
    CREATE TABLE b (x int, y int, FOREIGN KEY (x, y) REFERENCES a (x, y));
    """
    result = run(ddl)
    assert result.definition.relations == []
    assert any("composite foreign key" in w for w in [w.message for w in result.warning_details])


def test_duplicate_table_and_column_keep_first():
    ddl = "CREATE TABLE t (id int, id text); CREATE TABLE T (other int);"
    result = run(ddl)
    resource = result.definition.find_resource("t")
    assert [(f.name, f.type) for f in resource.fields] == [("id", "int")]
    assert len(result.definition.resources) == 1
    assert len([w.message for w in result.warning_details]) == 2


@pytest.mark.parametrize(
    ("ddl", "message"),
    [
        ("CREATE TABLE (", "Line 1: expected a table name, found '('."),
        ("CREATE TABLE t (id int\n", "Line 1: this parenthesis is not closed."),
        ("CREATE TABLE t (\n  id int,\n);", "Line 2: nothing between two commas or after the "),
        ("CREATE TABLE t (id int,, x int);", "Line 1: nothing between two commas or after the "),
        ("CREATE TABLE t (\n  id\n);", "Line 2: expected a type, found the end."),
        ("CREATE TABLE t (id NOT NULL);", "Line 1: expected a type, found 'NOT'."),
        ("CREATE TABLE t (\n order int);", "Line 2: expected a column name (a keyword needs doub"),
        ("CREATE TABLE user (id int);", "Line 1: expected a table name (a keyword needs double q"),
        ("CREATE TABLE t (id int, CONSTRAINT x);", "Line 1: expected a constraint, found the end."),
        ("CREATE TABLE t (id int, FOREIGN KEY (id));", "Line 1: expected REFERENCES, found the en"),
        ("CREATE TABLE t (id int, PRIMARY KEY (id id));", "Line 1: expected a comma or ), found '"),
        ("CREATE TYPE m AS ENUM ('a', b);", "Line 1: expected a string, found 'b'."),
        ("CREATE TYPE m AS ENUM ('a'\n 'b' 'c');", "Line 2: expected a comma or ), found 'c'."),
        ("CREATE TYPE m AS ENUM (E'a');", "Line 1: expected a string without a prefix such as E'"),
        ("ALTER TYPE m RENAME VALUE 'a' 'b';", "Line 1: expected TO, found 'b'."),
        ("CREATE TABLE s. (id int);", "Line 1: expected a table name, found '('."),
        ("CREATE TABLE t (id int, PRIMARY KEY id);", "Line 1: expected (, found 'id'."),
        ("CREATE TYPE m AS ENUM ('a')\n x;", "Line 2: expected the end of the statement, found '"),
        ("ALTER TYPE m ADD VALUE 'a' FIRST;", "Line 1: expected the end of the statement, found '"),
        ("CREATE TABLE t (a int) INHERITS (b c);", "Line 1: expected a comma or ), found 'c'."),
        ("CREATE TABLE t (\n a varchar(max));", "Line 2: expected a whole number, found 'max'."),
        ("CREATE TABLE t (a int[3);", "Line 1: expected ], found the end."),
        ("CREATE TABLE t (a numeric(p + 1));", "Line 1: the parentheses after a type hold only c"),
        ("SELECT 1;\n\nCRAETE TABLE t (id int);", "Line 3: 'CRAETE' does not start a PostgreSQL "),
    ],
)
def test_syntax_errors_name_the_line(ddl, message):
    with pytest.raises(DdlParseError) as error:
        run(ddl)
    assert str(error.value).startswith(message)
    assert "\x1b" not in str(error.value)


EXISTING = ContextDefinition.model_validate(
    {
        "resources": [
            {
                "name": "orders",
                "description": "주문",
                "fields": [
                    {"name": "id", "type": "int"},
                    {
                        "name": "amount",
                        "type": "int",
                        "description": "실제 결제 금액",
                        "allowed_values": [100],
                    },
                    {"name": "legacy", "type": "text"},
                ],
            },
            {"name": "audit_log", "fields": [{"name": "id", "type": "int"}]},
        ],
        "relations": [],
        "rules": [{"id": "rule_1", "text": "취소 주문은 매출에서 제외한다."}],
    }
)


def test_merge_keeps_descriptions_and_updates_types():
    d = run(DDL, EXISTING, "merge").definition
    amount = field(d, "orders.amount")
    assert amount.description == "실제 결제 금액"
    assert amount.allowed_values == [100]
    assert amount.type == "decimal(12, 2)"
    assert d.find_resource("orders").description == "주문"
    assert field(d, "orders.id").primary_key is True


def test_merge_keeps_items_missing_from_ddl_with_warnings():
    result = run(DDL, EXISTING, "merge")
    d = result.definition
    assert [r.name for r in d.resources] == ["orders", "audit_log", "customers", "payments"]
    assert field(d, "orders.legacy").type == "text"
    assert "Field 'orders.legacy' is not in the DDL; kept." in [
        w.message for w in result.warning_details
    ]
    assert "Resource 'audit_log' is not in the DDL; kept as is." in [
        w.message for w in result.warning_details
    ]
    assert d.rules == EXISTING.rules
    assert definition_issues(d) == []


def test_merge_does_not_duplicate_existing_relation():
    existing = run(DDL).definition
    d = run(DDL, existing, "merge").definition
    assert len(d.relations) == 2


def test_replace_discards_existing_schema_but_keeps_rules():
    d = run(DDL, EXISTING, "replace").definition
    assert [r.name for r in d.resources] == ["customers", "orders", "payments"]
    assert field(d, "orders.amount").description is None
    assert d.rules == EXISTING.rules


def test_qualified_table_collision_is_not_silently_merged():
    with pytest.raises(DdlParseError, match="collapse to the same Context name"):
        run("CREATE TABLE sales.items (id int); CREATE TABLE archive.items (id int);")


def test_schema_names_fold_like_postgres_identifiers():
    # Unquoted schema names are case-folded: Public and public are the same schema.
    ddl = (
        "CREATE TABLE Public.orders (id int);\n"
        "ALTER TABLE ONLY public.orders ADD CONSTRAINT orders_pk PRIMARY KEY (id);\n"
        "CREATE TABLE PUBLIC.items (order_id int REFERENCES public.orders(id));"
    )
    result = run(ddl)
    assert field(result.definition, "orders.id").primary_key
    assert relations(result.definition) == [("items.order_id", "orders.id")]
    assert "Schema qualifier removed: 'public.orders' → 'orders'." in [
        w.message for w in result.warning_details
    ]
    # A quoted name keeps its case, so "Public" is another schema.
    with pytest.raises(DdlParseError, match="'Public.orders' and 'public.orders' collapse"):
        run('CREATE TABLE "Public".orders (id int); CREATE TABLE public.orders (id int);')


@pytest.mark.parametrize(
    "ddl",
    [
        "CREATE TABLE s1.orders (id int); CREATE TABLE orders (id int);",
        "CREATE TABLE orders (id int); CREATE TABLE s1.orders (id int);",
        "CREATE TABLE public.orders (id int); CREATE TABLE s1.Orders (id int);",
    ],
)
def test_tables_of_different_schemas_collapsing_to_one_name_are_rejected(ddl):
    with pytest.raises(DdlParseError, match="collapse to the same Context name"):
        run(ddl)


def test_unqualified_tables_are_in_public():
    # Without a schema a table is created in public (the default search_path): the same table.
    result = run("CREATE TABLE public.orders (id int); CREATE TABLE orders (id int, x int);")
    assert [f.name for f in result.definition.find_resource("orders").fields] == ["id"]
    assert "duplicate_table" in [w.code for w in result.warning_details]


RULED = ContextDefinition.model_validate(
    {
        "resources": [
            {
                "name": "orders",
                "fields": [
                    {"name": "id", "type": "int"},
                    {"name": "status", "type": "text"},
                    {"name": "paid", "type": "boolean"},
                ],
            }
        ],
        "rules": [
            {
                "id": "active",
                "text": "Active orders only",
                "condition": {"field": "orders.status", "op": "=", "value": "ACTIVE"},
            },
            {
                "id": "paid",
                "text": "Paid orders only",
                "condition": {"field": "orders.paid", "op": "=", "value": True},
            },
            {"id": "prose", "text": "No condition"},
        ],
    }
)


def rule_warnings(result):
    return {w.ref: w.message for w in result.warning_details if w.code == "rule_condition_invalid"}


def test_rule_conditions_broken_by_the_import_are_warned():
    removed = run("CREATE TABLE orders (id int, paid int);", RULED, "replace")
    warnings = rule_warnings(removed)
    assert set(warnings) == {"rules.active.condition", "rules.paid.condition"}
    assert "'orders.status' does not exist" in warnings["rules.active.condition"]
    assert "field type" in warnings["rules.paid.condition"]
    assert definition_issues(removed.definition)  # saving would fail until fixed

    narrowed = run(
        "CREATE TABLE orders (id int, status text CHECK (status IN ('A', 'B')), paid boolean);",
        RULED,
    )
    assert set(rule_warnings(narrowed)) == {"rules.active.condition"}
    assert (
        "not one of the field's allowed values" in rule_warnings(narrowed)["rules.active.condition"]
    )


def test_rule_conditions_that_still_hold_are_not_warned():
    kept = run("CREATE TABLE orders (id int, status text, paid boolean);", RULED)
    assert rule_warnings(kept) == {}
    # Merge keeps fields the DDL omits, so their conditions still hold.
    assert rule_warnings(run("CREATE TABLE orders (id int);", RULED)) == {}


def test_pending_implicit_primary_key_resolves_on_later_import():
    first = run("CREATE TABLE orders (user_id int REFERENCES users)")
    assert len(first.pending_foreign_keys) == 1
    second = import_ddl(
        first.definition,
        "CREATE TABLE users (id int PRIMARY KEY)",
        "postgresql",
        "merge",
        first.pending_foreign_keys,
    )
    assert not second.pending_foreign_keys
    assert relations(second.definition) == [("orders.user_id", "users.id")]


def test_warning_codes_preserve_legacy_messages():
    existing = run("CREATE TABLE kept (id int)").definition
    result = run(
        "CREATE TABLE child (id int REFERENCES missing(id)); CREATE INDEX idx ON child(id)",
        existing,
    )
    assert {w.code for w in result.warning_details} == {
        "ignored_statement",
        "resource_preserved",
        "pending_foreign_key",
    }


PG_DUMP = """
CREATE TABLE public.customers (id bigint NOT NULL, region text);
CREATE TABLE public.orders (id bigint NOT NULL, customer_id bigint, code text);
ALTER TABLE ONLY public.customers ALTER COLUMN id SET DEFAULT nextval('s'::regclass);
ALTER TABLE ONLY public.customers ADD CONSTRAINT customers_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.orders ADD CONSTRAINT orders_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.orders
    ADD CONSTRAINT orders_customer_fk FOREIGN KEY (customer_id) REFERENCES public.customers(id);
"""


def test_pg_dump_primary_keys_from_alter_table_are_imported():
    result = run(PG_DUMP)
    assert field(result.definition, "customers.id").primary_key
    assert field(result.definition, "orders.id").primary_key
    assert not field(result.definition, "orders.code").primary_key
    assert [(r.from_, r.to) for r in result.definition.relations] == [
        ("orders.customer_id", "customers.id")
    ]
    alters = [w.message for w in result.warning_details if w.code == "unsupported_alter"]
    assert alters == [
        "Ignored ALTER TABLE on 'customers': only FOREIGN KEY and PRIMARY KEY are imported."
    ]


def test_a_foreign_key_to_a_primary_key_added_later_resolves():
    ddl = """
    CREATE TABLE a (id bigint);
    CREATE TABLE b (a_id bigint REFERENCES a);
    ALTER TABLE a ADD PRIMARY KEY (id);
    """
    result = run(ddl)
    assert [(r.from_, r.to) for r in result.definition.relations] == [("b.a_id", "a.id")]
    assert result.pending_foreign_keys == []


def test_alter_table_primary_keys_on_unknown_tables_or_columns_are_reported():
    result = run(
        "CREATE TABLE a (id bigint); ALTER TABLE a ADD PRIMARY KEY (nope);"
        "ALTER TABLE z ADD PRIMARY KEY (id);"
    )
    messages = [w.message for w in result.warning_details if w.code == "unsupported_alter"]
    assert messages == [
        "Ignored PRIMARY KEY column 'a.nope': no such column.",
        "Ignored PRIMARY KEY on 'z': the table is not in the DDL or the Context.",
    ]


def test_other_changes_mixed_into_an_alter_table_are_reported():
    ddl = (
        "CREATE TABLE a (id bigint PRIMARY KEY); CREATE TABLE b (id bigint, a_id bigint);"
        "ALTER TABLE b ADD COLUMN extra int, ADD CONSTRAINT f FOREIGN KEY (a_id) REFERENCES a(id);"
    )
    result = run(ddl)
    assert [w.message for w in result.warning_details if w.code == "unsupported_alter"] == [
        "Ignored 1 of 2 changes in ALTER TABLE on 'b': only FOREIGN KEY and PRIMARY KEY are "
        "imported."
    ]


def test_merge_keeps_hand_set_primary_keys_when_the_ddl_declares_none():
    existing = run("CREATE TABLE v (id bigint, name text);").definition
    field(existing, "v.id").primary_key = True
    field(existing, "v.id").nullable = False
    merged = run("CREATE TABLE v (id bigint, name text NOT NULL);", existing).definition
    assert field(merged, "v.id").primary_key and not field(merged, "v.id").nullable
    assert not field(merged, "v.name").nullable
    # A DDL that declares a key replaces the hand-set one.
    redeclared = run("CREATE TABLE v (id bigint, name text PRIMARY KEY);", existing).definition
    assert not field(redeclared, "v.id").primary_key
    assert field(redeclared, "v.name").primary_key


def test_post_data_sections_add_keys_and_relations_to_existing_tables():
    # pg_dump --section=pre-data, then --section=post-data in a second import.
    existing = run("CREATE TABLE a (id bigint, code text); CREATE TABLE b (a_id bigint);")
    before = existing.definition.model_dump()
    result = run(
        "ALTER TABLE ONLY public.a ADD CONSTRAINT a_pkey PRIMARY KEY (id);"
        "ALTER TABLE ONLY public.b ADD CONSTRAINT b_a_fk FOREIGN KEY (a_id) REFERENCES public.a;",
        existing.definition,
    )
    assert field(result.definition, "a.id").primary_key
    assert not field(result.definition, "a.id").nullable
    assert not field(result.definition, "a.code").primary_key
    assert [(r.from_, r.to) for r in result.definition.relations] == [("b.a_id", "a.id")]
    assert existing.definition.model_dump() == before  # the base definition is not modified
    replaced = run("ALTER TABLE a ADD PRIMARY KEY (id);", existing.definition, mode="replace")
    assert [w.code for w in replaced.warning_details] == ["unsupported_alter"]


def test_a_declared_key_replaces_hand_set_keys_on_fields_the_ddl_omits():
    existing = run("CREATE TABLE v (legacy bigint, id bigint);").definition
    field(existing, "v.legacy").primary_key = True
    merged = run("CREATE TABLE v (id bigint PRIMARY KEY);", existing).definition
    assert field(merged, "v.id").primary_key
    assert not field(merged, "v.legacy").primary_key


@pytest.mark.parametrize(
    "statement",
    ["SET search_path = app, public;", "SET search_path TO app;", "SET LOCAL search_path TO app;"],
)
def test_search_path_is_reported_as_not_evaluated(statement):
    result = run(statement + " CREATE TABLE a (id bigint);")
    assert [w.message for w in result.warning_details] == [
        "Ignored SET search_path: names without a schema are read as schema public. Qualify "
        "them (as pg_dump does) if they live elsewhere."
    ]


@pytest.mark.parametrize(
    "statement",
    ["SET x.search_path = 1;", "SET search_path TO DEFAULT;", "SET TIME ZONE 'UTC';"],
)
def test_other_settings_are_not_reported_as_search_path(statement):
    result = run(statement + " CREATE TABLE a (id bigint);")
    assert not any("Ignored SET search_path" in w.message for w in result.warning_details)


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE UNIQUE INDEX ON ONLY public.a USING btree (id DESC NULLS LAST) INCLUDE (x)",
        "COMMENT ON CONSTRAINT a_pk ON public.a IS 'x; y'",
        "COMMENT ON COLUMN public.a.id IS 'digits\n\\d+ ('",
        "CREATE FUNCTION f() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END; $$",
        "CREATE FUNCTION f(x int) RETURNS int BEGIN ATOMIC SELECT CASE WHEN true THEN 1 END; END",
        "CREATE TRIGGER t BEFORE UPDATE OF id ON public.a FOR EACH ROW EXECUTE FUNCTION f()",
        "CREATE POLICY p ON public.a USING (id = current_setting('x')::int)",
        "CREATE STATISTICS s (ndistinct) ON id, x FROM public.a",
        "CREATE SEQUENCE s AS integer START WITH 1 CACHE 1 OWNED BY public.a.id",
        "CREATE VIEW v AS SELECT id FROM a WHERE x = 'CREATE TABLE z (i int);'",
        "CREATE TYPE address AS (street text, zip text)",
        "CREATE DOMAIN score AS integer CHECK (VALUE >= 0)",
        "CREATE TABLE made AS SELECT 1 AS id",
        "CREATE TABLE made (id, x) AS SELECT 1, 'x'",
        "CREATE TABLE typed OF address",
        "ALTER DEFAULT PRIVILEGES FOR ROLE app GRANT SELECT ON TABLES TO viewer",
        "ALTER TABLE ALL IN TABLESPACE x SET TABLESPACE y",
        "GRANT SELECT ON TABLE public.a TO viewer",
        "SELECT pg_catalog.setval('s', 1, false)",
        "INSERT INTO a VALUES (1, 'x''; DROP TABLE b')",
        "DO $body$ BEGIN CREATE TABLE inner_table (id int); END $body$",
    ],
)
def test_a_statement_that_is_not_read_leaves_the_others_alone(statement):
    result = run(f"CREATE TABLE a (id int, x text);\n{statement};\nCREATE TABLE b (id int);")
    assert [r.name for r in result.definition.resources] == ["a", "b"]
    assert codes(result) == ["ignored_statement"]


def test_a_schema_and_its_pg_dump_import_alike():
    results = []
    for name in ("shop.sql", "shop_pg_dump.sql"):
        script = (Path(__file__).parent / "data" / name).read_text()
        result = run(script)
        assert definition_issues(result.definition) == []
        assert result.pending_foreign_keys == []
        tables = {r.name: r.model_dump() for r in result.definition.resources}
        results.append((tables, sorted(relations(result.definition))))
    assert results[0] == results[1]
    tables, links = results[0]
    assert sorted(tables) == [
        *["accounts", "clicks", "events", "orders", "orders_archive", "readings", "users"]
    ]
    assert links == [("orders.created_by", "accounts.id"), ("orders.user_id", "users.id")]


@pytest.mark.parametrize(
    "ddl",
    [
        "CREATE TABLE users (id uuid PRIMARY KEY);"
        "CREATE TABLE orders (user_id uuid REFERENCES auth.users(id));",
        "CREATE TABLE users (id uuid PRIMARY KEY);"
        "CREATE TABLE orders (user_id uuid, FOREIGN KEY (user_id) REFERENCES auth.users);",
        "CREATE TABLE public.users (id uuid PRIMARY KEY); CREATE TABLE orders (user_id uuid);"
        "ALTER TABLE orders ADD FOREIGN KEY (user_id) REFERENCES auth.users(id);",
        "CREATE TABLE auth.users (id uuid PRIMARY KEY);"
        "CREATE TABLE orders (user_id uuid REFERENCES users(id));",
        "CREATE TABLE users (id uuid PRIMARY KEY); CREATE TABLE orders (user_id uuid);"
        "ALTER TABLE app.orders ADD FOREIGN KEY (user_id) REFERENCES users(id);",
    ],
)
def test_a_foreign_key_to_a_table_of_another_schema_is_not_a_relation(ddl):
    result = run(ddl)
    assert relations(result.definition) == []
    assert result.pending_foreign_keys == []
    assert codes(result).count("schema_mismatch") == 1


def test_changes_to_a_table_of_another_schema_are_not_applied():
    result = run("CREATE TABLE users (id uuid); ALTER TABLE auth.users ADD PRIMARY KEY (id);")
    assert not field(result.definition, "users.id").primary_key
    assert [w.message for w in result.warning_details] == [
        "Ignored PRIMARY KEY on 'auth.users': in this Context, 'users' is 'public.users'."
    ]


def test_a_pending_foreign_key_remembers_the_schema_it_names():
    first = run("CREATE TABLE orders (user_id uuid REFERENCES auth.users(id));")
    assert [fk.ref_table for fk in first.pending_foreign_keys] == ["auth.users"]

    def then(ddl):
        return import_ddl(first.definition, ddl, "postgresql", "merge", first.pending_foreign_keys)

    same = then("CREATE TABLE auth.users (id uuid PRIMARY KEY);")
    assert relations(same.definition) == [("orders.user_id", "users.id")]
    other = then("CREATE TABLE users (id uuid PRIMARY KEY);")
    assert relations(other.definition) == [] and "schema_mismatch" in codes(other)


def test_tables_of_several_schemas_with_one_name_are_not_guessed():
    # Neither table is created here, so the Context's `users` could be either one.
    existing = run("CREATE TABLE users (id uuid PRIMARY KEY);").definition
    result = run(
        "CREATE TABLE orders (a uuid REFERENCES auth.users(id), b uuid REFERENCES users(id));"
        "ALTER TABLE auth.users ADD PRIMARY KEY (id);",
        existing,
    )
    assert relations(result.definition) == []
    assert [fk.ref_table for fk in result.pending_foreign_keys] == ["auth.users", "users"]
    assert "ambiguous_table" in codes(result)
    alone = run("CREATE TABLE orders (a uuid REFERENCES auth.users(id));", existing)
    assert relations(alone.definition) == [("orders.a", "users.id")]


def test_like_and_inherits_bring_the_columns_of_the_other_table():
    result = run("""
        CREATE TABLE base (id bigint PRIMARY KEY, kind text NOT NULL);
        CREATE TABLE part (url text) INHERITS (base);
        CREATE TABLE copy (first int, LIKE base INCLUDING ALL, last int);
    """)
    assert columns(result.definition, "part") == [
        *[("id", "bigint"), ("kind", "text"), ("url", "text")]
    ]
    assert columns(result.definition, "copy") == [
        *[("first", "int"), ("id", "bigint"), ("kind", "text"), ("last", "int")]
    ]
    assert field(result.definition, "copy.id").primary_key
    assert not field(result.definition, "part.id").primary_key
    assert not field(result.definition, "part.kind").nullable
    assert codes(result) == []


@pytest.mark.parametrize(
    "ddl",
    [
        "CREATE TABLE part (url text) INHERITS (base);",
        "CREATE TABLE part (LIKE base, url text);",
        "CREATE TABLE auth.base (id int); CREATE TABLE part (LIKE base, url text);",
        "CREATE TABLE part (url text) INHERITS (base); CREATE TABLE base (id int);",
    ],
)
def test_columns_of_a_table_that_is_not_there_are_reported(ddl):
    result = run(ddl)
    assert columns(result.definition, "part") == [("url", "text")]
    assert "missing_source_table" in codes(result)


def test_partitions_are_not_tables_of_their_own():
    result = run("""
        CREATE TABLE m (id int, at date) PARTITION BY RANGE (at);
        CREATE TABLE m_1 PARTITION OF m FOR VALUES FROM ('2024-01-01') TO ('2025-01-01');
        CREATE TABLE m_2 (id int, at date);
        ALTER TABLE ONLY m ATTACH PARTITION m_2 DEFAULT;
        ALTER TABLE ONLY m_2 ADD CONSTRAINT m_2_pk PRIMARY KEY (id);
        CREATE TABLE lone (id int);
        ALTER TABLE elsewhere ATTACH PARTITION lone DEFAULT;
    """)
    assert [r.name for r in result.definition.resources] == ["m", "lone"]
    assert set(codes(result)) == {"ignored_statement"}


def test_a_clause_that_is_not_known_is_reported_and_the_rest_is_read():
    result = run(
        "CREATE TABLE t (id int SPARKLE NOT NULL, a text GLOW (1, 2) CHECK (a IN ('x')), "
        "PRIMARY KEY (id) TWINKLE) SHINE (x = 1) WITH (fillfactor = 70);"
    )
    assert field(result.definition, "t.id").primary_key
    assert field(result.definition, "t.a").allowed_values == ["x"]
    assert [(w.code, w.message) for w in result.warning_details] == [
        (
            "ignored_clause",
            "Ignored in CREATE TABLE 't': SHINE; (x = 1); id: SPARKLE; a: GLOW; a: (1, 2); TWINKLE",
        )
    ]


def test_words_of_other_databases_after_a_type_are_reported():
    result = run("CREATE TABLE t (id int(11) unsigned NOT NULL, a double DEFAULT 1);")
    assert columns(result.definition, "t") == [("id", "int"), ("a", "double")]
    assert field(result.definition, "t.id").nullable is False
    assert [w.message for w in result.warning_details] == [
        "Ignored in CREATE TABLE 't': id: (11); id: unsigned"
    ]


def test_words_after_a_key_that_is_added_later_are_reported():
    result = run("""
        CREATE TABLE a (id int, b_id int);
        CREATE TABLE b (id int PRIMARY KEY);
        ALTER TABLE a ADD PRIMARY KEY (id) TWINKLE, ADD FOREIGN KEY (b_id) REFERENCES b GLOW (1);
    """)
    assert field(result.definition, "a.id").primary_key
    assert relations(result.definition) == [("a.b_id", "b.id")]
    assert [(w.code, w.message) for w in result.warning_details] == [
        ("ignored_clause", "Ignored in ALTER TABLE 'a': TWINKLE; GLOW (1)")
    ]


@pytest.mark.parametrize("name", ["mood", "variant", "object", '"Mood"', '"int4 "', "app.mood"])
def test_a_column_has_the_values_of_its_enum_whatever_the_name(name):
    result = run(
        f"CREATE TYPE {name} AS ENUM ('ok', 'bad'); CREATE TABLE t (a {name}, b {name}[]);"
    )
    assert field(result.definition, "t.a").allowed_values == ["ok", "bad"]
    assert columns(result.definition, "t") == [("a", name), ("b", f"{name}[]")]
    assert codes(result) == []


@pytest.mark.parametrize(
    "change",
    [
        "OWNER TO app",
        "ENABLE ROW LEVEL SECURITY",
        "ADD CONSTRAINT u UNIQUE (id)",
        "ADD EXCLUDE USING gist (id WITH =)",
        "CLUSTER ON a_idx",
        "SET (fillfactor = 70)",
        "SET LOGGED",
        "REPLICA IDENTITY FULL",
        "VALIDATE CONSTRAINT c",
    ],
)
def test_an_alter_that_keeps_the_columns_is_only_an_ignored_statement(change):
    result = run(f"CREATE TABLE a (id int); ALTER TABLE ONLY a {change};")
    assert codes(result) == ["ignored_statement"]


@pytest.mark.parametrize(
    "change",
    [
        "ADD COLUMN x int",
        "ADD x int NOT NULL",
        "ADD CHECK (id IN (1, 2))",
        "ADD CONSTRAINT k PRIMARY KEY USING INDEX a_idx",
        "DROP COLUMN id",
        "DROP CONSTRAINT k",
        "ALTER COLUMN id TYPE bigint USING id::bigint",
        "ALTER id SET NOT NULL",
        "RENAME COLUMN id TO key",
        "RENAME TO b",
        "INHERIT parent",
        "SET SCHEMA app",
    ],
)
def test_an_alter_that_changes_the_columns_is_reported(change):
    result = run(f"CREATE TABLE a (id int); ALTER TABLE a {change};")
    assert columns(result.definition, "a") == [("id", "int")]
    assert codes(result) == ["unsupported_alter"]


def test_enum_labels_added_and_renamed_later_are_followed():
    result = run("""
        CREATE TABLE t (a mood, b app.mood);
        CREATE TYPE mood AS ENUM ('ok', 'bad');
        ALTER TYPE mood ADD VALUE 'fine' BEFORE 'bad';
        ALTER TYPE public.mood ADD VALUE IF NOT EXISTS 'ok';
        ALTER TYPE mood ADD VALUE 'good' AFTER 'ok';
        ALTER TYPE mood RENAME VALUE 'bad' TO 'sad';
        ALTER TYPE app.mood ADD VALUE 'other';
        ALTER TYPE mood OWNER TO app;
    """)
    assert field(result.definition, "t.a").allowed_values == ["ok", "good", "fine", "sad"]
    assert field(result.definition, "t.b").allowed_values == []
    assert codes(result) == ["ignored_statement", "ignored_statement"]


def test_what_a_replaced_schema_breaks_is_reported_before_saving():
    existing = ContextDefinition.model_validate(
        {
            **RULED.model_dump(by_alias=True),
            "metrics": [
                {
                    "id": "paid_orders",
                    "description": "Paid orders",
                    "resource": "orders",
                    "aggregate": {"kind": "row_count"},
                    "fixed_filters": [{"field": "orders.paid", "op": "=", "value": True}],
                }
            ],
        }
    )
    assert definition_issues(existing) == []
    result = run("CREATE TABLE orders (id int, status text);", existing, "replace")
    assert {i.code for i in definition_issues(result.definition)} == {
        "invalid_metric_contract",
        "invalid_rule_condition",
    }
    assert codes(result) == ["rule_condition_invalid", "metric_invalid"]


@pytest.mark.parametrize(
    "ddl",
    [
        # Every table copies all earlier ones, with their keys and CHECKs.
        "CREATE TABLE a0 (c int PRIMARY KEY, d int CHECK (d IN (1, 2)));"
        + "".join(
            f"CREATE TABLE a{i} ({', '.join(f'LIKE a{j} INCLUDING ALL' for j in range(i))});"
            for i in range(1, 100)
        ),
        "CREATE TABLE a0 (c int CHECK (c IN (1, 2)));"
        + "".join(
            f"CREATE TABLE a{i} () INHERITS ({', '.join(f'a{j}' for j in range(i))});"
            for i in range(1, 100)
        ),
        "CREATE TABLE t (a int, " + "CHECK (a = 1), " * 15000 + "b int)",
        "CREATE TABLE t (" + ", ".join(f"c{i} t{i}" for i in range(18000)) + ")",
        "CREATE TABLE a (" + ", ".join(f"c{i} int" for i in range(900)) + ");"
        "CREATE TABLE b (" + ", ".join(["LIKE a"] * 900) + ")",
        "CREATE TYPE m AS ENUM (" + ", ".join(f"'{i}'" for i in range(20000)) + ");"
        "CREATE TABLE t (" + ", ".join(f"c{i} m" for i in range(900)) + ")",
        "CREATE TABLE t (a int " + "WOBBLE " * 30000 + ")",
        "CREATE TABLE t (a int CHECK (" + "(" * 100000 + ")" * 100000 + "))",
    ],
    ids=["like", "inherits", "checks", "types", "copies", "labels", "unknown", "nested"],
)
def test_a_short_script_cannot_ask_for_unlimited_work(ddl):
    # Without a limit, the first two and "labels" run for more than 20 s, the others for seconds.
    assert len(ddl) <= 256_000
    try:
        run(ddl)
    except (DdlParseError, ValueError) as error:
        assert "at most 100 resources" in str(error) or "complexity limit" in str(error)
