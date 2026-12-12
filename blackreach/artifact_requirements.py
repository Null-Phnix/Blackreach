"""Acceptance criteria for downloaded bytes, independent of model decisions."""

import re
from dataclasses import asdict, dataclass

from blackreach.content_verify import FileType
from blackreach.goal_requirements import goal_needs_download, requested_clauses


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


_OBTAIN = re.compile(r"\b(?:download|fetch|save|get|grab)\b")
_EXCLUDE = re.compile(r"\b(?:no|except|excluding|exclude|skip|rather than|other than)\b")
_JOIN = re.compile(r"\b(?:and|or|plus)\b|,\s+|[&/+]")
_END_OBJECT = re.compile(
    r"\b(?:from|about|on|of|for|with|using|via|containing|that|which|"
    r"then|summari[sz]e|compare|explain|read|open|view|cite|discuss|see|inspect)\b"
)
_REFERENCE = re.compile(
    r"\b(?:metadata|titles?|authors?|urls?|links?|references?|summar(?:y|ies)|"
    r"abstracts?|instructions?|counts?|formatting|tutorials?)\b"
)
_FORMAT = re.compile(
    r"\b(pdf|epub|mobi|azw3|djvu|html|zip|txt|image|photo|picture|wallpaper|"
    r"text(?=\s+(?:files?|documents?|format)\b))s?\b"
)
_ALIASES = {"txt": "text", "photo": "image", "picture": "image", "wallpaper": "image"}


def infer_artifact_type(goal: str) -> str | None:
    """Infer only a shared format named in affirmative download objects.

    References to the source, topic or a follow-up reading task do not select
    a type. A second object with an unspecified format makes a run-wide rule
    ambiguous, even when only one of the formats happens to be supported.
    """
    if not goal_needs_download(goal):
        return None
    formats = set()
    for clause in requested_clauses(goal).split(". "):
        for obj in _OBTAIN.split(clause)[1:]:
            positive = _EXCLUDE.split(obj, maxsplit=1)[0]
            for part in _JOIN.split(positive):
                target = _END_OBJECT.split(part, maxsplit=1)[0].strip(" ,.-:")
                if not target:
                    continue
                kinds = _FORMAT.findall(target)
                if not kinds or _REFERENCE.search(target):
                    return None
                formats.update(_ALIASES.get(kind, kind) for kind in kinds)
    return formats.pop() if len(formats) == 1 else None


def artifact_requirement_for_goal(
    goal: str, requirement: ArtifactRequirement | None = None
) -> ArtifactRequirement:
    """Prefer explicit caller intent, supplementing a digest-only request with a format."""
    requirement = requirement or ArtifactRequirement()
    if requirement.expected_type:
        return requirement
    return ArtifactRequirement(infer_artifact_type(goal), requirement.sha256)
