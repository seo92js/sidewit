"""Export a running server's Contexts and Tools to bundles, and import bundles into it.

Everything goes through the public API (the same path applications use), so it works with
a remote server, an API key and the server's own validation.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from pydantic import ValidationError

from sidewit.bundle.files import BundleContext, BundleTool, ContextBundle

ActionKind = Literal[
    "create_context",
    "update_context",
    "create_tool",
    "update_tool",
    "enable_tool",
    "disable_tool",
    "delete_tool",
]


class RemoteError(Exception):
    """An API call failed, or the bundle conflicts with the server; nothing after it ran."""


@dataclass(frozen=True)
class Action:
    kind: ActionKind
    context: str
    tool: str | None = None

    def describe(self) -> str:
        target = f"{self.context}/{self.tool}" if self.tool else self.context
        return f"{self.kind.replace('_', ' ')}: {target}"


async def export_bundles(
    client: httpx.AsyncClient, names: list[str] | None = None
) -> list[ContextBundle]:
    try:
        return await _export(client, names)
    except (KeyError, TypeError, ValidationError) as e:
        raise RemoteError(_unexpected(e)) from None


async def _export(client: httpx.AsyncClient, names: list[str] | None) -> list[ContextBundle]:
    contexts = await _get(client, "/contexts")
    tools = await _get(client, "/tools")
    selected = [c for c in contexts if names is None or c["name"] in names]
    if names is not None and (missing := sorted(set(names) - {c["name"] for c in selected})):
        raise RemoteError(f"Unknown contexts: {', '.join(missing)}")
    return [
        ContextBundle(
            BundleContext.model_validate(_context_body(context)),
            [
                BundleTool(
                    name=tool["name"],
                    description=tool["description"],
                    enabled=tool["enabled"],
                    input_schema=tool["input_schema"],
                    statement=tool["operation"]["statement"],
                    metric_binding=tool.get("metric_binding"),
                )
                for tool in sorted(tools, key=lambda t: t["name"])
                if tool["context_id"] == context["id"]
            ],
        )
        for context in sorted(selected, key=lambda c: c["name"])
    ]


async def import_bundles(
    client: httpx.AsyncClient,
    bundles: list[ContextBundle],
    *,
    prune: bool = False,
    dry_run: bool = False,
    report: Callable[[Action], None] = lambda action: None,
    unsavable: frozenset[tuple[str, str]] = frozenset(),
) -> list[Action]:
    """Brings the server in line with the bundles, Context by Context. Tools of a bundled
    Context that the bundle does not list are deleted only with prune. Contexts missing from
    the bundle are never touched. With dry_run, returns the actions without writing.
    report is called for each action as it is applied, so a failure leaves a record of
    what already changed. unsavable lists (context, tool) pairs that fail validation: the
    import refuses before any write unless the server already has each exactly."""
    try:
        return await _import(client, bundles, prune, dry_run, report, unsavable)
    except (KeyError, TypeError) as e:
        raise RemoteError(_unexpected(e)) from None


async def invalid_tools(client: httpx.AsyncClient, bundles: list[ContextBundle]) -> list[str]:
    """`context/tool` for each enabled, invalid Tool of the bundled Contexts on the server,
    e.g. one the bundle does not list that a Context change broke (`import` without
    --prune). A disabled Tool is left out: disabling is how a broken Tool is parked."""
    try:
        names = {b.context.name for b in bundles}
        contexts = {c["id"]: c["name"] for c in await _get(client, "/contexts")}
        return sorted(
            f"{contexts[t['context_id']]}/{t['name']}"
            for t in await _get(client, "/tools")
            if contexts.get(t["context_id"]) in names and t["status"] == "invalid" and t["enabled"]
        )
    except (KeyError, TypeError) as e:
        raise RemoteError(_unexpected(e)) from None


async def _import(
    client: httpx.AsyncClient,
    bundles: list[ContextBundle],
    prune: bool,
    dry_run: bool,
    report: Callable[[Action], None],
    unsavable: frozenset[tuple[str, str]],
) -> list[Action]:
    contexts = {c["name"]: c for c in await _get(client, "/contexts")}
    tools = await _get(client, "/tools")
    _check_conflicts(bundles, contexts, tools, unsavable)
    actions: list[Action] = []

    def record(action: Action) -> None:
        actions.append(action)
        report(action)

    for bundle in bundles:
        name = bundle.context.name
        body = bundle.context.model_dump(mode="json", by_alias=True)
        current = contexts.get(name)
        if current is None:
            if not dry_run:
                current = await _send(client, "POST", "/contexts", body)
            record(Action("create_context", name))
        elif _context_body(current) != body:
            if not dry_run:
                response = await _send(
                    client,
                    "PUT",
                    f"/contexts/{current['id']}",
                    body | {"expected_version": current["version"]},
                )
            record(Action("update_context", name))  # applied: report it before reading on
            if not dry_run:
                current = response["context"]
        # Re-read Tools after a Context write: revalidation may have changed them.
        existing = (
            {}
            if current is None
            else {
                t["name"]: t
                for t in (await _get(client, "/tools") if not dry_run else tools)
                if t["context_id"] == current["id"]
            }
        )
        await _sync_tools(client, name, current, bundle.tools, existing, prune, dry_run, record)
    return actions


async def _sync_tools(
    client: httpx.AsyncClient,
    context_name: str,
    context: dict[str, Any] | None,
    wanted: list[BundleTool],
    existing: dict[str, dict[str, Any]],
    prune: bool,
    dry_run: bool,
    record: Callable[[Action], None],
) -> None:
    names = {tool.name for tool in wanted}
    if prune:
        for name, item in sorted(existing.items()):
            if name not in names:
                if not dry_run:
                    await _send(client, "DELETE", f"/tools/{item['id']}")
                record(Action("delete_tool", context_name, name))
    for tool in wanted:
        body = _tool_body(tool)
        item = existing.get(tool.name)
        if item is None:
            if not dry_run:
                assert context is not None
                create = body | {
                    "context_id": context["id"],
                    "name": tool.name,
                    "enabled": tool.enabled,
                }
                if tool.metric_binding is not None:
                    create["metric_binding"] = tool.metric_binding.model_dump(mode="json")
                await _send(client, "POST", "/tools", create)
            record(Action("create_tool", context_name, tool.name))
            continue
        if any(item[key] != value for key, value in body.items()):
            if not dry_run:
                item = await _send(
                    client,
                    "PUT",
                    f"/tools/{item['id']}",
                    body | {"expected_version": item["version"]},
                )
            record(Action("update_tool", context_name, tool.name))
        if item["enabled"] != tool.enabled:
            if not dry_run:
                await _send(
                    client,
                    "PATCH",
                    f"/tools/{item['id']}",
                    {"enabled": tool.enabled, "expected_version": item["version"]},
                )
            record(
                Action("enable_tool" if tool.enabled else "disable_tool", context_name, tool.name)
            )


def _tool_body(tool: BundleTool) -> dict[str, Any]:
    return {
        "description": tool.description,
        "input_schema": tool.input_schema,
        "operation": {"type": "sql", "statement": tool.statement},
    }


def _check_conflicts(
    bundles: list[ContextBundle],
    contexts: dict[str, dict[str, Any]],
    tools: list[dict[str, Any]],
    unsavable: frozenset[tuple[str, str]] = frozenset(),
) -> None:
    """Problems found before any write, so an import never stops halfway on them."""
    context_names = {c["id"]: name for name, c in contexts.items()}
    problems = []
    for bundle in bundles:
        context = contexts.get(bundle.context.name)
        for tool in bundle.tools:
            owner = next((t for t in tools if t["name"] == tool.name), None)
            if (bundle.context.name, tool.name) in unsavable and (
                owner is None
                or context is None
                or owner["context_id"] != context["id"]
                or any(owner[key] != value for key, value in _tool_body(tool).items())
            ):
                problems.append(
                    f"Tool {tool.name} fails validation; the server keeps such a Tool only "
                    "disabled and unchanged, so fix it before importing it here."
                )
                continue
            if owner is None:
                continue
            if context is None or owner["context_id"] != context["id"]:
                problems.append(
                    f"Tool {tool.name} belongs to context "
                    f"{context_names.get(owner['context_id'], owner['context_id'])} on the server."
                )
            elif (owner.get("metric_binding") or None) != (
                tool.metric_binding.model_dump(mode="json") if tool.metric_binding else None
            ):
                problems.append(
                    f"Tool {tool.name}: metric_binding cannot change in place; delete the Tool "
                    "on the server or give the new one another name."
                )
    if problems:
        raise RemoteError("Import conflicts with the server:\n  " + "\n  ".join(problems))


def _context_body(context: dict[str, Any]) -> dict[str, Any]:
    return {
        key: context[key]
        for key in ("name", "dialect", "timezone", "allow_generated_sql", "definition")
    }


def _unexpected(error: Exception) -> str:
    detail = str(error).splitlines()[0][:200] if str(error) else ""
    return (
        f"Unexpected API response ({type(error).__name__}: {detail}); is --api-url a Sidewit "
        "server of the same version?"
    )


async def _get(client: httpx.AsyncClient, path: str) -> list[dict[str, Any]]:
    items = (await _send(client, "GET", path)).get("items")
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise RemoteError(f"GET {path}: unexpected response; is --api-url the Sidewit API?")
    return items


async def _send(
    client: httpx.AsyncClient, method: str, path: str, body: dict[str, Any] | None = None
) -> dict[str, Any]:
    response = await client.request(method, path, json=body)
    if response.is_redirect:
        # Not followed: the API key would go to wherever it points.
        raise RemoteError(
            f"{method} {path}: HTTP {response.status_code} redirect"
            + (f" to {response.headers['location']}" if "location" in response.headers else "")
            + "; point --api-url at the server's final address (for example https://)"
        )
    if response.status_code >= 400:
        try:
            error = response.json()
            detail = f"{error.get('error')}: {error.get('message')}"
            if errors := error.get("details", {}).get("validation_errors"):
                detail += " " + "; ".join(f"{e.get('code')} {e.get('message')}" for e in errors)
        except (ValueError, AttributeError):
            detail = response.text[:200]
        raise RemoteError(f"{method} {path}: HTTP {response.status_code} {detail}")
    if not response.content:
        return {}
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise RemoteError(
            f"{method} {path}: the response is not a JSON object; is --api-url the Sidewit API?"
        )
    return data
