"""sidewit: keep Contexts and saved Tools as reviewable files.

    sidewit validate ./sidewit-config
    sidewit export ./sidewit-config --api-url http://localhost:8000 [--context NAME ...]
    sidewit import ./sidewit-config --api-url http://localhost:8000 [--dry-run] [--prune]

validate needs no server or LLM (use it in CI). export and import use the public API with
SIDEWIT_API_KEY or --api-key. Exit codes: 0 success, 1 validation findings, conflicts or API
errors, 2 usage, connection or file errors.
"""

import argparse
import asyncio
import os
import sys
from pathlib import Path

import httpx

from sidewit.bundle.checks import Finding, check_bundle
from sidewit.bundle.files import BundleError, ContextBundle, load_bundle, write_bundle
from sidewit.bundle.remote import RemoteError, export_bundles, import_bundles, invalid_tools
from sidewit.cli_args import api_url, positive_timeout
from sidewit.security import redact


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sidewit", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    validate = sub.add_parser("validate", help="check a bundle offline (no server, no LLM)")
    validate.add_argument("bundle", type=Path)
    validate.add_argument("--strict", action="store_true", help="fail on warnings too")

    for name, help_text in (
        ("export", "write a server's Contexts and Tools to a bundle"),
        ("import", "apply a bundle to a server"),
    ):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("bundle", type=Path)
        command.add_argument("--api-url", type=api_url, default="http://localhost:8000")
        command.add_argument("--api-key", default=os.environ.get("SIDEWIT_API_KEY"))
        command.add_argument("--timeout", type=positive_timeout, default=60.0)
        command.add_argument(
            "--context", action="append", dest="contexts", help="only this Context (repeatable)"
        )
        if name == "import":
            command.add_argument("--dry-run", action="store_true", help="show changes only")
            command.add_argument(
                "--prune",
                action="store_true",
                help="delete Tools of bundled Contexts that the bundle does not list",
            )
    args = parser.parse_args(argv)

    try:
        if args.command == "validate":
            return _validate(args)
        return asyncio.run(_remote(args))
    except (BundleError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except httpx.HTTPError as e:
        print(f"error: API request failed ({type(e).__name__})", file=sys.stderr)
        return 2
    except RemoteError as e:
        print(f"error: {redact(str(e), [getattr(args, 'api_key', None)])}", file=sys.stderr)
        return 1


def _validate(args: argparse.Namespace) -> int:
    bundles = load_bundle(args.bundle)
    findings = check_bundle(bundles)
    _print_findings(findings)
    errors = [f for f in findings if f.severity == "error"]
    warnings = [f for f in findings if f.severity == "warning"]
    tools = sum(len(b.tools) for b in bundles)
    print(f"{len(bundles)} contexts, {tools} tools: {len(errors)} errors, {len(warnings)} warnings")
    return 1 if errors or (args.strict and warnings) else 0


async def _remote(args: argparse.Namespace) -> int:
    if args.api_key and not (args.api_key.isascii() and args.api_key.isprintable()):
        raise BundleError("the API key must be printable ASCII")
    headers = {"Authorization": f"Bearer {args.api_key}"} if args.api_key else {}
    async with httpx.AsyncClient(
        base_url=args.api_url.rstrip("/") + "/api/v1", headers=headers, timeout=args.timeout
    ) as client:
        if args.command == "export":
            bundles = await export_bundles(client, args.contexts)
            written = write_bundle(args.bundle, bundles, remove_missing=args.contexts is None)
            tools = sum(len(b.tools) for b in bundles)
            print(f"exported {len(bundles)} contexts, {tools} tools ({len(written)} files)")
            return 0
        bundles = _selected(load_bundle(args.bundle), args.contexts)
        # The server would reject an invalid file; stop before any write instead.
        findings = check_bundle(bundles)
        errors = [f for f in findings if f.severity == "error"]
        if errors:
            _print_findings(errors)
            print(f"not imported: {len(errors)} errors", file=sys.stderr)
            return 1
        unsavable = [f for f in findings if f.unsavable is not None]
        _print_findings(unsavable)  # why such a Tool can only stay as the server has it
        prefix = "would " if args.dry_run else ""
        actions = await import_bundles(
            client,
            bundles,
            prune=args.prune,
            dry_run=args.dry_run,
            report=lambda action: print(prefix + action.describe(), flush=True),
            unsavable=frozenset(f.unsavable for f in unsavable if f.unsavable is not None),
        )
        verb = "would apply" if args.dry_run else "applied"
        print(f"{verb} {len(actions)} changes" if actions else "already up to date")
        if args.dry_run:
            return 0
        for name in await invalid_tools(client, bundles):
            # Not an import failure: these are Tools the bundle does not list.
            print(
                f"warning: {name}: enabled but invalid on the server; fix, disable or --prune it",
                file=sys.stderr,
            )
        return 0


def _selected(bundles: list[ContextBundle], names: list[str] | None) -> list[ContextBundle]:
    if names is None:
        return bundles
    missing = sorted(set(names) - {b.context.name for b in bundles})
    if missing:
        raise BundleError(f"not in the bundle: {', '.join(missing)}")
    return [b for b in bundles if b.context.name in names]


def _print_findings(findings: list[Finding]) -> None:
    for finding in findings:
        print(f"{finding.severity}: {finding.path}: {finding.code}: {finding.message}")


if __name__ == "__main__":
    sys.exit(main())
