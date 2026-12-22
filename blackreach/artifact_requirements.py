"""Acceptance criteria for downloaded bytes, independent of model decisions."""

import re
from dataclasses import asdict, dataclass

from blackreach.content_verify import FileType
from blackreach.goal_requirements import requirements_for


@dataclass(frozen=True)
class ArtifactRequirement:
    """One format and/or one exact digest for every credited file in a run."""

    expected_type: str | None = None
    sha256: str | None = None

    def __post_init__(self) -> None:
        if self.expected_type is not None:
            if not isinstance(self.expected_type, str):
                raise ValueError("expected_type must be a known file type")
            try:
                kind = FileType(self.expected_type.lower())
            except ValueError:
                raise ValueError("expected_type must be a known file type") from None
            if kind == FileType.UNKNOWN:
                raise ValueError("expected_type must specify a concrete file type")
            object.__setattr__(self, "expected_type", kind.value)
        if self.sha256 is not None:
            if not isinstance(self.sha256, str) or not re.fullmatch(
                r"[0-9a-fA-F]{64}", self.sha256
            ):
                raise ValueError("sha256 must contain exactly 64 hexadecimal characters")
            object.__setattr__(self, "sha256", self.sha256.lower())

    @property
    def file_type(self) -> FileType | None:
        return FileType(self.expected_type) if self.expected_type else None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict | None) -> "ArtifactRequirement":
        """A missing legacy requirement is empty. Malformed policies fail closed."""
        if value is None:
            return cls()
        if not isinstance(value, dict) or value.keys() - {"expected_type", "sha256"}:
            raise ValueError("Invalid artifact requirement")
        return cls(**value)


def infer_artifact_type(goal: str) -> str | None:
    """The format every requested file shares, or None when they differ or one names none."""
    return requirements_for(goal).shared_format


def artifact_requirement_for_goal(
    goal: str, requirement: ArtifactRequirement | None = None
) -> ArtifactRequirement:
    """Prefer explicit caller intent, supplementing a digest-only request with a format."""
    requirement = requirement or ArtifactRequirement()
    if requirement.expected_type:
        return requirement
    return ArtifactRequirement(infer_artifact_type(goal), requirement.sha256)
