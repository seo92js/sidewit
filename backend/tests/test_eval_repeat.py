"""Repeated evaluation runs: pass rates, grouped output and Markdown summaries."""

import argparse

import pytest

from sidewit.eval import cli
from sidewit.eval.runner import MAX_REPEAT, EvalSetupError, run_suite
from tests.test_eval_api import eval_client as eval_client
from tests.test_eval_api import install_provider as install_provider
from tests.test_eval_tools import call, selection
from tests.test_eval_tools import tool_suite as tool_suite

CASES = ["tool_seoul_member_count", "tool_optional_input_omitted"]


def good_seoul():
    return selection(call("member_count_by_city", city="서울"))


def good_total():
    return selection(call("paid_revenue"))


def wrong_total():
    return selection(call("paid_revenue", city="서울"))


async def test_repeat_runs_the_whole_suite_and_reports_pass_rates(
    eval_client, tool_suite, install_provider
):
    provider = install_provider(
        good_seoul(), good_total(), good_seoul(), wrong_total(), good_seoul(), good_total()
    )
    report = await run_suite(eval_client, tool_suite, CASES, repeat=3)
    assert len(provider.calls) == 6
    assert [(c.id, c.run) for c in report.cases] == [
        (case_id, run) for run in (1, 2, 3) for case_id in CASES
    ]
    assert (report.repeat, report.total, report.passed, report.failed) == (3, 6, 5, 1)
    assert [(r.id, r.passed, r.runs) for r in report.pass_rates] == [
        ("tool_seoul_member_count", 3, 3),
        ("tool_optional_input_omitted", 2, 3),
    ]
    assert report.prompt_version == "tool_plan_v6"

    text = cli.render(report)
    assert "3 runs per case" in text
    assert "PASS   3/3  tool_seoul_member_count" in text
    assert "FLAKY  2/3  tool_optional_input_omitted" in text
    assert "1× steps[0].argument_sources: step_1: city: expected omitted, got provided" in text
    assert "5/6 runs passed; 1/2 cases passed every run" in text

    markdown = cli.render_markdown(report)
    assert markdown.startswith("### tool-workshops: 1/2 cases passed every run")
    assert "| FLAKY | 2/3 | `tool_optional_input_omitted` | ok/plan[tool:paid_revenue] |" in (
        markdown
    )
    assert "1× steps[0].argument_sources: step_1: city: expected omitted, got provided |" in (
        markdown
    )


async def test_single_run_output_is_unchanged(eval_client, tool_suite, install_provider):
    install_provider(good_seoul())
    report = await run_suite(eval_client, tool_suite, CASES[:1])
    text = cli.render(report)
    assert text.splitlines()[2].startswith("PASS  tool_seoul_member_count  ok/plan[")
    assert "1/1 passed, 0 failed" in text
    assert "runs per case" not in text
    assert "| PASS | 1/1 | `tool_seoul_member_count` |" in cli.render_markdown(report)


async def test_markdown_escapes_table_separators(eval_client, tool_suite, install_provider):
    install_provider(wrong_total())
    report = await run_suite(eval_client, tool_suite, CASES[1:])
    report.cases[0].failures[0].detail = "a | b\nc"
    assert "a \\| b c" in cli.render_markdown(report)


@pytest.mark.parametrize("repeat", [0, MAX_REPEAT + 1])
async def test_repeat_bounds(eval_client, tool_suite, repeat):
    with pytest.raises(EvalSetupError, match="repeat must be between"):
        await run_suite(eval_client, tool_suite, CASES, repeat=repeat)
    with pytest.raises(argparse.ArgumentTypeError):
        cli._repeat(str(repeat))
    with pytest.raises(argparse.ArgumentTypeError):
        cli._repeat("two")


async def test_token_label_and_markdown_html_escaping(eval_client, tool_suite, install_provider):
    install_provider(wrong_total())
    report = await run_suite(eval_client, tool_suite, CASES[1:])
    report.cases[0].input_tokens, report.cases[0].output_tokens = 3, 2
    assert "reported tokens: input 3, output 2 (1/1 cases)" in cli.render(report)
    report.cases[0].failures[0].detail = "x < 1 & y > 2\r\nz"
    assert "x &lt; 1 &amp; y &gt; 2 z" in cli.render_markdown(report)
