"""Offline bundle validation: the checks the API runs on save, without a server or LLM."""

from dataclasses import dataclass

from sidewit.bundle.files import CONTEXT_FILE, TOOLS_DIR, ContextBundle
from sidewit.domain.context import check_context_size, definition_issues, generation_issues
from sidewit.store import ContextRecord
from sidewit.tools.service import validate_tool


@dataclass(frozen=True)
class Finding:
    path: str  # bundle-relative file
    severity: str  # error | warning
    code: str
    message: str
    # Set for a disabled Tool that fails validation: (context, tool). Such a Tool is how the
    # server parks one a Context change broke, so an export of it must validate; only an
    # import that would have to save it fails (see remote.import_bundles).
    unsavable: tuple[str, str] | None = None


def check_bundle(bundles: list[ContextBundle]) -> list[Finding]:
    findings: list[Finding] = []
    context_names: dict[str, str] = {}
    tool_names: dict[str, str] = {}
    for bundle in bundles:
        base = bundle.directory.name if bundle.directory is not None else bundle.context.name
        context_path = f"{base}/{CONTEXT_FILE}"

        def add(path: str, severity: str, code: str, message: str) -> None:
            findings.append(Finding(path, severity, code, message))

        name = bundle.context.name
        if name in context_names:
            add(
                context_path,
                "error",
                "duplicate_context",
                f"Also defined in {context_names[name]}.",
            )
        context_names.setdefault(name, context_path)
        definition = bundle.context.definition
        try:
            check_context_size(definition)
        except ValueError as e:
            add(context_path, "error", "context_too_large", str(e))
        context_issues = definition_issues(definition) + generation_issues(
            definition, bundle.context.allow_generated_sql
        )
        for issue in context_issues:
            add(context_path, "error", issue.code, _with_ref(issue.message, issue.ref))
        if context_issues:
            continue  # Tool checks against an invalid Context would only repeat its errors.

        record = ContextRecord(
            name=name,
            dialect=bundle.context.dialect,
            timezone=bundle.context.timezone,
            allow_generated_sql=bundle.context.allow_generated_sql,
            definition=definition.to_json(),
        )
        for tool in bundle.tools:
            tool_path = f"{base}/{TOOLS_DIR}/{tool.name}.yaml"
            if tool.name in tool_names:
                add(
                    tool_path,
                    "error",
                    "duplicate_tool",
                    f"Also defined in {tool_names[tool.name]}.",
                )
            tool_names.setdefault(tool.name, tool_path)
            result = validate_tool(
                record, definition, tool.input_schema, tool.statement, tool.metric_binding
            )
            for issue in result.errors:
                message = _with_ref(issue.message, issue.ref)
                if tool.enabled:
                    add(tool_path, "error", issue.code, message)
                else:
                    findings.append(
                        Finding(
                            tool_path,
                            "warning",
                            issue.code,
                            f"{message} (disabled Tool: kept as the server has it; it cannot "
                            "be created or changed until fixed)",
                            unsavable=(name, tool.name),
                        )
                    )
            for issue in result.warnings:
                add(tool_path, "warning", issue.code, _with_ref(issue.message, issue.ref))
    return findings


def _with_ref(message: str, ref: str | None) -> str:
    return f"{message} ({ref})" if ref and ref not in message else message
