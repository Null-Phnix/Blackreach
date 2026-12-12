"""Caller-set completion criteria and their versioned, immutable checkpoint representation."""

from dataclasses import asdict, dataclass, fields
from typing import Any

from blackreach.artifact_requirements import ArtifactRequirement, artifact_requirement_for_goal
from blackreach.goal_requirements import GoalRequirements, requirements_for


def _count(name: str, value: object, *, allow_zero: bool = False) -> None:
    if type(value) is not int or value < (0 if allow_zero else 1):
        raise ValueError(f"{name} must be a {'non-negative' if allow_zero else 'positive'} integer")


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
        count = inferred.file_count
        if self.minimum_files is not None:
            count = max(inferred.minimum_files, self.minimum_files)
        elif count == 0 and (artifact.expected_type or artifact.sha256):
            count = 1
        sources = max(inferred.minimum_sources, self.minimum_sources or 0)
        answer = inferred.written_answer or self.require_answer or sources > 0
        return CompletionPlan(GoalRequirements(count, answer, sources), artifact)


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

    def to_dict(self) -> dict:
        return {
            "version": 1,
            "file_count": self.goal.file_count,
            "minimum_sources": self.goal.minimum_sources,
            "require_answer": self.goal.written_answer,
            **self.artifact.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict, requested: RunRequirements) -> "CompletionPlan":
        keys = {
            "version",
            "file_count",
            "minimum_sources",
            "require_answer",
            "expected_type",
            "sha256",
        }
        if (
            not isinstance(data, dict)
            or set(data) != keys
            or type(data["version"]) is not int
            or data["version"] != 1
        ):
            raise ValueError("Unsupported or incomplete checkpoint requirements")
        if data["file_count"] is not None:
            _count("file_count", data["file_count"], allow_zero=True)
        _count("minimum_sources", data["minimum_sources"], allow_zero=True)
        if type(data["require_answer"]) is not bool:
            raise ValueError("Invalid checkpoint answer requirement")
        plan = cls(
            GoalRequirements(data["file_count"], data["require_answer"], data["minimum_sources"]),
            ArtifactRequirement(data["expected_type"], data["sha256"]),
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
        if self.artifact.sha256:
            instructions.append("The engine checks the caller's exact SHA-256 digest.")
        if self.goal.written_answer:
            instructions.append("Include the requested answer as non-empty text in args.result.")
        return "\nRequired deliverables: " + " ".join(instructions) if instructions else ""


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
