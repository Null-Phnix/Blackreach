"""Compare the requested files with the saved ones. Every completion check asks here."""

import re
from dataclasses import dataclass
from typing import Iterable

from blackreach.goal_items import FileItem
from blackreach.goal_tokens import file_type, is_file_name

# The engine saves a second "paper.pdf" as "paper_1.pdf", a browser as "paper (1).pdf".
_COPY_NUMBER = re.compile(r"(?:_\d{1,2}| ?\(\d{1,2}\))$")


@dataclass(frozen=True)
class SavedFile:
    name: str
    # The requested formats these bytes pass. Not the format the name claims.
    formats: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Missing:
    """What is still missing. Names never block `done`, because mirrors rename files."""

    files: int = 0
    details: tuple[str, ...] = ()
    names: tuple[str, ...] = ()

    def explain(self, required: int) -> str:
        message = f"Only {required - self.files} of {required} required files verified."
        return f"{message} Still missing: {', '.join(self.details)}." if self.details else message


def still_missing(items: Iterable[FileItem], saved: Iterable[SavedFile]) -> Missing:
    """Give each saved file to one item it can satisfy and report what stays open."""
    items, saved = list(items), list(saved)
    needs: dict[tuple[str, ...], int] = {}
    for item in items:
        needs[item.types] = needs.get(item.types, 0) + item.minimum
    credited = _assign(needs, saved)
    short = {types: count - len(credited[types]) for types, count in needs.items()}
    short = {types: count for types, count in short.items() if count}
    details = tuple(f"{count} {_format_label(types)}" for types, count in short.items())
    unmatched = [
        " or ".join(item.names)
        for item in items
        if item.names
        and not any(name_matches(name, file.name) for name in item.names for file in saved)
    ]
    return Missing(sum(short.values()), details if any(needs) else (), tuple(unmatched))


def _format_label(types: tuple[str, ...]) -> str:
    return " or ".join(types) if types else "of any format"


def _assign(needs: dict, saved: list[SavedFile]) -> dict[tuple[str, ...], list[SavedFile]]:
    """Match files to formats. A file that fits two groups moves when that frees a place."""
    credited: dict[tuple[str, ...], list[SavedFile]] = {types: [] for types in needs}

    def place(file: SavedFile, tried: set) -> bool:
        for types, count in needs.items():
            if types in tried or (types and not file.formats.intersection(types)):
                continue
            tried.add(types)
            group = credited[types]
            if len(group) < count:
                group.append(file)
                return True
            for index, other in enumerate(group):
                if place(other, tried):
                    group[index] = file
                    return True
        return False

    for file in saved:
        place(file, set())
    return credited


def name_matches(requested: str, saved: str) -> bool:
    """True when a saved name is the requested file name or carries the requested id."""
    if is_file_name(requested):
        stem = saved.lower().rpartition(".")[0]
        same = _letters(requested.rpartition(".")[0]) in (
            _letters(stem),
            _letters(_COPY_NUMBER.sub("", stem)),
        )
        return same and _ending(requested) == _ending(saved)
    wanted = re.sub(r"^(?:arxiv|doi):", "", requested.lower())
    # A DOI names its publisher first. Files usually keep only the part after it.
    forms = [wanted, *(part for part in wanted.split("/", 1)[1:] if len(part) > 3)]
    # A long number identifies a work on its own, as in "ISBN 9780141439518".
    forms += re.findall(r"\d{7,}", wanted)
    name = _letters(saved)
    return any(_contains_whole(name, _letters(form)) for form in forms)


def _ending(name: str) -> str:
    return file_type(name) or name.lower().rpartition(".")[2]


def _letters(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.lower())


def _contains_whole(name: str, wanted: str) -> bool:
    """Containment that does not find "rfc911" in "rfc9110"."""
    if not wanted:
        return False
    before = r"(?<!\d)" if wanted[0].isdigit() else ""
    after = r"(?!\d)" if wanted[-1].isdigit() else ""
    return bool(re.search(before + re.escape(wanted) + after, name))
