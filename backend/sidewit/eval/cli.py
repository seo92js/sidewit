"""sidewit-eval: run a golden suite against a running Sidewit API.

    sidewit-eval run ../evals/commerce --api-url http://localhost:8000 [--out report.json]

The provider and model are whatever the server is configured with (SIDEWIT_LLM_*); the
report records them. Exit code 0 if every case passed, 1 if any case failed, 2 for setup,
connection or report-writing errors (including a server without a configured provider).
"""

import argparse
import asyncio
import os
import sys
from collections import Counter
from pathlib import Path

import httpx
import yaml

from sidewit.cli_args import api_url as _api_url
from sidewit.cli_args import positive_timeout as _timeout
from sidewit.eval.cases import load_suite
from sidewit.eval.runner import MAX_REPEAT, CaseResult, EvalSetupError, SuiteReport, run_suite
from sidewit.security import redact


def _repeat(value: str) -> int:
    try:
        result = int(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError("repeat must be an integer") from e
    if not 1 <= result <= MAX_REPEAT:
        raise argparse.ArgumentTypeError(f"repeat must be between 1 and {MAX_REPEAT}")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sidewit-eval")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run a golden suite")
    run.add_argument("suite", type=Path, help="directory with context.json and cases.yaml")
    run.add_argument("--api-url", type=_api_url, default="http://localhost:8000")
    run.add_argument("--api-key", default=os.environ.get("SIDEWIT_API_KEY"))
    run.add_argument("--case", action="append", dest="cases", help="run only this case id")
    run.add_argument("--out", type=Path, help="write the JSON report here")
    run.add_argument("--timeout", type=_timeout, default=120.0)
    run.add_argument(
        "--repeat",
        type=_repeat,
        default=1,
        help=f"run every case N times (1-{MAX_REPEAT}) and report pass rates",
    )
    run.add_argument("--markdown", type=Path, help="also write a Markdown summary here")
    run.add_argument(
        "--execution-url",
        help="compare result rows in an isolated PostgreSQL _eval database",
    )
    args = parser.parse_args(argv)

    headers = {"Authorization": f"Bearer {args.api_key}"} if args.api_key else {}
    try:
        suite = load_suite(args.suite)
        # Before the (paid) run: a bad report path must not discard finished results.
        for option, path in (("--out", args.out), ("--markdown", args.markdown)):
            _check_writable(option, path)
        report = asyncio.run(_run(args, suite, headers))
    except httpx.HTTPError as e:
        print(f"error: API request failed ({type(e).__name__})", file=sys.stderr)
        return 2
    except (EvalSetupError, OSError, ValueError, yaml.YAMLError) as e:
        print(f"error: {redact(str(e), [args.api_key])}", file=sys.stderr)
        return 2

    print(render(report))
    out_written = args.out is None or _write(args.out, report.model_dump_json(indent=2))
    markdown_written = args.markdown is None or _write(args.markdown, render_markdown(report))
    if args.out and out_written:
        print(f"\nreport: {args.out}")
    if not out_written:
        # Keep the finished run recoverable from the job log.
        print("\nJSON report (not written):")
        print(report.model_dump_json(indent=2))
    if not (out_written and markdown_written):
        return 2
    return 0 if report.failed == 0 else 1


def _check_writable(option: str, path: Path | None) -> None:
    if path is None:
        return
    parent = path.parent
    if path.is_dir():
        raise ValueError(f"{option} {path} is a directory.")
    if not parent.is_dir():
        raise ValueError(f"{option} directory {parent} does not exist.")
    if not os.access(path if path.exists() else parent, os.W_OK):
        raise ValueError(f"{option} {path} is not writable.")


def _write(path: Path, content: str) -> bool:
    try:
        path.write_text(content, encoding="utf-8")
    except OSError as e:
        print(f"error: could not write {path} ({type(e).__name__})", file=sys.stderr)
        return False
    return True


async def _run(args, suite, headers) -> SuiteReport:
    repeat = getattr(args, "repeat", 1)
    async with httpx.AsyncClient(
        base_url=args.api_url.rstrip("/") + "/api/v1", headers=headers, timeout=args.timeout
    ) as client:
        if not getattr(args, "execution_url", None):
            return await run_suite(client, suite, args.cases, repeat=repeat)
        try:
            from sidewit.eval.execution import PostgresExecutionEvaluator
        except ImportError as e:
            raise EvalSetupError(
                "Execution evaluation requires the backend dev dependencies."
            ) from e
        async with PostgresExecutionEvaluator(
            args.execution_url, suite.context.timezone
        ) as execution:
            return await run_suite(client, suite, args.cases, execution, repeat=repeat)


def _header(report: SuiteReport) -> str:
    return (
        f"suite {report.suite} · context v{report.context_version} · "
        f"provider {report.provider} · model {report.model} · prompt {report.prompt_version}"
        + (" · execution rows checked" if report.execution_enabled else "")
        + (f" · {len(report.tools)} saved tools" if report.tools is not None else "")
        + (f" · {report.repeat} runs per case" if report.repeat > 1 else "")
    )


def _actual(case: CaseResult) -> str:
    actual = case.actual_status + (f"/{case.actual_source}" if case.actual_source else "")
    if case.actual_source == "plan" and case.actual_steps:
        actual += f"[{', '.join(case.actual_steps)}]"
    return actual


def _problems(case: CaseResult) -> list[str]:
    return [f"{f.expectation}: {f.detail}" for f in case.failures] + [
        f"validation {e.get('code')}: {e.get('message')}" for e in case.validation_errors
    ]


def _tokens(report: SuiteReport) -> str | None:
    reported = [
        case
        for case in report.cases
        if case.input_tokens is not None and case.output_tokens is not None
    ]
    if not reported:
        return None
    return (
        f"input {sum(case.input_tokens or 0 for case in reported)}, "
        f"output {sum(case.output_tokens or 0 for case in reported)} "
        f"({len(reported)}/{report.total} {'runs' if report.repeat > 1 else 'cases'})"
    )


def _mark(passed: int, runs: int) -> str:
    return "PASS" if passed == runs else "FAIL" if passed == 0 else "FLAKY"


def _grouped(report: SuiteReport) -> list[tuple[str, int, int, list[str], Counter[str]]]:
    """(case id, passed, runs, distinct outcomes, problem counts) in case order."""
    rows = []
    for rate in report.pass_rates:
        runs = [c for c in report.cases if c.id == rate.id]
        outcomes = list(dict.fromkeys(_actual(c) for c in runs))
        problems = Counter(p for c in runs for p in _problems(c))
        rows.append((rate.id, rate.passed, rate.runs, outcomes, problems))
    return rows


def render(report: SuiteReport) -> str:
    lines = [_header(report), ""]
    width = max((len(c.id) for c in report.cases), default=10)
    if report.repeat == 1:
        for case in report.cases:
            mark = "PASS" if case.passed else "FAIL"
            actual = _actual(case)
            status = actual if case.passed else f"{actual} (expected {case.expected_status})"
            actual_rows = case.execution.actual_row_count if case.execution else None
            rows = f"  rows={actual_rows}" if actual_rows is not None else ""
            lines.append(f"{mark}  {case.id:<{width}}  {status}  {case.generation_id or '-'}{rows}")
            lines += [f"      ✗ {problem}" for problem in _problems(case)]
        lines += ["", f"{report.passed}/{report.total} passed, {report.failed} failed"]
    else:
        for case_id, passed, runs, outcomes, problems in _grouped(report):
            mark = _mark(passed, runs)
            lines.append(f"{mark:<5}  {passed}/{runs}  {case_id:<{width}}  {' | '.join(outcomes)}")
            lines += [f"      ✗ {count}× {problem}" for problem, count in problems.most_common()]
        stable = sum(1 for _, passed, runs, _, _ in _grouped(report) if passed == runs)
        lines += [
            "",
            f"{report.passed}/{report.total} runs passed; "
            f"{stable}/{len(report.pass_rates)} cases passed every run",
        ]
    if (tokens := _tokens(report)) is not None:
        lines.append(f"reported tokens: {tokens}")
    return "\n".join(lines)


def render_markdown(report: SuiteReport) -> str:
    """A table for a pull request or a GitHub Actions job summary."""

    def cell(text: str) -> str:
        for raw, safe in (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"), ("|", "\\|")):
            text = text.replace(raw, safe)
        return " ".join(text.split())

    stable = sum(1 for rate in report.pass_rates if rate.passed == rate.runs)
    lines = [
        f"### {report.suite}: {stable}/{len(report.pass_rates)} cases passed every run",
        "",
        f"`{report.provider}` · `{report.model}` · prompt `{report.prompt_version}` · "
        f"{report.repeat} run{'s' if report.repeat > 1 else ''} per case · "
        f"{report.passed}/{report.total} runs passed"
        + (" · execution rows checked" if report.execution_enabled else ""),
        "",
        "| Result | Passed | Case | Outcomes | Most frequent problem |",
        "|---|---:|---|---|---|",
    ]
    for case_id, passed, runs, outcomes, problems in _grouped(report):
        top = problems.most_common(1)
        problem = f"{top[0][1]}× {top[0][0]}" if top else ""
        lines.append(
            f"| {_mark(passed, runs)} | {passed}/{runs} | `{case_id}` | "
            f"{cell(' / '.join(outcomes))} | {cell(problem)} |"
        )
    if (tokens := _tokens(report)) is not None:
        lines += ["", f"Reported tokens: {tokens}."]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    sys.exit(main())
