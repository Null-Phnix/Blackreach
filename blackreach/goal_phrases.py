"""Take one part of a list apart: "the 2 latest PDFs from arXiv" has an amount, a noun and a source."""

from dataclasses import dataclass, field, replace
from typing import Optional

from blackreach.goal_tokens import (
    FILE,
    ID,
    NUMBER,
    QUOTE,
    TYPES,
    URL,
    WORD,
    Token,
    file_type,
    singular,
)
from blackreach.goal_words import (
    AFTER_NOUN,
    ARTICLES,
    DETERMINERS,
    EACH,
    FILE_NOUNS,
    MEASURES,
    NAMED_BY,
    NOT_THE_FILE,
    NTH,
    ONE_OF,
    ORDINALS,
    PREPOSITIONS,
    PRONOUNS,
    ROUGHLY,
    SKIPPED,
    SOURCES,
    UNITS,
    noun_of,
)

MAX_TEXT = 80


@dataclass
class Phrase:
    """One part of a list, such as "the 2 latest PDFs from arXiv", taken apart."""

    text: str
    number: Optional[Token] = None
    lead: set[str] = field(default_factory=set)
    head: list[Token] = field(default_factory=list)
    noun: Optional[str] = None
    plural: bool = False
    types: list[str] = field(default_factory=list)
    names: list[str] = field(default_factory=list)
    has_id: bool = False
    has_address: bool = False
    numbered: bool = False  # "chapter 3": the number follows the name.
    preposition: str = ""
    one_file: bool = False  # "as one PDF"
    per_each: bool = False
    formatted: bool = False  # "in PDF": the format is the object of a preposition.
    formats_all: bool = False  # "as PDFs" after a list is the format of the whole list.
    part_of: bool = False  # "2 of Rome" and "2 of the PDFs".
    counted_topic: bool = False  # "about 2 datasets": the topic starts with a number.
    pronoun: str = ""  # "them" in "download them".
    share: Optional[tuple[int, bool]] = None  # Amount read from the whole list.

    @property
    def determined(self) -> bool:
        return bool(self.lead & DETERMINERS)

    @property
    def is_quoted(self) -> bool:
        return bool(self.head) and self.head[0].kind == QUOTE

    @property
    def names_a_file(self) -> bool:
        return bool(self.noun or self.names or self.has_address)


def read_phrase(tokens: list[Token]) -> Phrase:
    text = " ".join(token.text for token in tokens)[:MAX_TEXT].strip()
    phrase = Phrase(text)
    start = _read_front(phrase, tokens)
    if start < len(tokens) and tokens[start].low in SOURCES:
        start = _after_source(phrase, tokens, start)
    if phrase.pronoun:
        tail = tokens[start:]
        _read_tail(phrase, tail)
        if tail and singular(tail[0].low) in TYPES:  # "2 of them PDFs"
            _add_type(phrase, TYPES[singular(tail[0].low)])
        return phrase
    end = _read_head(phrase, tokens, start)
    if end < len(tokens):
        phrase.preposition = tokens[end].low
        phrase.counted_topic = _starts_with_number(tokens[end + 1 :])
        _read_tail(phrase, tokens[end:])
    return phrase


def _starts_with_number(tokens: list[Token]) -> bool:
    for token in tokens:
        if token.kind == NUMBER:
            return not token.year
        if token.low not in SKIPPED:
            return False
    return False


def _after_source(phrase: Phrase, tokens: list[Token], start: int) -> int:
    """In "from arXiv the PDF", the object follows the source."""
    following = tokens[start + 1 : start + 2]
    span = bool(following) and following[0].kind == NUMBER and not following[0].exact
    for index in range(start + (1 if span else 2), len(tokens)):  # "from 3 to 5 PDFs"
        if tokens[index].low in ARTICLES or tokens[index].kind == NUMBER:
            inner = Phrase(phrase.text)
            begin = index + _read_front(inner, tokens[index:])
            _read_head(inner, tokens, begin)
            if inner.noun:
                phrase.number, phrase.lead = inner.number, inner.lead
                return begin
    return start


def _read_front(phrase: Phrase, tokens: list[Token]) -> int:
    """Read determiners and the amount. Return where the name itself starts."""
    index, only_one = 0, False
    while index < len(tokens):
        token = tokens[index]
        following = tokens[index + 1] if index + 1 < len(tokens) else None
        if token.kind == NUMBER:
            if phrase.number or (following and "both" in phrase.lead and token.year):
                break
            if following and singular(following.low) in UNITS:
                break
            if not only_one:
                phrase.number = token
        elif token.low == "of" and index:
            previous = tokens[index - 1]
            if phrase.number is None and previous.low in ONE_OF:
                phrase.number, only_one = Token(previous.text, NUMBER, 1), True
            elif phrase.number is not None:
                only_one = phrase.part_of = True
            index += 1
            while index < len(tokens) and tokens[index].low in DETERMINERS - PRONOUNS:
                index += 1
            if only_one and index < len(tokens) and tokens[index].kind == NUMBER:
                index += 1
            if index < len(tokens) and tokens[index].low in PRONOUNS:
                phrase.pronoun = tokens[index].low
                return index + 1
            continue
        elif token.low in ROUGHLY and not (following and following.kind == NUMBER):
            break
        elif token.kind == WORD and NTH.fullmatch(token.low):
            phrase.lead.add("last")  # Any place in an order reads alike.
        elif token.kind != WORD or token.low not in SKIPPED:
            break
        else:
            phrase.lead.add(token.low)
            if token.low in ROUGHLY and following.value is not None:
                phrase.number = replace(following, exact=False)
                index += 1
        index += 1
    return _read_pronoun(phrase, tokens, index)


def _read_pronoun(phrase: Phrase, tokens: list[Token], index: int) -> int:
    """ "it", "them", "each one" and a lone "both" point back at files already named."""
    each_one = phrase.lead & EACH and phrase.number and phrase.number.low == "one"
    ends = index >= len(tokens) or tokens[index].low in PREPOSITIONS - {"of"}
    if each_one and ends:
        phrase.number, phrase.pronoun = None, "each"
    elif index < len(tokens) and tokens[index].low in PRONOUNS - {"that"}:
        phrase.pronoun, index = tokens[index].low, index + 1
    elif ends and phrase.number is None:
        phrase.pronoun = next(iter(phrase.lead & (PRONOUNS | EACH | {"both"})), "")
    return index


def _read_head(phrase: Phrase, tokens: list[Token], start: int) -> int:
    """Read the name up to its preposition. The last file noun in it is the one meant."""
    for index in range(start, len(tokens)):
        token = tokens[index]
        low = token.low
        if token.kind == WORD and (
            low in PREPOSITIONS or (phrase.names_a_file and low in AFTER_NOUN)
        ):
            return index
        phrase.head.append(token)
        phrase.per_each |= low in ("each", "every", "per")
        if token.kind in (FILE, ID):
            _add_name(phrase, token)
        elif token.kind == URL:
            phrase.has_address = True
        elif token.kind == NUMBER:
            phrase.numbered = len(phrase.head) > 1
        elif token.kind == WORD:
            _read_word(phrase, low, tokens[index + 1 : index + 2])
    return len(tokens)


def _add_name(phrase: Phrase, token: Token) -> None:
    phrase.names.append(token.text)
    if token.kind == ID:
        phrase.has_id = True
        return
    phrase.noun, phrase.plural = "file", False
    _add_type(phrase, file_type(token.text))


def _add_type(phrase: Phrase, kind: Optional[str]) -> None:
    if kind and kind not in phrase.types:
        phrase.types.append(kind)


def _read_word(phrase: Phrase, low: str, following: list[Token]) -> None:
    known = noun_of(low)
    if singular(low) in NOT_THE_FILE:
        # "the PDF tutorial" is a tutorial, but still something to save.
        phrase.types.clear()
        phrase.noun, phrase.plural = known or (None, False)
    elif low == "text" and following and singular(following[0].low) in ("document", "file", "format"):
        _add_type(phrase, "text")
    elif known:
        phrase.noun, phrase.plural = known
        phrase.numbered = False
        _add_type(phrase, TYPES.get(known[0]) or file_type("." + known[0]))


def _read_tail(phrase: Phrase, tail: list[Token]) -> None:
    """Take only a format ("as a PDF"), a name ("called x.pdf") or "each" from the rest."""
    for index, token in enumerate(tail):
        if token.low in ("each", "per", "every"):
            phrase.per_each = True
        if token.low == "both" and index and tail[index - 1].low in ("for", "of"):
            phrase.per_each = True  # "the PDF of both papers"
        if token.low in ("as", "in", "into"):
            _read_format(phrase, tail[index + 1 :], token.low)
        if token.kind == FILE and index == 1 and tail[0].low in ("through", "to"):
            phrase.per_each = True  # "part1.pdf through part3.pdf" leaves out what is between.
        if token.kind in (FILE, ID) and _is_named_by(tail, index):
            if not phrase.names:
                plural = phrase.plural
                _add_name(phrase, token)
                phrase.plural = plural
    measured = bool(phrase.head) and phrase.head[-1].low in MEASURES
    titled = phrase.preposition in ("of", "to") and not phrase.names_a_file and len(tail) > 2
    if measured:
        return
    if not titled or tail[-2].low in DETERMINERS or tail[-2].kind == NUMBER:
        return
    last = tail[-1]
    if last.kind == WORD and last.low in FILE_NOUNS:
        # The title holds the preposition: "The Art of War epub".
        _read_word(phrase, last.low, [])


def _is_named_by(tail: list[Token], index: int) -> bool:
    """True for "called x.pdf", "for paper 2301.12345" and "with id 10.1/x"."""
    if index and tail[index].kind == ID and tail[index - 1].low == "with":
        return True  # "with DOI 10.1/x", where the id has taken in its prefix.
    for token in reversed(tail[max(0, index - 3) : index]):
        if token.low in NAMED_BY:
            return True
        if token.low not in DETERMINERS and not noun_of(token.low):
            return False
    return False


def _read_format(phrase: Phrase, tokens: list[Token], preposition: str) -> None:
    single = False
    for token in tokens[:4]:
        low = token.low
        if token.kind == FILE and preposition == "as":
            phrase.types.clear()
            _add_name(phrase, token)
            return
        if low in ("one", "single", "a", "an"):
            single = True
            phrase.per_each |= low in ("a", "an") and phrase.plural
        elif singular(low) in TYPES:
            phrase.types[:] = [TYPES[singular(low)]]
            phrase.one_file = single and not phrase.per_each
            phrase.formatted = True
            phrase.formats_all = low.endswith("s")
            return
        elif low not in DETERMINERS | {"separate", "individual"}:
            return


def share_noun(phrases: list[tuple[str, Phrase]]) -> None:
    """Give "the 2023 and 2024 PDFs" two files, and "Pride and Prejudice epub" one."""
    run: list[Phrase] = []
    for separator, phrase in phrases:
        joins = separator != "or" and not phrase.determined and not phrase.has_address
        if run and joins and phrase.noun and not phrase.names:
            _share_amount(run, phrase)
            run = []
        elif phrase.names_a_file or phrase.preposition or phrase.pronoun:
            run = []
        elif not run or joins:
            run.append(phrase)
        else:
            run = [phrase]


def _share_amount(run: list[Phrase], last: Phrase) -> None:
    group = [*run, last]
    determined = run[0].determined
    if all(p.number and p.number.year for p in group):
        amounts = [(1, last.plural)] * len(group) if last.plural else None
    elif all(p.lead & ORDINALS for p in group):
        amounts = [(1, True)] * len(group)
    elif all(p.number and p.number.value for p in group):
        if not all(p.head for p in run):  # "2,3 PDFs" is not a list of five.
            lowest = min(p.number.value for p in group)
            amounts = [(0, True)] * len(run) + [(lowest, False)]
        else:
            amounts = [(p.number.value, p.number.exact) for p in group]
    elif last.number and run[-1].numbered:
        amounts = [(1, False)] * len(group)  # "Harry Potter 1 and 2 epubs"
    elif run[0].number and last.plural and not any(p.number for p in group[1:]):
        # "5 cat and dog photos"
        amounts = [(0, True)] * len(run) + [(run[0].number.value or 1, run[0].number.exact)]
    elif last.number or any(p.number for p in run):
        return
    elif last.plural and all(_is_title(p) for p in group):
        amounts = [(1, determined)] * len(group)
    else:
        # "Pride and Prejudice PDF" is one book. "Dune and Emma PDF" can be two.
        # A singular format after two titles proves neither, so the count stays open.
        titled_singular = not last.plural and all(_is_title(phrase) for phrase in group)
        amounts = [(0, True)] * len(run) + [(1, not last.plural and not titled_singular)]
    for index, phrase in enumerate(group):
        phrase.share = amounts[index] if amounts else (int(phrase is last), phrase is not last)
        phrase.noun, phrase.plural = phrase.noun or last.noun, last.plural
        phrase.types = phrase.types or list(last.types)


def _is_title(phrase: Phrase) -> bool:
    """True when the modifier before the noun is written as a name, such as "French"."""
    first = phrase.head[0] if phrase.head else None
    if first is None or noun_of(first.low):
        return False
    return first.kind == QUOTE or first.text[0].isupper()
