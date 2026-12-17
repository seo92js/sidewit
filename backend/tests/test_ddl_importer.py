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


def test_parse_error():
    with pytest.raises(DdlParseError):
        run("CREATE TABLE (")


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
