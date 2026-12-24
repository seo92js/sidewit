"""YAML for files people review: config bundles and evaluation suites.

A reviewer must read the value the program uses. PyYAML follows YAML 1.1, where unquoted `NO`
is false, `010` is 8, `12:30` is 750 and `2024-01-01` is a date object, so scalars are read
with the YAML 1.2 core schema instead: booleans are only `true` and `false`, numbers are
decimal (or `0x`/`0o`), and anything else is the text as written. Repeated keys (PyYAML keeps
the last), aliases (a few hundred bytes can take minutes to expand) and merge keys (`<<`) are
rejected.
"""

import re
from typing import Any

import yaml
from yaml.composer import ComposerError
from yaml.constructor import ConstructorError
from yaml.events import AliasEvent
from yaml.nodes import MappingNode, Node, ScalarNode

_TAG = "tag:yaml.org,2002:"
# YAML 1.2 core schema (section 10.3.2): tag, pattern, the characters a match can start with.
_CORE_SCHEMA = [
    (_TAG + "null", r"~|null|Null|NULL|", ["~", "n", "N", ""]),
    (_TAG + "bool", r"true|True|TRUE|false|False|FALSE", list("tTfF")),
    (_TAG + "int", r"[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+", list("-+0123456789")),
    (
        _TAG + "float",
        r"[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?"
        r"|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN)",
        list("-+.0123456789"),
    ),
    (_TAG + "merge", r"<<", ["<"]),  # not in the core schema; recognised to reject it
]


class StrictLoader(yaml.SafeLoader):
    yaml_implicit_resolvers: dict[str, list[tuple[str, re.Pattern[str]]]] = {}

    def compose_node(self, parent: Node | None, index: Any) -> Node | None:
        if self.check_event(AliasEvent):
            event = self.peek_event()
            raise ComposerError(
                None, None, "aliases (*name) are not supported in this file", event.start_mark
            )
        return super().compose_node(parent, index)

    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[Any] = set()
        for key_node, _ in node.value:
            if key_node.tag == _TAG + "merge":
                raise ConstructorError(
                    None,
                    None,
                    "merge keys (<<) are not supported in this file",
                    key_node.start_mark,
                )
            key = self.construct_object(key_node, deep=True)
            try:
                duplicate = key in seen
            except TypeError:  # an unhashable key; the base class reports it
                break
            if duplicate:
                raise ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found duplicate key {key!r}",
                    key_node.start_mark,
                )
            seen.add(key)
        return super().construct_mapping(node, deep)

    def construct_core_int(self, node: ScalarNode) -> int:
        text = self.construct_scalar(node)
        return int(text, 0) if text.startswith(("0x", "0o")) else int(text)

    def construct_core_float(self, node: ScalarNode) -> float:
        # Python spells the special values without YAML's dot: inf, nan.
        return float(re.sub(r"\.(?=[in])", "", self.construct_scalar(node).lower()))


StrictLoader.add_constructor(_TAG + "int", StrictLoader.construct_core_int)
StrictLoader.add_constructor(_TAG + "float", StrictLoader.construct_core_float)


class _Dumper(yaml.SafeDumper):
    # SafeDumper quotes text that YAML 1.1 would read as something else (`NO`), for reviewers'
    # other tools. The core schema added below also quotes what StrictLoader would (`1e3`).
    def ignore_aliases(self, data: Any) -> bool:
        return True  # never write an alias (&id001 / *id001): StrictLoader rejects them


for _tag, _pattern, _first in _CORE_SCHEMA:
    for _class in (StrictLoader, _Dumper):
        _class.add_implicit_resolver(_tag, re.compile(rf"^(?:{_pattern})$"), _first)

# YAML line breaks besides \n: in a plain or block scalar they come back as \n or a space.
_OTHER_BREAKS = ("\x85", "\u2028", "\u2029", "\r")


def _str(dumper: yaml.SafeDumper, value: str) -> yaml.Node:
    # SQL and long descriptions read best (and diff line by line) as literal blocks.
    if any(c in value for c in _OTHER_BREAKS):
        style = '"'  # escaped, so they survive a round trip
    elif "\n" in value and not value.endswith((" ", "\t")):
        style = "|"
    else:
        style = None
    return dumper.represent_scalar(_TAG + "str", value, style=style)


_Dumper.add_representer(str, _str)


def load_yaml(text: str) -> Any:
    return yaml.load(text, Loader=StrictLoader)  # noqa: S506 - StrictLoader is a SafeLoader


def dump_yaml(data: Any) -> str:
    """Text load_yaml reads back as the same data."""
    return yaml.dump(data, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=100)
