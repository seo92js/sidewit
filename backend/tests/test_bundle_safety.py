"""Bundle files that must fail loudly (or not at all), and API responses the CLI must not
crash on."""

import copy

import httpx
import pytest
import yaml

from sidewit.bundle.checks import check_bundle
from sidewit.bundle.cli import main
from sidewit.bundle.files import (
    BundleContext,
    BundleError,
    BundleTool,
    ContextBundle,
    _directory_name,
    load_bundle,
    write_bundle,
)
from sidewit.bundle.remote import RemoteError, export_bundles, import_bundles, invalid_tools
from sidewit.eval.cases import load_suite
from sidewit.yaml_files import dump_yaml, load_yaml
from tests.test_bundle import EVALS
from tests.test_bundle import workshops as workshops
from tests.test_eval_api import eval_client as eval_client

CONTEXT = "name: x\ndialect: postgresql\n"


def bundle_with(tmp_path, context=CONTEXT, tools=None):
    (tmp_path / "ctx/tools").mkdir(parents=True)
    (tmp_path / "ctx/context.yaml").write_text(context)
    for name, text in (tools or {}).items():
        (tmp_path / f"ctx/tools/{name}.yaml").write_text(text)
    return tmp_path


# YAML ---------------------------------------------------------------------------------------


def test_duplicate_keys_are_errors_not_last_wins(tmp_path):
    bundle_with(tmp_path, CONTEXT + "timezone: UTC\ntimezone: Asia/Seoul\n")
    with pytest.raises(BundleError, match="(?s)context.yaml.*duplicate key 'timezone'"):
        load_bundle(tmp_path)


def test_aliases_are_rejected(tmp_path):
    bundle_with(tmp_path, "name: &n x\ndialect: postgresql\ntimezone: *n\n")
    with pytest.raises(BundleError, match="aliases"):
        load_bundle(tmp_path)


# PyYAML's own rules (YAML 1.1) read most of these as something else.
TEXT = [
    *["NO", "no", "Yes", "on", "OFF", "y", "N"],
    *["2024-02-30", "2024-01-01T00:00:00Z", "12:30", "1:30:15.5", "1_000", "0b101", "+0x1F"],
    *["=", ".", "1.2.3", "nULL", "tRUE", "inf", "NaN", "e3", "0o9", "0x"],
]
OTHER = {
    **{"true": True, "FALSE": False, "null": None, "~": None, '""': ""},
    **{"010": 10, "0o10": 8, "0x1F": 31, "-7": -7, "+7": 7, "1.": 1.0, "-.5": -0.5},
    **{"1e3": 1000.0, "1.5E-2": 0.015, "-.INF": float("-inf"), "'NO'": "NO", "!!str 1": "1"},
}


@pytest.mark.parametrize("text", TEXT)
def test_text_that_looks_like_text_is_text(text):
    assert load_yaml(f"a: {text}\n{text}: 1\n") == {"a": text, text: 1}


@pytest.mark.parametrize(("text", "value"), OTHER.items())
def test_scalars_follow_yaml_1_2(text, value):
    found = load_yaml(f"- {text}\n")[0]
    assert found == value and type(found) is type(value)


@pytest.mark.parametrize("value", [*TEXT, *OTHER, *OTHER.values(), " a ", "a: b", "- a", "a\n b\n"])
def test_what_is_written_is_read_back(value):
    text = dump_yaml({"k": [value]})
    found = load_yaml(text)["k"][0]
    assert found == value and type(found) is type(value)
    if isinstance(value, str):
        # Editors and linters that follow YAML 1.1 show reviewers the same text.
        assert yaml.safe_load(text) == {"k": [value]}


TOOL = """name: t
description: d
input_schema:
  type: object
  additionalProperties: false
  required: []
  properties:
    {key}: {{type: string}}
statement: SELECT 1
"""


@pytest.mark.parametrize("key", ["true", "1"])
def test_non_string_property_names_are_findings(tmp_path, key, capsys):
    bundle_with(tmp_path, tools={"t": TOOL.format(key=key)})
    assert main(["validate", str(tmp_path)]) == 1
    assert "input_schema keys must be strings" in capsys.readouterr().out


def test_a_property_named_like_a_yaml_1_1_boolean_is_kept(tmp_path):
    bundle_with(tmp_path, tools={"t": TOOL.format(key="no")})
    [bundle] = load_bundle(tmp_path)
    assert bundle.tools[0].input_schema["properties"] == {"no": {"type": "string"}}


@pytest.mark.parametrize(
    ("tool", "message"),
    [
        (
            "name: t\ndescription: d\ninput_schema: " + "[" * 400 + "]" * 400 + "\nstatement: x\n",
            "nested too deeply",
        ),
        (
            "name: t\ndescription: d\ninput_schema: {default: " + "9" * 5000 + "}\nstatement: x\n",
            "ValueError",
        ),
    ],
)
def test_unloadable_files_are_bundle_errors_not_crashes(tmp_path, tool, message):
    bundle_with(tmp_path, tools={"t": tool})
    with pytest.raises(BundleError, match=f"t.yaml: .*{message}"):
        load_bundle(tmp_path)
    assert main(["validate", str(tmp_path)]) == 2


def test_merge_keys_are_rejected(tmp_path):
    bundle_with(tmp_path, CONTEXT + "<<: {timezone: UTC}\n")
    with pytest.raises(BundleError, match="merge keys"):
        load_bundle(tmp_path)


def test_other_yaml_line_breaks_survive_a_round_trip(tmp_path):
    tool = BundleTool(
        name="t",
        description="a b",
        input_schema={"type": "object", "properties": {}},
        statement="SELECT 'x\x85y'",
    )
    context = ContextBundle(BundleContext(name="x", dialect="postgresql"), [tool])
    write_bundle(tmp_path, [context])
    [loaded] = load_bundle(tmp_path)
    assert loaded.tools[0].statement == "SELECT 'x\x85y'"
    assert loaded.tools[0].description == "a b"


def test_an_over_long_timezone_is_unknown(tmp_path):
    bundle_with(tmp_path, CONTEXT + "timezone: " + "a" * 300 + "\n")
    with pytest.raises(BundleError, match="unknown IANA timezone"):
        load_bundle(tmp_path)


async def test_api_rejects_an_over_long_timezone(eval_client):
    res = await eval_client.post(
        "contexts", json={"name": "x", "dialect": "postgresql", "timezone": "a" * 300}
    )
    assert res.status_code == 422


def test_suite_files_reject_duplicate_keys(tmp_path):
    suite = EVALS / "tool-workshops"
    (tmp_path / "context.json").write_text((suite / "context.json").read_text())
    (tmp_path / "tools.yaml").write_text((suite / "tools.yaml").read_text())
    cases = (suite / "cases.yaml").read_text()
    (tmp_path / "cases.yaml").write_text(cases.replace("cases:", "cases: []\ncases:", 1))
    with pytest.raises(yaml.YAMLError, match="duplicate key 'cases'"):
        load_suite(tmp_path)


# export directories -------------------------------------------------------------------------


def test_export_never_writes_into_a_directory_differing_only_in_case(tmp_path):
    # On macOS and Windows `sales` would open the hand-made `Sales` directory.
    (tmp_path / "Sales/tools").mkdir(parents=True)
    (tmp_path / "Sales/tools/notes.yaml").write_text("mine")
    [path, *_] = write_bundle(
        tmp_path, [ContextBundle(BundleContext(name="Sales", dialect="postgresql"))]
    )
    assert path.parent.name.casefold() != "sales"
    assert (tmp_path / "Sales/tools/notes.yaml").read_text() == "mine"


def test_export_fallback_names_are_checked_too(tmp_path):
    # Context "x" owns x/; a new Context "X!" also slugs to x, so it falls back to the
    # hashed name, which an unrelated hand-made directory already uses.
    write_bundle(tmp_path, [ContextBundle(BundleContext(name="x", dialect="postgresql"))])
    fallback = _directory_name("X!", {"x"})
    (tmp_path / fallback / "tools").mkdir(parents=True)
    (tmp_path / fallback / "tools/keep.yaml").write_text("mine")
    bundle = ContextBundle(BundleContext(name="X!", dialect="postgresql"))
    written = write_bundle(tmp_path, [bundle], remove_missing=False)
    assert written[0].parent.name not in {"x", fallback}
    assert (tmp_path / fallback / "tools/keep.yaml").read_text() == "mine"


# API responses ------------------------------------------------------------------------------


def client_returning(*responses):
    queue = list(responses)

    def handler(request):
        return queue.pop(0)

    return httpx.AsyncClient(
        base_url="http://sidewit/api/v1", transport=httpx.MockTransport(handler)
    )


@pytest.mark.parametrize(
    "responses",
    [
        [httpx.Response(301, headers={"location": "https://sidewit/api/v1/contexts"})],
        [httpx.Response(200)],
        [httpx.Response(200, json=[1, 2])],
        [
            httpx.Response(200, json={"items": [{"name": "x"}]}),
            httpx.Response(200, json={"items": []}),
        ],
    ],
)
async def test_unexpected_responses_are_remote_errors(responses):
    async with client_returning(*responses) as client:
        with pytest.raises(RemoteError):
            await export_bundles(client)


def test_a_non_ascii_api_key_is_a_usage_error(tmp_path, capsys):
    assert main(["export", str(tmp_path), "--api-key", "kéy"]) == 2
    assert "printable ASCII" in capsys.readouterr().err


async def test_tools_a_context_change_breaks_are_reported(eval_client, workshops):
    await import_bundles(eval_client, [workshops])
    assert await invalid_tools(eval_client, [workshops]) == []
    changed = copy.deepcopy(workshops)
    resource = next(r for r in changed.context.definition.resources if r.name == "members")
    resource.fields = [f for f in resource.fields if f.name != "city"]
    changed.tools = [t for t in changed.tools if "city" not in t.statement]
    await import_bundles(eval_client, [changed])
    broken = await invalid_tools(eval_client, [changed])
    assert broken and all(name.startswith("Workshops (prod)/") for name in broken)
    # Disabling is how a broken Tool is parked; it is no longer reported.
    tools = (await eval_client.get("tools")).json()["items"]
    for tool in tools:
        if f"Workshops (prod)/{tool['name']}" in broken:
            res = await eval_client.patch(
                f"tools/{tool['id']}", json={"enabled": False, "expected_version": tool["version"]}
            )
            assert res.status_code == 200
    assert await invalid_tools(eval_client, [changed]) == []


async def test_an_incomplete_update_response_is_reported_after_the_update(workshops):
    context = {
        "id": "c1",
        "version": 1,
        **workshops.context.model_dump(mode="json", by_alias=True),
        "timezone": "UTC",
    }
    async with client_returning(
        httpx.Response(200, json={"items": [context]}),
        httpx.Response(200, json={"items": []}),
        httpx.Response(200, json={"revalidation": {}}),  # no "context"
    ) as client:
        applied = []
        with pytest.raises(RemoteError, match="KeyError: 'context'"):
            await import_bundles(client, [workshops], report=applied.append)
    assert [a.kind for a in applied] == ["update_context"]


def test_dumped_bundles_never_contain_aliases(tmp_path):
    shared = {"type": "string"}
    tool = BundleTool(
        name="t",
        description="d",
        input_schema={"type": "object", "properties": {"a": shared, "b": shared}},
        statement="SELECT 1",
    )
    write_bundle(tmp_path, [ContextBundle(BundleContext(name="x", dialect="postgresql"), [tool])])
    assert "&id" not in (tmp_path / "x/tools/t.yaml").read_text()
    load_bundle(tmp_path)


async def test_a_disabled_broken_tool_survives_an_export_round_trip(eval_client, workshops):
    await import_bundles(eval_client, [workshops])
    changed = copy.deepcopy(workshops)
    resource = next(r for r in changed.context.definition.resources if r.name == "members")
    resource.fields = [f for f in resource.fields if f.name != "city"]
    changed.tools = [t for t in changed.tools if "city" not in t.statement]
    await import_bundles(eval_client, [changed])
    broken = []
    for tool in (await eval_client.get("tools")).json()["items"]:
        if tool["status"] == "invalid":
            broken.append(tool)
            res = await eval_client.patch(
                f"tools/{tool['id']}", json={"enabled": False, "expected_version": tool["version"]}
            )
            assert res.status_code == 200
    assert broken

    # The parked Tools validate (as warnings) and re-import as a no-op.
    exported = await export_bundles(eval_client, ["Workshops (prod)"])
    findings = check_bundle(exported)
    assert not [f for f in findings if f.severity == "error"]
    unsavable = frozenset(f.unsavable for f in findings if f.unsavable is not None)
    assert {tool for _, tool in unsavable} == {t["name"] for t in broken}
    assert await import_bundles(eval_client, exported, unsavable=unsavable) == []

    # Where the server would have to save one, the import stops before any write.
    gone = broken[0]
    assert (await eval_client.delete(f"tools/{gone['id']}")).status_code == 204
    applied = []
    with pytest.raises(RemoteError, match=f"Tool {gone['name']} fails validation"):
        await import_bundles(eval_client, exported, unsavable=unsavable, report=applied.append)
    assert applied == []
