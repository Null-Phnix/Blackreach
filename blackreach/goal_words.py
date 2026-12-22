"""The words the goal rules know, by the part they play in a request."""

import re
from typing import Optional

from blackreach.goal_tokens import singular


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


STRONG_VERBS = _words("download fetch save grab")
WEAK_VERBS = _words("get need want collect give obtain retrieve")
OTHER_VERBS = _words(
    "analyse analyze answer avoid browse check choose cite click close combine compare confirm "
    "continue convert copy count delete describe discuss email ensure enter exclude explain "
    "extract fill find finish go highlight identify ignore inspect keep list log make merge move "
    "navigate note omit open organize pick press print provide put quote read record remove rename "
    "repeat report return review scroll search see select send share show skip sort stop store "
    "submit summarise summarize summize tell translate type unzip upload use verify view visit "
    "wait write"
)
# These are also nouns: "the paper and report" names two files.
NOUN_LIKE = _words(
    "answer close copy count email highlight list log note open print quote record report review "
    "select share show store type view"
)
AFTER_VERB = _words(
    "a all an any back both each every how it me my on our that the their them these this those "
    "to us what when where which whether who why"
)
NOT_A_VERB_AFTER = _words("a an any each every free latest my of per that the this your")
NOT_A_VERB_BEFORE = _words(
    "area button buttons count counts directory folder icon limit link links manager menu option "
    "options page pages section site size speed tab url"
)
# Words that may stand between a clause start and its verb.
LEAD_IN = _words(
    "also and can could finally first go help i id just kindly let lets like me must next now "
    "please should to try we will would you"
)

FILE_NOUNS = _words(
    "album apk appendix archive article assignment attachment audio audiobook backup bibliography binary book "
    "booklet brochure bulletin card catalog catalogue certificate changelog chapter "
    "checkpoint clip comic contract copy csv cv dataset deck diagram dissertation doc document "
    "docx draft drawing ebook edition episode epub exam file filing font form guide handbook "
    "handout icon illustration image installer invoice iso issue item journal json leaflet lecture "
    "letter logo magazine manual manuscript map memo mobi model monograph mp3 mp4 newsletter note "
    "notebook novel package part pdf photo photograph picture podcast poster ppt pptx preprint "
    "presentation proposal publication receipt recording release report resume rfc scan schedule "
    "screenshot sheet slide song specification spreadsheet standard statement story study subtitle "
    "supplement syllabus template textbook thesis track transcript tutorial version video volume "
    "wallpaper whitepaper workbook worksheet xls xlsx zip azw3 djvu html txt paper png jpg jpeg gif"
)
IRREGULAR = {
    "appendices": "appendix", "bibliographies": "bibliography", "binaries": "binary",
    "copies": "copy", "data": "dataset", "dissertations": "dissertation", "stories": "story",
    "studies": "study", "syllabi": "syllabus", "theses": "thesis",
}
SINGULAR_S = _words("appendix syllabus thesis analysis")
# "Get the PDF" asks for a file, "get the report" for information. The verb
# "get" therefore needs one of these or a named format.
PLAIN_FILES = _words(
    "file pdf epub mobi image photo picture wallpaper paper book ebook document chapter volume "
    "copy item"
)
# "the PDF metadata" and "a PDF reader" are not PDFs.
NOT_THE_FILE = _words(
    "abstract app author converter count editor formatting instruction link list manager metadata "
    "name plugin price reader reference size software summary title tool tutorial url viewer"
)
MEASURES = _words("amount count number size total")  # "the number of PDFs" is not a PDF.
ANY_KIND = _words("copy edition file format one version")
UNITS = _words(
    "bit character day dpi gb gib hour inch kb line mb megabyte mib min minute month p page pg "
    "pixel px sec second star tb week word year"
)
ORDINALS = _words("first second third fourth fifth sixth seventh eighth ninth tenth last")
NTH = re.compile(r"\d+(?:st|nd|rd|th)")
ARTICLES = _words("a an the")
DETERMINERS = ARTICLES | _words(
    "all another any both each either every her his its my other our that their these this those "
    "your"
)
SKIPPED = DETERMINERS | ORDINALS | _words(
    "about additional also approximately around best current distinct different exactly extra "
    "following just latest me more most new newest next only other please recent remaining roughly "
    "separate top unique us"
)
ROUGHLY = _words("about approximately around roughly")
ONE_OF = ORDINALS | _words("any best either latest most newest next top")
EACH = _words("all each every")
PRONOUNS = _words("everything it one ones that them these they this those")

PREPOSITIONS = _words(
    "about across after as at before besides between by concerning containing covering during "
    "except excluding for from if in inside into near of on onto over per rather regarding since "
    "than that through to under until upon using via where which while who whose with within"
)
# These end the name only after its noun: "the published paper" but "papers published in 2020".
AFTER_NOUN = _words(
    "are available both called citing describing discussing entitled explaining filename hosted i "
    "is it listed located named published related released showing they titled we written you"
)
NAMED_BY = _words("called doi entitled filename for id identifier is named number of titled")
SOURCES = _words("at from in via")
QUESTIONS = _words("how what when where which who whose why")
RELATIVES = _words("that where which while who whose")
ASIDES = _words("each especially ideally like preferably such")
CONDITIONS = _words("else failing if otherwise unless")
PARTS = _words("including namely")


def noun_of(word: str) -> Optional[tuple[str, bool]]:
    """The singular file noun and whether the word is plural, or None for any other word."""
    if word in IRREGULAR:
        return IRREGULAR[word], True
    if word in FILE_NOUNS:
        return word, False
    base = singular(word)
    return (base, True) if base != word and base in FILE_NOUNS else None


def looks_plural(word: str) -> bool:
    known = noun_of(word)
    if known:
        return known[1]
    return word.endswith("s") and not word.endswith(("ss", "us", "is")) and word not in SINGULAR_S
