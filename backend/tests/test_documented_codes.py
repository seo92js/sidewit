"""The documentation names every code a program can receive: of errors, of validation issues and
of warnings. The codes are read from the source, from every place that gives one."""

import ast
import os
import re
from pathlib import Path

import sidewit

PACKAGE = Path(sidewit.__file__).parent
DOCS = Path(os.environ.get("SIDEWIT_DOCS_DIR", Path(__file__).parents[2] / "docs"))
# How a code is named where it is passed on: Issue(code=...), SidewitError(status, error, ...)
# and their helpers, and the body {"error": ...}.
CODE = {"code", "error"}

type Function = ast.FunctionDef | ast.AsyncFunctionDef
type Parameter = tuple[str, ast.expr | None]


def parameters(function: Function) -> list[Parameter]:
    found = [(a.arg, a.annotation) for a in function.args.posonlyargs + function.args.args]
    return found[1:] if found and found[0][0] in {"self", "cls"} else found


def code_position(definition: Function | ast.ClassDef) -> int | None:
    """Which argument of a function, or of a class, is a code."""
    if not isinstance(definition, ast.ClassDef):
        taken = parameters(definition)
    elif init := [
        node
        for node in definition.body
        if isinstance(node, ast.FunctionDef) and node.name == "__init__"
    ]:
        return code_position(init[0])
    else:
        taken = [
            (ast.unparse(node.target), node.annotation)
            for node in definition.body
            if isinstance(node, ast.AnnAssign)
        ]
    for position, (name, annotation) in enumerate(taken):
        if name in CODE and isinstance(annotation, ast.Name) and annotation.id == "str":
            return position
    return None


class Codes(ast.NodeVisitor):
    """The codes given in one module. A call is read by the definition it names, one of this
    module before one of another."""

    def __init__(self, path: Path, positions: dict[str, int | None]) -> None:
        self.path, self.positions = path, positions
        self.functions: list[Function] = []
        self.found: dict[str, str] = {}

    def visit_FunctionDef(self, node: Function) -> None:
        self.functions.append(node)
        self.generic_visit(node)
        self.functions.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node: ast.Call) -> None:
        name = node.func.attr if isinstance(node.func, ast.Attribute) else ast.unparse(node.func)
        if (position := self.positions.get(name)) is not None:
            by_name = [k.value for k in node.keywords if k.arg in CODE]
            for given in by_name or node.args[position : position + 1]:
                self.read(given)
        self.generic_visit(node)

    def visit_Dict(self, node: ast.Dict) -> None:
        for key, value in zip(node.keys, node.values, strict=True):
            if isinstance(key, ast.Constant) and key.value == "error":
                self.read(value)
        self.generic_visit(node)

    def read(self, given: ast.expr) -> None:
        place = f"{self.path.relative_to(PACKAGE.parent)}:{given.lineno}"
        match given:
            case ast.Constant(value=str(code)):
                self.found[code] = place
            case ast.IfExp(body=body, orelse=other):
                self.read(body)
                self.read(other)
            case ast.Attribute(attr=attr) if attr in CODE:
                pass  # of an issue or error that is read where it is made
            case ast.Name(id=name):
                if any(name == taken for f in self.functions for taken, _ in parameters(f)):
                    return  # read at the calls of this function
                values = self.assigned(name)
                assert values, f"{place}: no value found for '{name}'"
                for value in values:
                    self.read(value)
            case _:
                raise AssertionError(f"{place}: write the code out, so that it can be found")

    def assigned(self, name: str) -> list[ast.expr]:
        """What the enclosing function sets a variable to: `a = x` and `a, b = x, y`."""
        found = []
        for node in ast.walk(self.functions[-1]):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    pairs = [(target, node.value)]
                    if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                        pairs = list(zip(target.elts, node.value.elts, strict=True))
                    found += [v for t, v in pairs if isinstance(t, ast.Name) and t.id == name]
        return found


def test_every_code_is_documented():
    modules = {path: ast.parse(path.read_text()) for path in sorted(PACKAGE.rglob("*.py"))}
    defined = {
        path: {
            node.name: code_position(node)
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
        }
        for path, tree in modules.items()
    }
    everywhere = {
        name: position
        for definitions in defined.values()
        for name, position in definitions.items()
        if position is not None
    }
    found: dict[str, str] = {}
    for path, tree in modules.items():
        codes = Codes(path, everywhere | defined[path])
        codes.visit(tree)
        found |= codes.found

    some = {"unknown_field", "context_changed", "ignored_statement", "not_found", "duplicate_tool"}
    assert some <= found.keys()
    # The codes that only logs have are in OBSERVABILITY.md.
    documents = [(DOCS / name).read_text() for name in ("SPEC.md", "OBSERVABILITY.md")]
    documented = set(re.findall(r"`([a-z_]+)`", "\n".join(documents)))
    assert {code: place for code, place in found.items() if code not in documented} == {}
