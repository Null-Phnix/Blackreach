"""Caller-set completion criteria and their versioned, immutable checkpoint representation."""

import json
from dataclasses import asdict, dataclass, fields, replace
from typing import Any, Iterable

from blackreach.artifact_requirements import ArtifactRequirement, artifact_requirement_for_goal
from blackreach.goal_items import FileItem
from blackreach.goal_progress import Missing, SavedFile, still_missing
from blackreach.goal_requirements import GoalRequirements, requirements_for

_MAX_LISTED = 20


def _count(name: str, value: object, *, allow_zero: bool = False) -> None:
    if type(value) is not int or value < (0 if allow_zero else 1):
        raise ValueError(f"{name} must be a {'non-negative' if allow_zero else 'positive'} integer")


def _with_count(items: tuple[FileItem, ...], count: int) -> tuple[FileItem, ...]:
    """Let an explicit number from the caller replace the number read from the goal."""
    total = sum(item.minimum for item in items)
    if len(items) == 1 or total == count:
        settled = [replace(item, exact=True) for item in items]
        return (replace(settled[0], minimum=count),) if len(items) == 1 else tuple(settled)
    formats = [item.types for item in items]
    # A format counts for the extra or merged files only when every item names one.
    types = tuple(dict.fromkeys(kind for kinds in formats for kind in kinds)) if all(formats) else ()
    if total < count:
        extra = FileItem(count - total, types=types, text="the caller's own count")
        return (*(replace(item, exact=True) for item in items), extra)
    named = [item.names for item in items]
    names = tuple(name for group in named for name in group) if all(named) else ()
    return (FileItem(count, types=types, names=names, text="the caller's own count"),)


@dataclass(frozen=True)
class RunRequirements:
    """Additional evidence the caller requires before reporting a successful run."""

    minimum_files: int | None = None
    minimum_sources: int | None = None
    require_answer: bool = False
    expected_type: str | None = None
    sha256: str | None = None

    def __post_init__(self) -> None:
        if self.minimum_files is not None:
            _count("minimum_files", self.minimum_files)
        if self.minimum_sources is not None:
            _count("minimum_sources", self.minimum_sources)
        if type(self.require_answer) is not bool:
            raise ValueError("require_answer must be a boolean")
        artifact = ArtifactRequirement(self.expected_type, self.sha256)
        object.__setattr__(self, "expected_type", artifact.expected_type)
        object.__setattr__(self, "sha256", artifact.sha256)
        if self.sha256 and (self.minimum_files or 0) > 1:
            raise ValueError("One SHA-256 digest cannot describe multiple distinct files")

    def to_dict(self) -> dict:
        """Canonical caller inputs. Omitted values do not relax inferred constraints."""
        return {k: v for k, v in asdict(self).items() if v is not None and v is not False}

    @classmethod
    def from_dict(cls, data: dict) -> "RunRequirements":
        if not isinstance(data, dict) or data.keys() - {field.name for field in fields(cls)}:
            raise ValueError("Invalid run requirements or unknown field")
        if any(value is None for value in data.values()):
            raise ValueError("Omit unspecified requirements instead of passing null")
        return cls(**data)

    def resolve(self, goal: str) -> "CompletionPlan":
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("A non-empty goal is required")
        inferred = requirements_for(goal)
        artifact = artifact_requirement_for_goal(
            goal, ArtifactRequirement(self.expected_type, self.sha256)
        )
        items = inferred.items
        if self.minimum_files is not None:
            items = _with_count(items, self.minimum_files)
        elif not items and (artifact.expected_type or artifact.sha256):
            items = (FileItem(1),)
        if artifact.expected_type:
            items = tuple(replace(item, types=(artifact.expected_type,)) for item in items)
        sources = max(inferred.minimum_sources, self.minimum_sources or 0)
        answer = inferred.written_answer or self.require_answer or sources > 0
        return CompletionPlan(GoalRequirements(items, answer, sources), artifact)


@dataclass(frozen=True)
class CompletionPlan:
    """Exact rules in effect at run start. Resume uses these even if heuristics change."""

    goal: GoalRequirements
    artifact: ArtifactRequirement

    def __post_init__(self) -> None:
        if self.artifact.sha256 and self.goal.minimum_files > 1:
            raise ValueError("One SHA-256 digest cannot describe multiple distinct files")
        if self.goal.file_count == 0 and (self.artifact.expected_type or self.artifact.sha256):
            raise ValueError("File verification requires at least one file")
        if self.goal.minimum_sources and not self.goal.written_answer:
            raise ValueError("Citations require a written answer")

    def missing(self, saved: Iterable[SavedFile]) -> Missing:
        """The one answer to "what is still missing", for a step, `done` and the finish."""
        return still_missing(self.goal.items, saved)

    def ends_with(self, missing: Missing) -> bool:
        """True when the run may finish without asking the model."""
        settled = self.goal.auto_complete_at is not None
        return settled and not missing.files and not missing.names

    def _item_list(self) -> list[dict]:
        return [
            {**asdict(item), "types": list(item.types), "names": list(item.names)}
            for item in self.goal.items
        ]

    def to_dict(self) -> dict:
        return {
            "version": 2,
            "items": self._item_list(),
            "minimum_sources": self.goal.minimum_sources,
            "require_answer": self.goal.written_answer,
            **self.artifact.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict, requested: RunRequirements) -> "CompletionPlan":
        version = data.get("version") if isinstance(data, dict) else None
        files = {1: "file_count", 2: "items"}.get(version if type(version) is int else 0)
        keys = {"version", files, "minimum_sources", "require_answer", "expected_type", "sha256"}
        if files is None or set(data) != keys:
            raise ValueError("Unsupported or incomplete checkpoint requirements")
        _count("minimum_sources", data["minimum_sources"], allow_zero=True)
        if type(data["require_answer"]) is not bool:
            raise ValueError("Invalid checkpoint answer requirement")
        artifact = ArtifactRequirement(data["expected_type"], data["sha256"])
        read = _items_from_count if version == 1 else _items_from_list
        items = read(data[files], artifact)
        plan = cls(
            GoalRequirements(items, data["require_answer"], data["minimum_sources"]), artifact
        )
        if (
            plan.goal.minimum_files < (requested.minimum_files or 0)
            or plan.goal.minimum_sources < (requested.minimum_sources or 0)
            or (requested.require_answer and not plan.goal.written_answer)
            or (requested.expected_type and requested.expected_type != plan.artifact.expected_type)
            or (requested.sha256 and requested.sha256 != plan.artifact.sha256)
        ):
            raise ValueError("Saved plan conflicts with the original requirements")
        return plan

    def describe(self) -> dict[str, Any]:
        """Public explanation for a terminal preview or a run result."""
        return {
            "minimum_files": self.goal.minimum_files,
            "minimum_sources": self.goal.minimum_sources,
            "require_answer": self.goal.written_answer,
            "auto_complete_at": self.goal.auto_complete_at,
            "file_count_uncertain": self.goal.file_count is None,
            "items": self._item_list(),
            **self.artifact.to_dict(),
        }

    def prompt_hint(self) -> str:
        """Show the model the deliverables. The byte comparison stays in the engine."""
        instructions = []
        if self.goal.minimum_files:
            kind = f" of type {self.artifact.expected_type}" if self.artifact.expected_type else ""
            instructions.append(
                f"At least {self.goal.minimum_files} distinct verified file(s){kind}."
            )
            instructions += _describe_items(self.goal.items)
        if self.artifact.sha256:
            instructions.append("The engine checks the caller's exact SHA-256 digest.")
        if self.goal.written_answer:
            instructions.append("Include the requested answer as non-empty text in args.result.")
        return "\nRequired deliverables: " + " ".join(instructions) if instructions else ""


def _items_from_count(count: object, artifact: ArtifactRequirement) -> tuple[FileItem, ...]:
    """Checkpoints of version 1 kept one count for the whole goal. None was an unclear count."""
    if count is not None:
        _count("file_count", count, allow_zero=True)
    types = (artifact.expected_type,) if artifact.expected_type else ()
    minimum = 1 if count is None else count
    return (FileItem(minimum, exact=count is not None, types=types),) if minimum else ()


def _items_from_list(items: object, artifact: ArtifactRequirement) -> tuple[FileItem, ...]:
    if not isinstance(items, (list, tuple)):
        raise ValueError("Invalid checkpoint items")
    result = tuple(read_item(item) for item in items)
    expected = (artifact.expected_type,)
    if artifact.expected_type and any(item.types != expected for item in result):
        raise ValueError("Checkpoint items conflict with the required format")
    return result


def read_item(data: object) -> FileItem:
    """Validate one saved item. Only `minimum` and `types` are always present."""
    known = {field.name for field in fields(FileItem)}
    if not isinstance(data, dict) or data.keys() - known or not {"minimum", "types"} <= data.keys():
        raise ValueError("Invalid requested file")
    _count("minimum", data["minimum"])
    types, names = data["types"], data.get("names", ())
    for values in (types, names):
        if not isinstance(values, (list, tuple)) or not all(isinstance(v, str) for v in values):
            raise ValueError("Invalid requested file")
    if any(ArtifactRequirement(kind).expected_type != kind for kind in types):
        raise ValueError("Invalid requested format")
    if type(data.get("exact", True)) is not bool or not isinstance(data.get("text", ""), str):
        raise ValueError("Invalid requested file")
    return FileItem(**{**data, "types": tuple(types), "names": tuple(names)})


def _describe_items(items: tuple[FileItem, ...]) -> list[str]:
    """Tell the model what makes up the total, and which part of the request is unclear."""
    lines = []
    if len(items) > 1:
        listed = [
            f"{item.minimum} {' or '.join(item.types) or 'file(s)'}: {json.dumps(item.text)}"
            for item in items[:_MAX_LISTED]
        ]
        more = [f"{len(items) - _MAX_LISTED} more items"] if len(items) > _MAX_LISTED else []
        lines.append("Requested: " + "; ".join(listed + more) + ".")
    names = [" or ".join(item.names) for item in items if item.names][:_MAX_LISTED]
    if names:
        lines.append("Named files: " + json.dumps(names, ensure_ascii=False) + ".")
    unclear = [item.text for item in items if not item.exact and item.text][:_MAX_LISTED]
    if unclear:
        lines.append(
            "The number of files is unclear for: "
            + json.dumps(unclear, ensure_ascii=False)
            + ". Save every file the goal asks for before you report done."
        )
    return lines


def plan(goal: str, *, requirements: RunRequirements | dict | None = None) -> dict:
    """Preview the completion plan without reading credentials or starting any services."""
    if requirements is None:
        request = RunRequirements()
    elif isinstance(requirements, RunRequirements):
        request = requirements
    else:
        request = RunRequirements.from_dict(requirements)
    return {
        "goal": goal,
        "offline": True,
        "started": False,
        "requirements": request.to_dict(),
        "completion_plan": request.resolve(goal).describe(),
    }
