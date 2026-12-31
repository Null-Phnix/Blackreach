"""Read the files a goal asks for as one list: how many, which format and which names.

Only the object of a download verb asks for files. Text the rules cannot settle
lowers the certainty of an item, never its amount: the run then waits for the
model to report completion.
"""

from dataclasses import dataclass, replace
from typing import Iterator, Optional

from blackreach.goal_phrases import MAX_TEXT, Phrase, read_phrase, share_noun
from blackreach.goal_tokens import (
    NUMBER,
    SEP,
    TYPES,
    WORD,
    Token,
    read_clauses,
    singular,
)
from blackreach.goal_words import (
    AFTER_VERB,
    ANY_KIND,
    ARTICLES,
    ASIDES,
    CONDITIONS,
    DETERMINERS,
    EACH,
    LEAD_IN,
    NAMED_BY,
    NOT_A_VERB_AFTER,
    NOT_A_VERB_BEFORE,
    NOT_THE_FILE,
    NOUN_LIKE,
    ORDINALS,
    OTHER_VERBS,
    PARTS,
    PLAIN_FILES,
    QUESTIONS,
    RELATIVES,
    SOURCES,
    STRONG_VERBS,
    WEAK_VERBS,
    looks_plural,
    noun_of,
)


@dataclass(frozen=True)
class FileItem:
    """One requested deliverable. No types means any format. Several mean any one of them."""

    minimum: int
    exact: bool = True
    types: tuple[str, ...] = ()
    names: tuple[str, ...] = ()  # Alternatives: one match is enough.
    text: str = ""  # The words of the goal this was read from.


@dataclass(frozen=True)
class RequestedFiles:
    items: tuple[FileItem, ...] = ()
    found: bool = False  # True when a download verb had a readable object, even "0 files".
    downloads: bool = False  # True when a verb such as "download" was read as a verb.
    get_files: bool = False  # True when the verb was "get", which also asks for facts.


class _ObjectReader:
    """Turn the object of one verb into items, left to right."""

    def __init__(self, strong: bool, antecedent: list[FileItem], prior: list[FileItem]):
        self.strong = strong  # "download" takes any object, "get" only a file.
        self.antecedent = antecedent  # What "them" means when nothing was requested yet.
        self.prior = prior  # Files that earlier download verbs already asked for.
        self.items: list[FileItem] = []
        self.previous: Optional[Phrase] = None
        self.before_last: Optional[Phrase] = None
        self.topic = ""  # The preposition whose phrase is still open.
        self.counted_topic = False  # "about 2 datasets" also owns "and 3 images".
        self.whole: Optional[int] = None  # Index of the total in "3 files: 2 PDFs and ...".
        self.guessed = False  # True while only a matching sum can prove that parts are parts.
        self.examples = False  # True for "including", which leaves a total open.
        self.alternative = False
        self.refers_back = False
        self.asks_for_files = False

    def read(self, tokens: list[Token], stores: bool = False) -> list[FileItem]:
        """`stores` marks "save" after another download: "save the file" adds nothing."""
        fragments = [(separator, _before_condition(part)) for separator, part in _fragments(tokens)]
        parts = [(separator, part, read_phrase(part)) for separator, part in fragments]
        share_noun([(separator, phrase) for separator, _, phrase in parts])
        for separator, part, phrase in parts:
            if stores and self.previous is None and self._is_stored_again(phrase):
                self.refers_back, self.previous = True, phrase
            elif self._opens(separator, part):
                if self.alternative:
                    phrase, separator = read_phrase(_after_condition(part)), "or"
                    self.topic = ""
                self._add(phrase, separator)
        self._close_parts()
        return self.items

    def _is_stored_again(self, phrase: Phrase) -> bool:
        if phrase.number or phrase.names or "the" not in phrase.lead:
            return False
        generic = phrase.noun in ANY_KIND | {"document"} and not phrase.types
        return generic or any(set(phrase.types) & set(item.types) for item in self.prior)

    def _opens(self, separator: str, part: list[Token]) -> bool:
        """Follow lists of parts, conditions and asides. False means this part asks for nothing."""
        if ")" in separator:
            self._close_parts()
        if ":" in separator or "(" in separator:
            self._start_parts()
        if "including" in separator and self.items:
            if self.items[-1].exact and self.items[-1].minimum == 1:
                self.topic = "including"  # What one file includes is part of that file.
            else:
                self._start_parts(examples=True)
        first = part[0].low
        if not self.items:
            self.refers_back = self.refers_back or first == "no"
            return first != "no"
        if first in CONDITIONS:
            self.alternative = True
            self._mark_unclear("")
        if self.alternative:
            return bool(_after_condition(part))
        if first == "no" or (first in ASIDES and len(part) > 1):
            self.topic = "aside"
            return False
        return True

    def _start_parts(self, examples: bool = False) -> None:
        if self.items and self.whole is None:
            self.whole, self.examples, self.topic = len(self.items) - 1, examples, ""

    def _start_described_parts(self, phrase: Phrase) -> None:
        """After a comma, a number can describe the total before it in place of adding to it."""
        total, value = self.items[-1].minimum, phrase.number.value or 0
        if phrase.number.low.startswith("at least") and value <= total:
            self._start_parts()  # "3 files, at least 2 PDFs"
        elif total > 1 and self.previous and self.previous.number:
            general = self.previous.noun in ("document", "file", "item") and phrase.types
            if general or not (phrase.noun or phrase.head):
                self._start_parts()  # "six PDFs, three about bees and three about ants"
                self.guessed = True

    def _close_parts(self) -> None:
        """Replace a total by its parts and by what they leave open."""
        if self.whole is None:
            return
        whole, parts = self.items[self.whole], self.items[self.whole + 1 :]
        rest = whole.minimum - sum(part.minimum for part in parts)
        if parts:
            contradiction = whole.minimum > 1 and rest < 0
            # Nothing said these are parts, so a sum that differs proves nothing:
            # "four PDFs, one about bees" can be 4 files or 5.
            unsure = contradiction or bool(self.guessed and rest)
            settled = whole.exact and not unsure
            opened = self.examples and not whole.exact
            parts = [
                replace(
                    part,
                    types=part.types or whole.types,
                    exact=settled or (part.exact and not opened and not unsure),
                )
                for part in parts
            ]
            if rest > 0:
                parts.append(replace(whole, minimum=rest, exact=whole.exact and not unsure))
            self.items[self.whole :] = parts
        self.whole, self.guessed = None, False

    def _mark_unclear(self, text: str) -> None:
        if self.items:
            item = self.items[-1]
            joined = f"{item.text} and {text}"[:MAX_TEXT] if text else item.text
            self.items[-1] = replace(item, exact=False, text=joined)

    def _add(self, phrase: Phrase, separator: str) -> None:
        if phrase.pronoun:
            self._add_reference(phrase)
            self.previous = phrase
            return
        if self._adds_format(phrase, separator):
            return
        if self.items and separator == "," and phrase.number and self.whole is None:
            self._start_described_parts(phrase)
        if phrase.part_of and self._repeats_noun(phrase):
            phrase = replace(phrase, head=[], preposition="of")
        amount = self._amount(phrase, separator)
        first, self.before_last, self.previous = self.previous is None, self.previous, phrase
        if first and amount:
            plain = phrase.noun in PLAIN_FILES and not phrase.has_id
            self.asks_for_files = plain or bool(phrase.types or phrase.names)
        if amount is None:
            self._add_leftover(phrase, separator)
            return
        self.topic, self.counted_topic = phrase.preposition, phrase.counted_topic
        if phrase.share and not amount[0] and not (phrase.number and phrase.number.value == 0):
            return
        types = tuple(phrase.types)
        if self.items and phrase.number and not phrase.head and not types:
            types = self.items[-1].types  # "one PDF from Nature and one from Science"
        item = FileItem(*amount, types, tuple(phrase.names), phrase.text)
        if phrase.one_file:
            # "the report and the slides as one PDF" is one file in the end.
            self.items, self.whole = [item], None
        elif "or" in separator and self.items and not first:
            if phrase.plural and not (phrase.number or phrase.determined):
                # "2 PDFs or EPUBs" gives its number to both.
                item = replace(item, minimum=self.items[-1].minimum, exact=self.items[-1].exact)
            self.items[-1] = _either(self.items[-1], item)
        else:
            self.items.append(item)
        if phrase.formats_all:
            self.items = [replace(item, types=item.types or types) for item in self.items]

    def _repeats_noun(self, phrase: Phrase) -> bool:
        """True for "2 of Rome" after "6 photos of Paris", which means 2 more photos."""
        if not (self.items and phrase.head) or phrase.names_a_file:
            return False
        return singular(phrase.head[-1].low) not in NOT_THE_FILE

    def _add_leftover(self, phrase: Phrase, separator: str) -> None:
        """Use the format of a part that is no file by itself: "Dune and Emma as EPUB"."""
        if not self.items:
            return
        item = self.items[-1]
        last = self.before_last.text.rpartition(" ")[2].lower() if self.before_last else ""
        if "or" in separator and singular(last) in TYPES and phrase.head and not phrase.types:
            # "in PDF or Word format": the engine cannot check the other format.
            self.items[-1] = replace(item, types=(), exact=False)
            return
        if phrase.formatted and not item.types:
            self.items[-1] = replace(item, types=tuple(phrase.types))

    def _add_reference(self, phrase: Phrase) -> None:
        """Resolve "it", "both" and "2 of them" against the files named before."""
        types, names = tuple(phrase.types), tuple(phrase.names)
        if self.items:
            if phrase.number and phrase.number.value and types:
                self._start_parts()
                self.items.append(FileItem(phrase.number.value, True, types, (), phrase.text))
            return
        if self.prior and not self.antecedent:
            self.refers_back = True
            return
        shared = {item.types for item in self.antecedent}
        types = types or (shared.pop() if len(shared) == 1 else ())
        if phrase.number and phrase.number.value is not None:
            amount = (phrase.number.value, phrase.number.exact)
        elif self.antecedent:
            self.items += [
                replace(item, types=tuple(phrase.types) or item.types, names=names or item.names)
                for item in self.antecedent
            ]
            return
        elif phrase.pronoun == "both":
            amount = (2, True)
        else:
            amount = (1, phrase.pronoun in ("it", "this", "that"))
        self.items.append(FileItem(*amount, types, names, phrase.text))

    def _adds_format(self, phrase: Phrase, separator: str) -> bool:
        """ "the book in PDF and EPUB" is two files. "Both papers (PDF)" is one format."""
        attached = phrase.preposition and not (phrase.formatted and not phrase.head)
        plain = phrase.types and not (phrase.names or phrase.number or attached)
        bases = [singular(token.low) for token in phrase.head]
        if not plain or not all(base in ANY_KIND or base in TYPES for base in bases):
            return False
        types = tuple(phrase.types)
        only = phrase.lead <= {"all"}
        if self.items and self.whole == len(self.items) - 1 and only and not self.examples:
            item = replace(self.items[-1], types=types)
            if self.items[-1].types in ((), types) or self.items[-1].minimum > 1:
                self.items[-1] = item
            else:
                self.items.append(item)  # "Dune (EPUB) and Emma (PDF)"
                self.whole = None
            return True
        if self.items and separator == "," and phrase.formatted and not self.items[-1].types:
            self.items[-1] = replace(self.items[-1], types=types)  # "the report, as PDF"
            return True
        if self.items and separator == "," and phrase.lead == {"all"}:
            self.items[-1] = replace(self.items[-1], types=types)
            return True
        if not (self.items and only and self.previous and self.previous.formatted):
            return False
        item = self.items[-1]
        if "or" in separator or item.minimum > 1:
            exact = item.exact and "or" in separator
            self.items[-1] = replace(item, types=item.types + types, exact=exact)
        else:
            self.items.append(replace(item, types=types))
        return True

    def _amount(self, phrase: Phrase, separator: str) -> Optional[tuple[int, bool]]:
        """How many files a phrase asks for and whether that is exact. None means no file."""
        if separator == "," and phrase.noun in ("edition", "version") and phrase.numbered:
            return None  # "the report, version 3"
        if self.topic and not self._starts_new_item(phrase):
            file_like = phrase.noun and (phrase.noun == "file" or phrase.types)
            if (self.topic in SOURCES and phrase.noun) or (phrase.number and file_like):
                self._mark_unclear(phrase.text)
            return None
        if phrase.share:
            return phrase.share
        if phrase.one_file and (self.strong or phrase.names_a_file):
            return 1, True
        if self.previous and self.previous.numbered and phrase.number and not phrase.head:
            phrase.numbered = True
            return 1, False  # "chapters 3 and 4"
        if phrase.number:
            return self._counted(phrase)
        if phrase.has_id and not phrase.noun:
            return 1, False  # A bare id names a work, which can be more than one file.
        if phrase.names_a_file:
            return self._uncounted(phrase)
        return self._unnamed(phrase, separator)

    def _starts_new_item(self, phrase: Phrase) -> bool:
        """After "about", "from" or "with" a new item needs its own article or number."""
        if self.previous.is_quoted and phrase.is_quoted:
            return True  # Titles are listed alike: '"Dune" as EPUB and "Emma" as PDF'.
        if phrase.names or phrase.has_address:
            named = bool(self.previous.names) and self.previous.preposition in NAMED_BY | {"with"}
            return bool(phrase.names) and (named or self.topic in SOURCES or phrase.determined)
        if self.topic == "aside":
            return bool(phrase.noun and phrase.determined)
        if self.topic == "including":
            return False
        if self.topic in RELATIVES:
            return bool(phrase.noun and phrase.lead & ARTICLES)
        same = bool(phrase.preposition) and phrase.preposition == self.topic
        if same and (phrase.noun or phrase.determined or (phrase.number and not phrase.head)):
            return True  # "one PDF from this site and HTML from the other"
        if self.counted_topic and self.topic not in SOURCES and not phrase.determined:
            return False  # "about 2 datasets and 3 images" is one topic.
        if phrase.part_of and not phrase.head:
            return True
        return bool(phrase.noun and (phrase.determined or phrase.number))

    def _counted(self, phrase: Phrase) -> Optional[tuple[int, bool]]:
        number = phrase.number
        value, exact = number.value, number.exact and not phrase.per_each
        if phrase.noun and phrase.plural:
            if value is None and number.text.isdecimal():
                raise ValueError("Requested file count is too large")
            dated = number.year and phrase.determined and not phrase.lead & {"top", "first", "last"}
            return (1, False) if value is None or dated else (value, exact)
        if value == 1 and (phrase.noun or phrase.head):
            return 1, exact
        labels = value is not None and value < 1000 and exact
        if phrase.noun:
            # "the 7 habits book" has a name. "3 PDF" and "the 2024 paper" can
            # be a slip for a plural, so the model has to confirm those.
            return 1, labels and len(phrase.head) > 1
        if not self.strong:
            return None
        if phrase.head:
            if self.previous is None:
                return 1, False
            self._mark_unclear(phrase.text)
            return None
        return (value, exact) if labels or (value and not number.exact) else (1, False)

    def _uncounted(self, phrase: Phrase) -> tuple[int, bool]:
        if phrase.plural:
            if "both" in phrase.lead:
                return 2, not phrase.per_each
            before = self.previous
            pair = before is not None and before.noun and not (before.plural or before.number)
            kind = noun_of(phrase.head[0].low) if len(phrase.head) == 2 else None
            if pair and kind and phrase.noun in ANY_KIND and not phrase.determined:
                return 1, before.determined  # "the PDF and EPUB versions"
            return 1, False
        listed = any(token.low == "number" for token in phrase.head)  # "file no. 3"
        return 1, not (phrase.lead & EACH or phrase.per_each or listed)

    def _unnamed(self, phrase: Phrase, separator: str) -> Optional[tuple[int, bool]]:
        """An object with no file noun: the first is a file, a later one needs an article."""
        if not self.strong or not (phrase.head or phrase.lead & ORDINALS):
            return None
        if phrase.is_quoted:
            return 1, True
        last = phrase.head[-1].low if phrase.head else ""
        if self.previous is None:
            return 1, not looks_plural(last)
        if phrase.determined and self.whole is None:
            return None if singular(last) in NOT_THE_FILE else (1, not looks_plural(last))
        if separator in ("and", ",", ")") and self.whole is None:
            self._mark_unclear(phrase.text)
        return None


def _before_condition(part: list[Token]) -> list[Token]:
    """Drop the reason from "HTML if there is no PDF". A part that starts with "if" stays."""
    for index, token in enumerate(part):
        if index and token.kind == WORD and token.low in ("if", "unless"):
            return part[:index]
    return part


def _after_condition(part: list[Token]) -> list[Token]:
    """The file in "if unavailable the PDF" or "otherwise EPUB". Empty when there is none."""
    for index, token in enumerate(part):
        if token.low in ARTICLES:
            return part[index:]
    rest = part[1:] if part[0].low in CONDITIONS else part
    return rest if rest and noun_of(rest[0].low) else []


def _either(first: FileItem, second: FileItem) -> FileItem:
    """One item with two alternatives. The lower amount is enough."""
    same = first.minimum == second.minimum
    types = tuple(dict.fromkeys(first.types + second.types))
    return FileItem(
        min(first.minimum, second.minimum),
        first.exact and second.exact and same,
        types if first.types and second.types else (),
        first.names + second.names if first.names and second.names else (),
        f"{first.text} or {second.text}"[:MAX_TEXT],
    )


_JOINING = ("along", "together", "as", "well")


def _fragments(tokens: list[Token]) -> Iterator[tuple[str, list[Token]]]:
    """Split a list. Yield each part with the separators before it, such as "and" or ":"."""
    part: list[Token] = []
    before: list[str] = []
    for index, token in enumerate(tokens):
        follows = " ".join(word.low for word in tokens[index : index + 3])
        joined = follows.startswith(("along with", "together with", "as well as"))
        if token.kind == WORD and token.low in PARTS:
            joined = True
        if token.kind != SEP and not joined:
            if token.low in ("with", "well", "as") and before and before[-1] in _JOINING:
                before.append(token.low)
                continue
            part.append(token)
            continue
        if part:
            yield _separator(before), part
            part, before = [], []
        before.append("including" if token.low in PARTS else token.low)
    if part:
        yield _separator(before), part


def _separator(marks: list[str]) -> str:
    strong = [mark for mark in marks if mark in ("or", ")", "(", ":", "including")]
    if strong:
        return " ".join(strong)
    return "," if marks and set(marks) <= {",", "\n"} else "and"


def _verb_at(tokens: list[Token], index: int, starts: bool, opening: bool) -> bool:
    token = tokens[index]
    if token.kind != WORD:
        return False
    before = tokens[index - 1].low if index else ""
    after = tokens[index + 1] if index + 1 < len(tokens) else None
    if token.low in STRONG_VERBS:
        noun = before in NOT_A_VERB_AFTER or (after and after.low in NOT_A_VERB_BEFORE)
        return not noun
    if token.low in WEAK_VERBS:
        return starts or before == "to"
    if token.low not in OTHER_VERBS or not starts:
        return False
    takes_object = after is not None and (after.kind == NUMBER or after.low in AFTER_VERB)
    return opening or token.low not in NOUN_LIKE or takes_object


def _objects(tokens: list[Token]) -> Iterator[tuple[str, list[Token]]]:
    """Yield each verb of a clause with the words up to the next verb."""
    verb, words, starts = "", [], True
    for index, token in enumerate(tokens):
        if _verb_at(tokens, index, starts, opening=not verb and not words):
            yield verb, words
            verb, words, starts = token.low, [], False
        elif not (starts and token.kind == WORD and token.low in LEAD_IN):
            words.append(token)
            starts = token.kind == SEP
    yield verb, words


def _drop_line_wraps(tokens: list[Token]) -> list[Token]:
    """A new line separates items only when the text after it starts like one."""
    starters = STRONG_VERBS | WEAK_VERBS | OTHER_VERBS | DETERMINERS
    kept = []
    for index, token in enumerate(tokens):
        following = tokens[index + 1] if index + 1 < len(tokens) else token
        wraps = token.low == "\n" and following.kind == WORD and following.low not in starters
        if not wraps:
            kept.append(token)
    return kept


def _share_objects(verbs: Iterator[tuple[str, list[Token]]]) -> Iterator[tuple[str, list[Token]]]:
    """In "download and read 3 papers" the papers are the object of both verbs."""
    waiting = ""
    for verb, words in verbs:
        empty = bool(words) and all(token.kind == SEP for token in words)
        if empty and (waiting or verb in STRONG_VERBS):
            waiting = waiting or verb
            continue
        yield waiting or verb, words
        waiting = ""
    if waiting:
        yield waiting, []


def _continues_file_list(item: FileItem) -> bool:
    """A later clause with no verb still names a file when it has a name, a format, a count, or a short determined noun."""
    if item.names or item.types or item.minimum != 1 or not item.exact:
        return True
    words = item.text.split()
    return len(words) == 2 and words[0].lower() in ARTICLES


def read_items(goal: str) -> RequestedFiles:
    """The files a goal asks for. An empty list means the rules found no file to save."""
    items: list[FileItem] = []
    mentioned: list[FileItem] = []
    verbless: list[FileItem] = []
    continued: list[FileItem] = []
    found = downloads = get_files = False
    for tokens in read_clauses(goal):
        for verb, words in _share_objects(_objects(_drop_line_wraps(tokens))):
            strong = verb in STRONG_VERBS
            if not strong and verb not in WEAK_VERBS:
                named = _ObjectReader(False, [], []).read(words)
                mentioned = named or mentioned
                if not verb:
                    verbless += named
                    # "Download Dune.pdf; Emma.pdf" splits on the semicolon, so the
                    # second file is a clause of its own and used to be dropped.
                    if found:
                        continued += [item for item in named if _continues_file_list(item)]
                continue
            reader = _ObjectReader(strong, mentioned, items)
            new = reader.read(words, stores=verb == "save" and bool(items))
            found = found or bool(new) or reader.refers_back
            # "What PDFs can I download?" asks for no file.
            asks = tokens[0].low in QUESTIONS and not (new or reader.refers_back)
            downloads = downloads or (strong and not asks)
            get_files = get_files or (verb == "get" and reader.asks_for_files)
            items += new
            mentioned = [] if new else mentioned
    if not found:
        items = verbless
    elif continued:
        items += continued
    wanted = tuple(item for item in items if item.minimum)
    return RequestedFiles(wanted, bool(items) or found, downloads, get_files)
