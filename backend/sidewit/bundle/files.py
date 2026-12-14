"""Bundle layout: one directory per Context, one YAML file per Tool.

    <bundle>/<context-dir>/context.yaml
    <bundle>/<context-dir>/tools/<tool-name>.yaml

IDs, versions, timestamps and validation results are environment-specific and are not
stored. Names identify Contexts and Tools; directory names are only for people.
"""

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from sidewit.domain.context import ContextDefinition
from sidewit.domain.dialect import Dialect
from sidewit.domain.metric import MetricBinding
from sidewit.domain.tool import TOOL_NAME_PATTERN

CONTEXT_FILE = "context.yaml"
TOOLS_DIR = "tools"


class BundleError(Exception):
    """A bundle that cannot be read or written; the message names the file."""


class BundleContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    dialect: Dialect
    timezone: str = "UTC"
    allow_generated_sql: bool = True
    definition: ContextDefinition = ContextDefinition()

    @field_validator("name")
    @classmethod
    def _trimmed(cls, value: str) -> str:
        if value != value.strip() or not value:
            raise ValueError("name must be nonblank without surrounding whitespace")
        return value

    @field_validator("timezone")
    @classmethod
    def _timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise ValueError(f"unknown IANA timezone: {value}") from e
        return value


class BundleTool(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=TOOL_NAME_PATTERN)
    description: str = Field(min_length=1)
    enabled: bool = True
    input_schema: dict[str, Any]
    statement: str = Field(min_length=1)
    metric_binding: MetricBinding | None = None

    @field_validator("description")
    @classmethod
    def _strip(cls, value: str) -> str:
        # The API stores descriptions stripped; compare and validate the same text.
        value = value.strip()
        if not value:
            raise ValueError("description must not be blank")
        return value


@dataclass
class ContextBundle:
    context: BundleContext
    tools: list[BundleTool] = field(default_factory=list)
    directory: Path | None = None  # where it was read from


def load_bundle(root: Path) -> list[ContextBundle]:
    """Every `<dir>/context.yaml` under root with its tools, sorted by Context name."""
    if not root.is_dir():
        raise BundleError(f"{root}: not a directory")
    bundles = []
    seen: dict[str, Path] = {}
    for context_file in sorted(root.glob(f"*/{CONTEXT_FILE}")):
        directory = context_file.parent
        _no_links(directory)
        context = _parse(context_file, BundleContext)
        if context.name in seen:
            raise BundleError(
                f"{directory}: context {context.name!r} is also in {seen[context.name]}"
            )
        seen[context.name] = directory
        if stray := sorted((directory / TOOLS_DIR).glob("*.yml")):
            # Ignoring it would let --prune delete that Tool from the server.
            raise BundleError(f"{stray[0]}: Tool files must end in .yaml")
        tools = []
        for tool_file in sorted((directory / TOOLS_DIR).glob("*.yaml")):
            tool = _parse(tool_file, BundleTool)
            if tool_file.stem != tool.name:
                raise BundleError(f"{tool_file}: file name must be {tool.name}.yaml")
            tools.append(tool)
        bundles.append(ContextBundle(context, tools, directory))
    if not bundles:
        raise BundleError(f"{root}: no */{CONTEXT_FILE} found")
    return sorted(bundles, key=lambda b: b.context.name)


def write_bundle(
    root: Path, bundles: list[ContextBundle], *, remove_missing: bool = True
) -> list[Path]:
    """Writes the bundles. With remove_missing (a full export), also removes the files of
    Contexts and Tools that no longer exist; a partial export leaves other Contexts alone.
    Only context.yaml and tools/*.yaml are managed; other files are left alone. A bundle
    with an unreadable context.yaml, a symlink or a repeated Context name is not touched.
    Returns the paths written."""
    root.mkdir(parents=True, exist_ok=True)
    existing: dict[str, Path] = {}
    used = {child.name for child in root.iterdir()}  # never reuse any existing directory
    for context_file in sorted(root.glob(f"*/{CONTEXT_FILE}")):
        _no_links(context_file.parent)
        name = _parse(context_file, BundleContext).name  # BundleError: fix the file first
        if name in existing:
            raise BundleError(
                f"{context_file.parent}: context {name!r} is also in {existing[name]}"
            )
        existing[name] = context_file.parent
    written: list[Path] = []
    for bundle in sorted(bundles, key=lambda b: b.context.name):
        directory = existing.pop(bundle.context.name, None)
        if directory is None:
            directory = root / _directory_name(bundle.context.name, used)
            used.add(directory.name)
        tools_dir = directory / TOOLS_DIR
        tools_dir.mkdir(parents=True, exist_ok=True)
        written.append(_dump(directory / CONTEXT_FILE, bundle.context))
        names = set()
        for tool in sorted(bundle.tools, key=lambda t: t.name):
            written.append(_dump(tools_dir / f"{tool.name}.yaml", tool))
            names.add(tool.name)
        for stale in tools_dir.glob("*.yaml"):
            if stale.stem not in names:
                stale.unlink()
    if remove_missing:
        for directory in existing.values():  # Contexts that no longer exist
            (directory / CONTEXT_FILE).unlink()
            for stale in (directory / TOOLS_DIR).glob("*.yaml"):
                stale.unlink()
    return written


def _no_links(directory: Path) -> None:
    for path in [directory, directory / CONTEXT_FILE, directory / TOOLS_DIR]:
        if path.is_symlink():
            raise BundleError(f"{path}: symlinks are not supported in a bundle")
    tools = directory / TOOLS_DIR
    if tools.is_dir():
        for path in tools.iterdir():
            if path.is_symlink():
                raise BundleError(f"{path}: symlinks are not supported in a bundle")


def _directory_name(name: str, used: set[str]) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-")
    if not slug or slug in used or slug.startswith("."):
        slug = f"{slug or 'context'}-{hashlib.sha1(name.encode()).hexdigest()[:8]}"
    return slug


def _parse(path: Path, model: type[BaseModel]) -> Any:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        return model.model_validate(data)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
        raise BundleError(f"{path}: {type(e).__name__}: {e}") from None
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in error['loc']) or '(file)'}: {error['msg']}"
            for error in e.errors()
        )
        raise BundleError(f"{path}: {problems}") from None


class _Dumper(yaml.SafeDumper):
    pass


def _str(dumper: yaml.SafeDumper, value: str) -> yaml.Node:
    # SQL and long descriptions read best (and diff line by line) as literal blocks.
    style = "|" if "\n" in value and not value.endswith((" ", "\t")) else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_Dumper.add_representer(str, _str)


def _dump(path: Path, model: BaseModel) -> Path:
    data = model.model_dump(mode="json", by_alias=True, exclude_defaults=False)
    if isinstance(model, BundleTool) and data.get("metric_binding") is None:
        data.pop("metric_binding")
    text = yaml.dump(data, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=100)
    path.write_text(text, encoding="utf-8")
    return path
