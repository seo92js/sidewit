"""Generate-only check: values written in the user's request must be named parameters.

Conservative text matching, not semantic validation. A literal is reported only when its
exact text appears in the request, is not part of a date/duration expression there ("1월",
"30 days" are periods, resolved into date parameters), and is not a context constant. A
constant is known structurally (a Rule condition or metric fixed filter on that field) or,
for prose-only rules, by being mentioned in a Rule or description. It never rewrites SQL
and never runs for manually authored Tools.
"""

import functools
import re
from collections.abc import Collection, Iterable

from sqlglot import exp

from sidewit.domain.context import ContextDefinition
from sidewit.domain.issue import Issue

# A number followed by a unit of time is a date or duration. In Korean the unit is a word with
# its endings, which are a closed set ("30일간의", "1월부터"); any other text after it makes
# another word: "5 주문" is five orders, "10 초과" more than ten.
_KOREAN_UNIT = "년(?:대생|[대생반])?|개년|분기|개월|달반?|월|주일|주|일|시간대?|시반?|분|초"
_KOREAN_ENDING = (
    "간|째|차|치|분|달|자|말|초|중순|중|하순|상순|경|쯤|가량|정도|씩|짜리|"
    "이전|이후|전|후|뒤|이내|내|안|동안|사이|이상|이하|미만|초과|"
    "은|는|엔|이|가|을|를|의|에|에서|와|과|도|이나|나|이랑|랑|만|로|으로|부터|까지|보다|마다"
)
_ENGLISH_UNIT = "years?|quarters?|months?|weeks?|days?|hours?|minutes?|seconds?"
_DATE_UNIT = re.compile(
    rf"\s*(?!초과)(?:{_KOREAN_UNIT})(?:(?:{_KOREAN_ENDING})+인?)?(?![가-힣])"
    rf"|[\s-]*(?:{_ENGLISH_UNIT})\b",
    re.IGNORECASE,
)


def request_literal_issues(
    data: Iterable[tuple[exp.Expression, str]],
    definition: ContextDefinition,
    question: str,
    constant_literals: Collection[int],
) -> list[Issue]:
    """`data`: literals used as values, each with the ref it is compared against.
    `constant_literals`: ids of literals matched to a registered constant on their field."""
    documented = documented_texts(definition)
    issues: dict[str, Issue] = {}
    for node, ref in data:
        literal = node.this if isinstance(node, exp.Neg) else node
        value = ("-" if literal is not node else "") + literal.this
        if not literal.this or id(literal) in constant_literals:
            continue
        if not _requested(value, question, numeric=literal.is_number):
            continue
        if any(mentioned(value, text) for text in documented):
            continue
        issues.setdefault(
            ref,
            Issue(
                code="request_value_literal",
                message="A value explicitly written in the user request must use a named "
                "parameter instead of a SQL literal. Keep context/Business Rule constants "
                "literal.",
                ref=ref,
            ),
        )
    return list(issues.values())


def _requested(value: str, question: str, *, numeric: bool) -> bool:
    for match in _pattern(value).finditer(question):
        if numeric and _DATE_UNIT.match(question, match.end()):
            continue
        return True
    return False


def documented_texts(definition: ContextDefinition) -> list[str]:
    """The Context's prose about its data, which may spell stored values."""
    texts = [rule.text for rule in definition.rules]
    for resource in definition.resources:
        texts += [d for d in (resource.description, *(f.description for f in resource.fields)) if d]
    return texts


def mentioned(value: str, text: str) -> bool:
    """Whether `text` contains `value` as whole words, in any case."""
    return _pattern(value, ignore_case=True).search(text) is not None


@functools.lru_cache(maxsize=1024)
def _pattern(value: str, ignore_case: bool = False) -> re.Pattern[str]:
    # ASCII boundaries: 30 does not match inside 300, 1.30 or -30, US not inside USER. Korean or
    # Japanese suffixes ("서울지역") need no whitespace.
    before = r"(?<![A-Za-z0-9_.+-])" if value[:1].isdigit() else r"(?<![A-Za-z0-9_])"
    return re.compile(
        before + re.escape(value) + r"(?![A-Za-z0-9_]|\.[0-9])",
        re.IGNORECASE if ignore_case else 0,
    )
