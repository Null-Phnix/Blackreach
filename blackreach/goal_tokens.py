"""Split a goal into whole tokens, so that no later rule reads half of a number or a name.

A paper id, a file name, a quoted title, a version and a number phrase such as
"twenty-five" or "3 to 5" are each one token.
"""

import re
from dataclasses import dataclass, replace
from typing import Optional

WORD, NUMBER, FILE, ID, URL, QUOTE, SEP = "word", "number", "file", "id", "url", "quote", "sep"

_WORDS = {
    word: i
    for i, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen "
        "fourteen fifteen sixteen seventeen eighteen nineteen".split()
    )
}
_WORDS.update(
    (word, 10 * i)
    for i, word in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)
)
_SCALES = {"dozen": 12, "hundred": 100, "thousand": 1000}
_NUMBER_WORDS = _WORDS.keys() | _SCALES.keys()
_MAX_DIGITS = 18

# The format each name or file ending asks for. An ending with no format here
# still marks a file name.
TYPES = {
    **{kind: kind for kind in ("pdf", "epub", "mobi", "azw3", "djvu", "html", "zip")},
    **{word: "image" for word in ("image", "photo", "picture", "wallpaper")},
    "txt": "text",
}
_ENDINGS = {
    **{kind: kind for kind in ("pdf", "epub", "mobi", "azw3", "djvu", "html", "zip")},
    **{ending: "image" for ending in ("jpg", "jpeg", "png", "gif", "webp")},
    "htm": "html",
    "txt": "text",
}
_OTHER_ENDINGS = (
    "7z|aac|apk|avi|bib|bz2|csv|deb|dmg|docx?|exe|flac|gz|iso|json|m4a|md|mkv|mov|mp3|mp4|"
    "msi|odp|ods|odt|ogg|parquet|pptx?|ps|rar|rpm|rtf|sql|srt|svg|tar|tex|tgz|tiff?|tsv|wav|"
    "webm|whl|xlsx?|xml|xz|ya?ml|zst"
)
_FILE_NAME = re.compile(
    r"[^\s/\\]*[^\s/\\.]\.(" + "|".join(_ENDINGS) + "|" + _OTHER_ENDINGS + ")", re.IGNORECASE
)
_PAPER_ID = re.compile(
    r"(?:arxiv:)?(?:\d{4}\.\d{4,5}|[a-z][a-z-]*(?:\.[a-z]{2})?/\d{7})(?:v\d+)?"
    r"|(?:doi:)?10\.\d{4,9}/\S+|rfc-?\d+|pmc\d+",
    re.IGNORECASE,
)
_ID_PREFIXES = {"arxiv", "doi", "ieee", "isbn", "iso", "pmcid", "pmid", "rfc", "rfcs"}
_ADDRESS = re.compile(r"[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}/\S*", re.IGNORECASE)
_WEB = re.compile(r"https?://\S+", re.IGNORECASE)
_QUOTED = re.compile(r'"[^"\n]{1,200}"|“[^”\n]{1,200}”|(?<!\w)[\'‘][^\'’\n]{1,200}[\'’](?!\w)')

_NEGATION = re.compile(
    r"\b(?:not|dont|never|avoid|without|cannot|cant)\b"
    r"|\bno\s+(?:downloads?|saving|fetching)\b",
    re.IGNORECASE,
)
_CLAUSE = re.compile(r"[.!?;](?:\s+|$)|\b(?:but|instead)\b", re.IGNORECASE)
_NOTHING_BUT = re.compile(r"\bnothing\s+(?:but|except)\b", re.IGNORECASE)
_NOT_MORE = re.compile(r"\bnot\s+(more|less|fewer)\s+than\b", re.IGNORECASE)
_NUMBER_SIGN = re.compile(r"\bno\.\s*(?=\d)", re.IGNORECASE)
_BULLET = re.compile(r"^(?:[-*•]|\d{1,3}[.)]) ")

# A protected token travels through the clause split as "<open>index<close>".
_OPEN, _CLOSE = "\ue000", "\ue001"
_PIECE = re.compile(
    _OPEN + r"\d+" + _CLOSE + r"|\d{1,3}(?:,\d{3})+(?!\d)\+?"
    r"|\w+(?:[-–—.'’&/+]\w+)*[+#%]*|[(),:&+/\n–—-]"
)
_RANGE = re.compile(r"(\d+)[-–—](\d+)")
_SEPARATORS = {"and", "plus", "then", "or", "nor", "&", "+", "/", ",", ":", "(", ")", "\n"}
_VAGUE = {"few", "many", "multiple", "numerous", "several", "some", "various"}
_VAGUE_OF = {
    "bunch", "collection", "dozens", "half", "handful", "hundreds", "lot", "lots", "most",
    "number", "series", "set", "thousands",
}


@dataclass(frozen=True)
class Token:
    text: str
    kind: str = WORD
    value: Optional[int] = None  # A number with no value is not one clear number.
    exact: bool = True
    grouped: bool = False  # Written as "2,000", which no year is.

    @property
    def low(self) -> str:
        return self.text.lower()

    @property
    def year(self) -> bool:
        return (
            self.kind == NUMBER
            and self.exact
            and not self.grouped
            and self.value is not None
            and 1800 < self.value < 2100
            and self.value % 100 > 0
        )


def file_type(name: str) -> Optional[str]:
    return _ENDINGS.get(name.rpartition(".")[2].lower())


def is_file_name(name: str) -> bool:
    return bool(_FILE_NAME.fullmatch(name.replace(" ", "_")))


def positive_clauses(text: str) -> list[str]:
    """A prohibition covers its list, but not a later affirmative clause."""
    text = _NOTHING_BUT.sub("only", text.replace("'", "").replace("’", ""))
    text = _NOT_MORE.sub(r"no \1 than", text)
    text = _NUMBER_SIGN.sub("number ", text)
    clauses = []
    for clause in _CLAUSE.split(text):
        negation = _NEGATION.search(clause)
        positive = (clause[: negation.start()] if negation else clause).strip()
        if positive:
            clauses.append(positive)
    return clauses


def requested_clauses(goal: str) -> str:
    return ". ".join(positive_clauses(_WEB.sub(" ", goal).strip().lower()))


def read_clauses(goal: str) -> list[list[Token]]:
    """The tokens of each affirmative clause, with number phrases already joined."""
    text = goal.strip().replace(_OPEN, "").replace(_CLOSE, "")
    if _QUOTED.fullmatch(text):
        text = text[1:-1]
    lines = [" ".join(line.split()) for line in text.splitlines()]
    text, kept = _protect("\n".join(_BULLET.sub(", ", line) for line in lines if line))
    return [_join_numbers(_split(clause, kept)) for clause in positive_clauses(text)]


def _protect(text: str) -> tuple[str, list[Token]]:
    """Swap names and addresses for marks, so their dots and words are not read as grammar."""
    kept: list[Token] = []

    def keep(token: Token) -> str:
        kept.append(token)
        return f"{_OPEN}{len(kept) - 1}{_CLOSE}"

    def quote(match):
        inner = match.group()[1:-1].strip()
        return keep(Token(inner, FILE if is_file_name(inner) else QUOTE))

    def chunk(match):
        whole = match.group()
        core = whole.strip("\"'“”‘’()[]{}<>*,;:!?.`")
        kind = _name_kind(core)
        if kind is None:
            return whole
        start = whole.index(core)
        return whole[:start] + " " + keep(Token(core, kind)) + " " + whole[start + len(core) :]

    text = _WEB.sub(lambda match: _keep_address(match.group(), keep), text)
    return re.sub(r"[^\s" + _OPEN + _CLOSE + r"]+", chunk, _QUOTED.sub(quote, text)), kept


def _keep_address(address: str, keep) -> str:
    core = address.rstrip(".,;:!?)]}'\"")
    return " " + keep(Token(core, URL)) + " " + address[len(core) :]


def _name_kind(core: str) -> Optional[str]:
    if _PAPER_ID.fullmatch(core):
        return ID
    if core.startswith(("~/", "./", "../", "/")):
        return QUOTE  # A folder to save into is neither a file name nor a list.
    if _FILE_NAME.fullmatch(core):
        return FILE
    return URL if _ADDRESS.fullmatch(core) else None


def _split(clause: str, kept: list[Token]) -> list[Token]:
    tokens: list[Token] = []
    for match in _PIECE.finditer(clause):
        piece = match.group()
        if piece[0] == _OPEN:
            tokens.append(kept[int(piece[1:-1])])
        elif piece.lower() in _SEPARATORS:
            tokens.append(Token(piece, SEP))
        elif "/" in piece or "+" in piece[:-1] or "&" in piece:
            tokens += _split_formats(piece)
        else:
            tokens += _classify(piece)
    return tokens


def _split_formats(piece: str) -> list[Token]:
    """ "PDF/EPUB" offers two formats. "AT&T" and "TCP/IP" stay names."""
    if piece.lower() == "and/or":
        return [Token("or", SEP)]
    parts = re.split(r"([/+&])", piece)
    if not all(singular(part.lower()) in TYPES for part in parts[::2]):
        return [Token(piece)]
    return [
        Token("or" if part == "/" else "and", SEP) if index % 2 else Token(part)
        for index, part in enumerate(parts)
    ]


def singular(word: str) -> str:
    return word[:-1] if word.endswith("s") else word


def _classify(piece: str) -> list[Token]:
    low = piece.lower()
    digits = low.rstrip("+").replace(",", "")
    if digits.isdecimal():
        return [_digits(piece, digits)]
    span = _RANGE.fullmatch(low)
    if span:
        first, last = (_digits(end, end) for end in span.groups())
        # "2020-2024" is a period, not an amount.
        return [Token(piece) if first.year and last.year else replace(first, text=piece, exact=False)]
    if re.fullmatch(r"\d+%", low):
        return [Token(piece, NUMBER, 1, exact=False)]
    if re.fullmatch(r"\d{1,2}x", low):
        return [Token(piece, NUMBER, int(low[:-1]))]
    # Screens are sold as 2k, 4k, 5k and 8k. Any other "k" is thousands.
    if re.fullmatch(r"\d{1,9}k", low) and low not in ("2k", "4k", "5k", "8k"):
        return [Token(piece, NUMBER, int(low[:-1]) * 1000, grouped=True)]
    parts = re.split(r"[-–—]", piece)
    if len(parts) > 1 and all(part.lower() in _NUMBER_WORDS for part in parts):
        return [Token(part) for part in parts]
    return [Token(piece)]


def _digits(text: str, digits: str) -> Token:
    # A longer run of digits has no usable value. Whoever counts with it refuses it.
    value = int(digits) if len(digits) <= _MAX_DIGITS else None
    return Token(text, NUMBER, value, exact=not text.endswith("+"), grouped="," in text)


def _join_numbers(tokens: list[Token]) -> list[Token]:
    for join in (_join_words, _join_digits, _join_ids, _join_ranges, _join_bounds):
        tokens = join(tokens)
    return tokens


def word_number(phrase: list[str]) -> Optional[int]:
    """Value of a run such as "twenty five" or "a dozen", or None when it is not one number."""
    words = list(phrase)
    if words[0] == "half":
        # Only "half a dozen", "half a hundred" and "half a thousand".
        return _SCALES[words[2]] // 2 if len(words) == 3 else None
    total = current = 0
    if words[0] in ("a", "an"):
        words, current = words[1:], 1
    for index, word in enumerate(words):
        if word == "and":
            continue
        if word in _WORDS:
            small, value = current % 100, _WORDS[word]
            # Only "twenty" may take a unit after it: "twenty-five".
            if small and not (small % 10 == 0 and small >= 20 and 0 < value < 10):
                return None
            current += value
        elif word == "dozen":
            if not 0 < current < 100 or index != len(words) - 1:
                return None
            current *= 12
        elif word == "hundred":
            if not 0 < current < 10:
                return None
            current *= 100
        else:
            # One "thousand" per number: "one thousand-two thousand" is a range.
            if total or not 0 < current < 1000:
                return None
            total, current = current * 1000, 0
    return total + current


def _join_words(tokens: list[Token]) -> list[Token]:
    result, index = [], 0
    lows = [token.low for token in tokens]
    while index < len(tokens):
        end = _word_run_end(lows, index)
        if end == index:
            result.append(tokens[index])
            index += 1
            continue
        text = " ".join(token.text for token in tokens[index:end])
        # "a dozen and a half" is not a dozen.
        whole = lows[end : end + 3] not in (["and", "a", "half"], ["and", "an", "half"])
        value = word_number(lows[index:end])
        result.append(Token(text, NUMBER, value, exact=whole))
        index = end if whole else end + 3
    return result


def _word_run_end(lows: list[str], start: int) -> int:
    index = start
    if lows[index] == "half" and lows[index + 1 : index + 2] in (["a"], ["an"]):
        index += 1
    if lows[index] in ("a", "an"):
        index += 1
        if index >= len(lows) or lows[index] not in _SCALES:
            return start
    if index >= len(lows) or lows[index] not in _NUMBER_WORDS:
        return start
    while index < len(lows):
        after_scale = lows[index - 1] in ("hundred", "thousand")
        if lows[index] == "and" and after_scale and lows[index + 1 : index + 2]:
            if lows[index + 1] not in _WORDS:
                break
        elif lows[index] not in _NUMBER_WORDS:
            break
        index += 1
    return index


def _join_digits(tokens: list[Token]) -> list[Token]:
    """ "10 000" and "2 hundred" are one number each."""
    result: list[Token] = []
    for token in tokens:
        last = result[-1] if result else None
        plain = last is not None and last.kind == NUMBER and last.value and last.exact
        if plain and re.fullmatch(r"[1-9]\d{0,2}(?: \d{3})*", last.text):
            if re.fullmatch(r"\d{3}", token.text) and last.value < 10**15:
                value = last.value * 1000 + int(token.text)
                result[-1] = Token(f"{last.text} {token.text}", NUMBER, value, grouped=True)
                continue
        # "2 dozen" reaches here as a digit and a word run that has no value.
        if plain and last.text.isdecimal() and token.low in _SCALES and last.value < 10**9:
            value = last.value * _SCALES[token.low]
            result[-1] = Token(f"{last.text} {token.text}", NUMBER, value, grouped=True)
            continue
        result.append(token)
    return result


def _join_ids(tokens: list[Token]) -> list[Token]:
    """ "RFC 9110" is one name. In "RFCs 9110 and 9111" both numbers are."""
    result: list[Token] = []
    prefix = ""
    for token in tokens:
        last = result[-1] if result else None
        opened = last is not None and last.kind == WORD and last.low in _ID_PREFIXES
        if opened and token.kind == ID:
            result[-1] = token
            continue
        named = token.kind == NUMBER and token.text.isdecimal() and len(token.text) >= 3
        if opened and named:
            prefix = singular(last.low).upper()
            result[-1] = Token(f"{prefix} {token.text}", ID)
            continue
        if named and prefix and last.kind == SEP and last.low in ("and", ",", "or", "&"):
            result.append(Token(f"{prefix} {token.text}", ID))
            continue
        if token.kind not in (SEP, ID):
            prefix = ""
        result.append(token)
    return result


def _join_ranges(tokens: list[Token]) -> list[Token]:
    """ "3 to 5", "2 or 3" and "between 3 and 5" ask for at least the lower number."""
    result: list[Token] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        between = token.low == "between" and _is_number(tokens, index + 1)
        first = index + 1 if between else index
        link = tokens[first + 1].low if first + 1 < len(tokens) else ""
        links = ("and", "to", "-", "–", "—") if between else ("to", "or", "-", "–", "—")
        if _is_number(tokens, first) and link in links and _is_number(tokens, first + 2):
            result.append(_lower(tokens[first], tokens[first + 2], link))
            index = first + 3
            continue
        result.append(Token(",", SEP) if token.low in ("-", "–", "—") else token)
        index += 1
    return result


def _is_number(tokens: list[Token], index: int) -> bool:
    return index < len(tokens) and tokens[index].kind == NUMBER


def _lower(first: Token, last: Token, link: str) -> Token:
    values = [token.value for token in (first, last) if token.value is not None]
    text = f"{first.text} {link} {last.text}"
    if len(values) < 2 or (first.year and last.year):
        return Token(text, NUMBER, None, exact=False)
    return Token(text, NUMBER, min(values), exact=False)


# What a phrase in front of a number does to it. None keeps the number itself.
_FLOORS = {
    "at least": 0, "minimum of": 0, "no fewer than": 0, "no less than": 0,
    "more than": 1, "over": 1,
}
_CEILINGS = {"up to", "at most", "no more than", "fewer than", "less than", "maximum of"}
_AMOUNTS = {"couple": (2, False), "pair": (2, True)}


def _join_bounds(tokens: list[Token]) -> list[Token]:
    """Read "at least 6", "up to 5", "a couple of" and "3 or more" as one number."""
    result: list[Token] = []
    index = 0
    while index < len(tokens):
        size, token = _bound_at(tokens, index)
        article = result and result[-1].low in ("a", "an", "as") and token.kind == NUMBER
        if article and tokens[index].kind == WORD:
            result.pop()
        index += size
        tail = " ".join(token.low for token in tokens[index : index + 2])
        if token.kind == NUMBER and tail in ("or more", "or so"):
            token, index = replace(token, exact=False), index + 2
        elif token.kind == NUMBER and tail in ("or fewer", "or less"):
            token, index = replace(token, value=1, exact=False), index + 2
        result.append(token)
    return result


def _bound_at(tokens: list[Token], index: int) -> tuple[int, Token]:
    token = tokens[index]
    for size in (3, 2, 1):
        number = tokens[index + size] if index + size < len(tokens) else None
        if number is None or number.kind != NUMBER:
            continue
        phrase = " ".join(word.low for word in tokens[index : index + size])
        text = f"{phrase} {number.text}"
        if phrase in _FLOORS and number.value is not None:
            return size + 1, Token(text, NUMBER, number.value + _FLOORS[phrase], exact=False)
        if phrase in _CEILINGS:
            return size + 1, Token(text, NUMBER, 1, exact=False)
    counted = index + 1 < len(tokens) and tokens[index + 1].low == "of"
    article = index > 0 and tokens[index - 1].low in ("a", "an")
    if token.low in _AMOUNTS and (counted or article):
        value, exact = _AMOUNTS[token.low]
        return 1 + counted, Token(token.text, NUMBER, value, exact)
    measure = index > 0 and tokens[index - 1].low == "the"  # "the number of PDFs" is a fact.
    vague = token.low in _VAGUE or (counted and token.low in _VAGUE_OF and not measure)
    if token.kind == WORD and vague:
        return 1 + counted, Token(token.text, NUMBER, 1, exact=False)
    return 1, token
