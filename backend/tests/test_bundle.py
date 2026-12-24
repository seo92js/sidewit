"""Config bundles: files, offline checks, and export/import through the real API."""

import copy
import os
from pathlib import Path

import pytest
import yaml

from sidewit.bundle.checks import check_bundle
from sidewit.bundle.cli import main
from sidewit.bundle.files import (
    BundleContext,
    BundleError,
    BundleTool,
    ContextBundle,
    load_bundle,
    write_bundle,
)
from sidewit.bundle.remote import RemoteError, export_bundles, import_bundles
from sidewit.domain.context import Relation, Rule
from sidewit.domain.metric import FixedCondition
from sidewit.eval.cases import load_suite
from tests.test_eval_api import eval_client as eval_client

EVALS = Path(os.environ.get("SIDEWIT_EVALS_DIR", Path(__file__).parents[2] / "evals"))


@pytest.fixture
def workshops() -> ContextBundle:
    suite = load_suite(EVALS / "tool-workshops")
    context = BundleContext.model_validate(
        suite.context.model_dump(mode="json", by_alias=True) | {"name": "Workshops (prod)"}
    )
    tools = [
        BundleTool(
            name=t.name,
            description=t.description,
            input_schema=t.input_schema,
            statement=t.statement,
        )
        for t in suite.tools
    ]
    tools[0].statement = "SELECT COUNT(*) AS member_count\nFROM members\nWHERE city = :city"
    return ContextBundle(context, tools)


def normalized(bundles):
    return [(b.context, sorted(b.tools, key=lambda t: t.name)) for b in bundles]


# Files ------------------------------------------------------------------------------------


def test_bundle_files_round_trip_with_readable_sql(tmp_path, workshops):
    written = write_bundle(tmp_path, [workshops])
    assert {p.relative_to(tmp_path).as_posix() for p in written} == {
        "workshops-prod/context.yaml",
        *(f"workshops-prod/tools/{t.name}.yaml" for t in workshops.tools),
    }
    text = (tmp_path / "workshops-prod/tools/member_count_by_city.yaml").read_text()
    assert "statement: |-\n  SELECT COUNT(*) AS member_count\n  FROM members\n" in text
    assert "metric_binding" not in text
    assert normalized(load_bundle(tmp_path)) == normalized([workshops])


def test_an_is_null_rule_keeps_its_null(tmp_path, workshops):
    condition = FixedCondition(field="members.city", op="!=", value=None)
    rule = Rule(id="has_city", text="Members have a city.", condition=condition, always=True)
    workshops.context.definition.rules.append(rule)
    write_bundle(tmp_path, [workshops])
    assert load_bundle(tmp_path)[0].context.definition.rules[-1] == rule


def test_rewrite_removes_deleted_tools_and_contexts_but_keeps_other_files(tmp_path, workshops):
    other = ContextBundle(BundleContext(name="other", dialect="postgresql"), [])
    write_bundle(tmp_path, [workshops, other])
    (tmp_path / "workshops-prod/README.md").write_text("notes")
    workshops.tools = workshops.tools[1:]
    write_bundle(tmp_path, [workshops])
    assert not (tmp_path / "workshops-prod/tools/member_count_by_city.yaml").exists()
    assert (tmp_path / "workshops-prod/README.md").read_text() == "notes"
    assert not (tmp_path / "other/context.yaml").exists()
    assert [b.context.name for b in load_bundle(tmp_path)] == ["Workshops (prod)"]


def test_same_slug_contexts_get_distinct_directories(tmp_path):
    write_bundle(
        tmp_path,
        [
            ContextBundle(BundleContext(name="a b", dialect="postgresql"), []),
            ContextBundle(BundleContext(name="a-b", dialect="postgresql"), []),
        ],
    )
    assert len(list(tmp_path.glob("*/context.yaml"))) == 2
    assert sorted(b.context.name for b in load_bundle(tmp_path)) == ["a b", "a-b"]


@pytest.mark.parametrize(
    ("relative", "content", "message"),
    [
        ("ctx/context.yaml", "name: [unclosed", "ParserError"),
        ("ctx/context.yaml", "name: x\ndialect: postgresql\nunknown: 1", "unknown: Extra inputs"),
        ("ctx/context.yaml", "name: x\ndialect: postgresql\ntimezone: Mars/Base", "unknown IANA"),
        ("ctx/context.yaml", "name: x", "dialect: Field required"),
        ("ctx/tools/wrong.yaml", None, "file name must be right.yaml"),
        # Skipping one of these would let `import --prune` delete the Tool it holds.
        ("ctx/tools/right.yml", None, "not part of the bundle"),
        ("ctx/tools/right.YAML", None, "not part of the bundle"),
        ("ctx/tools/right.yaml.txt", None, "not part of the bundle"),
        ("ctx/tools/right", None, "not part of the bundle"),
        ("ctx/tools/sales/right.yaml", None, "not part of the bundle"),
        ("ctx/right.yaml", None, "not part of the bundle"),
        ("ctx/tool/right.yaml", None, "not part of the bundle"),
        ("right.yaml", None, "not part of the bundle"),
        ("tools/right.yaml", None, "not part of the bundle"),
        ("group/ctx2/context.yaml", "name: y\ndialect: postgresql", "not part of the bundle"),
        ("ctx2/context.yml", "name: y\ndialect: postgresql", "not part of the bundle"),
    ],
)
def test_unreadable_files_name_the_file(tmp_path, relative, content, message):
    (tmp_path / "ctx/tools").mkdir(parents=True)
    (tmp_path / "ctx/context.yaml").write_text("name: x\ndialect: postgresql\n")
    tool = {"name": "right", "description": "d", "input_schema": {}, "statement": "SELECT 1"}
    (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / relative).write_text(content if content is not None else yaml.safe_dump(tool))
    with pytest.raises(BundleError, match=message) as error:
        load_bundle(tmp_path)
    assert str(error.value).startswith(str(tmp_path / relative))


def test_hidden_and_other_files_do_not_belong_to_a_bundle(tmp_path, workshops):
    write_bundle(tmp_path, [workshops])
    for path in [
        *[".github/workflows/ci.yml", ".git/config.yaml", ".pre-commit-config.yaml", "README.md"],
        *["workshops-prod/notes.txt", "workshops-prod/tools/.DS_Store", "docs/notes.md"],
    ]:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("not: [read")
    assert normalized(load_bundle(tmp_path)) == normalized([workshops])


def test_an_unreadable_directory_is_an_error_not_an_empty_one(tmp_path, workshops, monkeypatch):
    write_bundle(tmp_path, [workshops])
    tools = tmp_path / "workshops-prod/tools"
    scandir = os.scandir

    def refuse(path=".", *args):
        if Path(path) == tools:
            raise PermissionError(13, "Permission denied", str(path))
        return scandir(path, *args)

    monkeypatch.setattr(os, "scandir", refuse)
    with pytest.raises(OSError, match="Permission denied"):
        load_bundle(tmp_path)


def test_empty_directory_is_not_a_bundle(tmp_path):
    with pytest.raises(BundleError, match="no \\*/context.yaml"):
        load_bundle(tmp_path)


# Offline checks ----------------------------------------------------------------------------


def test_valid_bundle_has_no_errors(tmp_path, workshops):
    write_bundle(tmp_path, [workshops])
    assert [f for f in check_bundle(load_bundle(tmp_path)) if f.severity == "error"] == []


def test_offline_checks_report_tool_and_context_problems_with_paths(tmp_path, workshops):
    broken = copy.deepcopy(workshops)
    broken.tools[0].statement = "SELECT missing FROM members WHERE city = :city"
    second = ContextBundle(
        BundleContext(
            name="second",
            dialect="postgresql",
            definition=workshops.context.definition.model_copy(
                update={
                    "relations": [Relation.model_validate({"from": "nope.id", "to": "members.id"})]
                }
            ),
        ),
        [workshops.tools[1]],
    )
    write_bundle(tmp_path, [broken, second])
    findings = check_bundle(load_bundle(tmp_path))
    errors = {(f.path, f.code) for f in findings if f.severity == "error"}
    assert ("workshops-prod/tools/member_count_by_city.yaml", "unknown_field") in errors
    assert ("second/context.yaml", "unknown_relation_endpoint") in errors
    # An invalid Context's Tools are not checked (their errors would only repeat it).
    assert not any(path.startswith("second/tools/") for path, _ in errors)


def test_tool_names_must_be_unique_across_contexts(workshops):
    other = ContextBundle(
        workshops.context.model_copy(update={"name": "other"}), [workshops.tools[0]]
    )
    codes = [f.code for f in check_bundle([workshops, other])]
    assert codes.count("duplicate_tool") == 1


# Import and export through the API ---------------------------------------------------------


async def test_import_creates_then_is_idempotent(eval_client, workshops):
    actions = await import_bundles(eval_client, [workshops])
    assert [a.kind for a in actions] == ["create_context"] + ["create_tool"] * 5
    assert await import_bundles(eval_client, [workshops]) == []
    exported = await export_bundles(eval_client)
    assert normalized(exported) == normalized([workshops])


async def test_import_updates_disables_and_prunes_only_when_asked(eval_client, workshops):
    await import_bundles(eval_client, [workshops])
    changed = copy.deepcopy(workshops)
    changed.tools[1].statement += " AND m.status = 'ACTIVE'"
    changed.tools[2].enabled = False
    removed = changed.tools.pop()
    plan = await import_bundles(eval_client, [changed], dry_run=True)
    assert [(a.kind, a.tool) for a in plan] == [
        ("update_tool", changed.tools[1].name),
        ("disable_tool", changed.tools[2].name),
    ]
    assert await import_bundles(eval_client, [workshops], dry_run=True) == []  # nothing written
    assert await import_bundles(eval_client, [changed]) == plan
    pruned = await import_bundles(eval_client, [changed], prune=True)
    assert [(a.kind, a.tool) for a in pruned] == [("delete_tool", removed.name)]
    tools = {t["name"]: t for t in (await eval_client.get("/tools")).json()["items"]}
    assert removed.name not in tools
    assert tools[changed.tools[1].name]["version"] == 2
    assert tools[changed.tools[2].name]["enabled"] is False


async def test_context_change_is_applied_before_dependent_tool_changes(eval_client, workshops):
    """Renaming a field and the Tool using it in one import only works Context-first."""
    await import_bundles(eval_client, [workshops])
    changed = copy.deepcopy(workshops)
    members = changed.context.definition.find_resource("members")
    next(f for f in members.fields if f.name == "city").name = "town"
    tool = next(t for t in changed.tools if t.name == "member_count_by_city")
    tool.statement = tool.statement.replace("city = :city", "town = :city")
    for other in [t for t in changed.tools if "city" in t.statement and t is not tool]:
        changed.tools.remove(other)  # keep the example to one dependent Tool
    actions = await import_bundles(eval_client, [changed])
    assert [(a.kind, a.tool) for a in actions] == [
        ("update_context", None),
        ("update_tool", "member_count_by_city"),
    ]
    tools = {t["name"]: t for t in (await eval_client.get("/tools")).json()["items"]}
    assert tools["member_count_by_city"]["status"] == "valid"


async def test_tool_owned_by_another_context_stops_before_any_write(eval_client, workshops):
    await import_bundles(eval_client, [workshops])
    other = ContextBundle(
        BundleContext(name="other", dialect="postgresql", definition=workshops.context.definition),
        [workshops.tools[0]],
    )
    with pytest.raises(RemoteError, match="belongs to context Workshops \\(prod\\)"):
        await import_bundles(eval_client, [other])
    names = [c["name"] for c in (await eval_client.get("/contexts")).json()["items"]]
    assert names == ["Workshops (prod)"]


async def test_export_selected_contexts_and_unknown_names(eval_client, workshops):
    await import_bundles(eval_client, [workshops])
    assert len(await export_bundles(eval_client, ["Workshops (prod)"])) == 1
    with pytest.raises(RemoteError, match="Unknown contexts: missing"):
        await export_bundles(eval_client, ["missing"])


async def test_export_write_load_import_round_trip(eval_client, tmp_path, workshops):
    await import_bundles(eval_client, [workshops])
    write_bundle(tmp_path, await export_bundles(eval_client))
    assert await import_bundles(eval_client, load_bundle(tmp_path)) == []


# CLI -----------------------------------------------------------------------------------------


def test_cli_validate_exit_codes(tmp_path, workshops, capsys):
    write_bundle(tmp_path / "ok", [workshops])
    assert main(["validate", str(tmp_path / "ok")]) == 0
    assert "1 contexts, 5 tools: 0 errors" in capsys.readouterr().out
    broken = copy.deepcopy(workshops)
    broken.tools[0].statement = "SELECT missing FROM members WHERE city = :city"
    write_bundle(tmp_path / "bad", [broken])
    assert main(["validate", str(tmp_path / "bad")]) == 1
    assert "error: workshops-prod/tools/member_count_by_city.yaml: unknown_field" in (
        capsys.readouterr().out
    )
    assert main(["validate", str(tmp_path / "missing")]) == 2


def test_cli_validate_strict_fails_on_warnings(tmp_path, workshops):
    warned = copy.deepcopy(workshops)
    warned.tools[1].statement = warned.tools[1].statement.replace(
        "CAST(:city AS text) IS NULL", ":city IS NULL"
    )
    write_bundle(tmp_path, [warned])
    findings = check_bundle(load_bundle(tmp_path))
    assert [f.code for f in findings if f.severity == "warning"] == ["untyped_null_guard"]
    assert main(["validate", str(tmp_path)]) == 0
    assert main(["validate", "--strict", str(tmp_path)]) == 1


def test_partial_export_leaves_other_contexts(tmp_path, workshops):
    other = ContextBundle(BundleContext(name="other", dialect="postgresql"), [])
    write_bundle(tmp_path, [workshops, other])
    write_bundle(tmp_path, [other], remove_missing=False)
    assert sorted(b.context.name for b in load_bundle(tmp_path)) == ["Workshops (prod)", "other"]


def test_export_refuses_a_bundle_it_cannot_read(tmp_path, workshops):
    write_bundle(tmp_path, [workshops])
    (tmp_path / "workshops-prod/context.yaml").write_text("name: [broken")
    with pytest.raises(BundleError, match="context.yaml"):
        write_bundle(tmp_path, [workshops])
    assert (tmp_path / "workshops-prod/tools/member_count_by_city.yaml").exists()


def test_new_context_never_reuses_an_existing_directory(tmp_path):
    (tmp_path / "sales/tools").mkdir(parents=True)
    (tmp_path / "sales/tools/keep.yaml").write_text("not a bundle file")
    write_bundle(tmp_path, [ContextBundle(BundleContext(name="Sales", dialect="postgresql"), [])])
    assert (tmp_path / "sales/tools/keep.yaml").read_text() == "not a bundle file"
    assert [p.parent.name for p in tmp_path.glob("*/context.yaml")] != ["sales"]


def test_symlinks_and_repeated_context_names_are_rejected(tmp_path, workshops):
    write_bundle(tmp_path / "b", [workshops])
    (tmp_path / "b/copy").mkdir()
    (tmp_path / "b/copy/context.yaml").write_text(
        (tmp_path / "b/workshops-prod/context.yaml").read_text()
    )
    with pytest.raises(BundleError, match="also in"):
        load_bundle(tmp_path / "b")
    (tmp_path / "b/copy/context.yaml").unlink()
    (tmp_path / "b/copy").rmdir()
    (tmp_path / "b/link").symlink_to(tmp_path / "b/workshops-prod")
    with pytest.raises(BundleError, match="symlinks"):
        load_bundle(tmp_path / "b")


async def test_descriptions_compare_as_the_server_stores_them(eval_client, workshops):
    padded = copy.deepcopy(workshops)
    padded.tools[0] = padded.tools[0].model_validate(
        padded.tools[0].model_dump() | {"description": "  Seoul members\n"}
    )
    assert padded.tools[0].description == "Seoul members"
    await import_bundles(eval_client, [padded])
    assert await import_bundles(eval_client, [padded]) == []
    with pytest.raises(ValueError, match="must not be blank"):
        BundleTool.model_validate(workshops.tools[0].model_dump() | {"description": "   "})


async def test_import_reports_each_change_as_it_is_applied(eval_client, workshops):
    seen = []
    broken = copy.deepcopy(workshops)
    broken.tools[1].statement = "SELECT nope FROM members"  # the server rejects this one
    with pytest.raises(RemoteError, match="POST /tools: HTTP 422"):
        await import_bundles(eval_client, [broken], report=seen.append)
    assert [(a.kind, a.tool) for a in seen] == [
        ("create_context", None),
        ("create_tool", broken.tools[0].name),
    ]
