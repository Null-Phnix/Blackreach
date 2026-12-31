"""One reading of a goal gives the count, the formats and the names."""

import time

import pytest

from blackreach.goal_progress import SavedFile, name_matches, still_missing
from blackreach.goal_requirements import requirements_for
from blackreach.run_requirements import CompletionPlan, RunRequirements

OPEN = None  # The count is not settled, so the run never ends by itself.


def read(goal):
    """Each item as (minimum, "pdf|epub"), and the count the run may stop at."""
    found = requirements_for(goal)
    return [(item.minimum, "|".join(item.types)) for item in found.items], found.file_count


@pytest.mark.parametrize(
    ("goal", "items", "count"),
    [
        # A number that belongs to a name, a source or a description counts nothing.
        ("Download the Windows 11 PDF", [(1, "pdf")], 1),
        ("Read 5 papers and download one PDF", [(1, "pdf")], 1),
        ("Download a PDF with 3 images", [(1, "pdf")], 1),
        ("Download RFC 9110 document", [(1, "")], 1),
        ("Download 100 Years of Solitude epub", [(1, "epub")], 1),
        ("Download the 12 page PDF", [(1, "pdf")], 1),
        ("Download 5 MB PDF", [(1, "pdf")], 1),
        ("Download two PDFs from page 3", [(2, "pdf")], 2),
        ("Download chapter 7 of the book", [(1, "")], 1),
        ('Download the PDF titled "10 rules for 5 people"', [(1, "pdf")], 1),
        ("Download 3 PDFs, then summarize 2 of them", [(3, "pdf")], 3),
        ("Download 2 PDFs and list 5 books", [(2, "pdf")], 2),
        # Lists.
        ("Download both papers", [(2, "")], 2),
        ("Download the PDF and the EPUB", [(1, "pdf"), (1, "epub")], 2),
        ("Download the PDF as well as the EPUB", [(1, "pdf"), (1, "epub")], 2),
        ("Download paper.pdf and slides.pdf", [(1, "pdf"), (1, "pdf")], 2),
        ("Download paper.pdf; slides.pdf", [(1, "pdf"), (1, "pdf")], 2),
        ("Download Dune.pdf. Emma.pdf", [(1, "pdf"), (1, "pdf")], 2),
        ("Download the PDF; the EPUB", [(1, "pdf"), (1, "epub")], 2),
        ("Download the Dune PDF. The Emma PDF.", [(1, "pdf"), (1, "pdf")], 2),
        ("Download 3 PDFs; 2 EPUBs", [(3, "pdf"), (2, "epub")], 5),
        ("Download the paper; the slides", [(1, ""), (1, "")], OPEN),
        ("Download Dune.pdf; Emma.pdf; Foundation.epub", [(1, "pdf"), (1, "pdf"), (1, "epub")], 3),
        ("Download 2 PDFs and 3 EPUBs", [(2, "pdf"), (3, "epub")], 5),
        ("Download 2 pdfs, 3 images & an epub", [(2, "pdf"), (3, "image"), (1, "epub")], 6),
        ("Download the PDF, then the EPUB", [(1, "pdf"), (1, "epub")], 2),
        ("Download the 2024 paper and download 3 files", [(1, ""), (3, "")], OPEN),
        ("Download:\n- the report\n- 2 images", [(1, ""), (2, "image")], 3),
        ("Download 3\nPDFs", [(3, "pdf")], 3),
        # A shared noun, and years that tell two files apart.
        ("Download the 2023 and 2024 PDFs", [(1, "pdf"), (1, "pdf")], 2),
        ("Download both the 2023 and 2024 reports", [(1, ""), (1, "")], 2),
        ("Download the English and French PDFs", [(1, "pdf"), (1, "pdf")], 2),
        ("Download the 2nd and 4th PDFs", [(1, "pdf"), (1, "pdf")], 2),
        ("Download 5 cat and dog photos", [(5, "image")], 5),
        # "or" offers a choice.
        ("Download PDF or EPUB", [(1, "pdf|epub")], 1),
        ("Download 2 PDFs or EPUBs", [(2, "pdf|epub")], 2),
        ("Download the EPUB, or if unavailable the PDF", [(1, "epub|pdf")], OPEN),
        ("Download the report as PDF, or HTML if there is no PDF", [(1, "pdf|html")], 1),
        ("Download the report in PDF or Word format", [(1, "")], OPEN),
        # A format belongs to the title before it, a plural one to the whole list.
        ("Download Dune (EPUB) and Emma (PDF)", [(1, "epub"), (1, "pdf")], 2),
        ('Download "Dune" as EPUB and "Emma" as PDF', [(1, "epub"), (1, "pdf")], 2),
        ("Get the 2023 and 2024 reports as PDFs", [(1, "pdf"), (1, "pdf")], 2),
        ("Download the report, version 3, as PDF", [(1, "pdf")], 1),
        # After a topic or a source, a new item needs its own article or number.
        ("Download the PDF about papers, books and images", [(1, "pdf")], 1),
        ("Download the paper about cats and the EPUB", [(1, ""), (1, "epub")], 2),
        ("Download 3 papers by Hinton and LeCun", [(3, "")], 3),
        ("Download two PDFs from Nature and one from Science", [(2, "pdf"), (1, "pdf")], 3),
        # Parts of a total do not add to it.
        ("Download 3 files: 2 PDFs and 1 EPUB", [(2, "pdf"), (1, "epub")], 3),
        ("Download 3 files, at least 2 PDFs", [(2, "pdf"), (1, "")], 3),
        ("Download six PDFs, three on bees and three on ants", [(3, "pdf"), (3, "pdf")], 6),
        ("Download the report and the slides as one PDF", [(1, "pdf")], 1),
        # Bounds.
        ("Download at least 6 PDFs", [(6, "pdf")], OPEN),
        ("Download between 3 and 5 PDFs", [(3, "pdf")], OPEN),
        ("Download up to 5 PDFs", [(1, "pdf")], OPEN),
        ("Download a couple of papers", [(2, "")], OPEN),
        ("Download a pair of PDFs", [(2, "pdf")], 2),
        ("Download a dozen papers", [(12, "")], 12),
        ("Download all the PDFs", [(1, "pdf")], OPEN),
        ("Download PDFs about bees", [(1, "pdf")], OPEN),
        ("Download 5 or fewer PDFs", [(1, "pdf")], OPEN),
        # Whole numbers.
        ("Download twenty-five PDFs", [(25, "pdf")], 25),
        ("Download 2,500 images", [(2500, "image")], 2500),
        ("Download 10 000 images", [(10_000, "image")], 10_000),
        # Other verbs, and words that point back.
        ("Find two PDFs about bees and download them", [(2, "pdf")], 2),
        ("Find the PDF and the EPUB and download both", [(1, "pdf"), (1, "epub")], 2),
        ("Read 5 papers, then download 2 of them", [(2, "")], 2),
        ("Download 3 PDFs and save them to ~/papers", [(3, "pdf")], 3),
        ("Do not download the EPUB. Download the 2 PDFs", [(2, "pdf")], 2),
        ("Download the PDF, not the EPUB", [(1, "pdf")], 1),
        ("Download Dune. It is a novel.", [(1, "")], 1),
        ("Download the PDF. The author is Frank Herbert.", [(1, "pdf")], 1),
        ("Download Dune. Then summarize the reviews.", [(1, "")], 1),
        ("Download, read and summarize 3 papers", [(3, "")], 3),
        ("Download 0 files", [], 0),
        ("Summarize the 3 PDFs", [], 0),
    ],
)
def test_goal_is_read_as_a_list_of_files(goal, items, count):
    assert read(goal) == (items, count)


@pytest.mark.parametrize(
    "goal",
    [
        "Are there any EPUBs on this site?",
        "Which of the 4 wallpapers is the largest?",
        "When was the PDF last updated?",
        "Is there a download link for the PDF?",
        "What PDFs can I download from this page?",
        "On this page, how many photos are there?",
        "Tell me how many EPUBs the author has",
        "Get the number of PDFs on the page",
        "Can the PDF be opened without a password?",
    ],
)
def test_question_about_files_needs_no_file(goal):
    assert read(goal) == ([], 0)


@pytest.mark.parametrize(
    ("goal", "minimum"),
    [
        ("Could you fetch both EPUBs?", 2),
        ("Can I get the PDF?", 1),
        ("How many PDFs are there? Download 2 of them", 2),
        ("Which PDF is the newest? Find it and download", 1),
        ("Is the PDF free, and can you download it?", 1),
        ("3 PDFs about bees please?", 3),
        ("How to Cook epub", 1),
        ("Who Moved My Cheese pdf", 1),
    ],
)
def test_request_in_the_form_of_a_question_still_needs_its_files(goal, minimum):
    assert requirements_for(goal).file_count == minimum


@pytest.mark.parametrize(
    ("goal", "items", "count"),
    [
        ("Download the PDF of 5 poems and 2 stories", [(1, "pdf")], 1),
        ("Download an EPUB about 2 wars, 3 kings and 4 maps", [(1, "epub")], 1),
        # The second number could be a request, so the lower count stays open.
        ("Download 2 PDFs on 3 topics and 1 EPUB", [(2, "pdf")], OPEN),
        ("Download a report on 5 cities and 4 photos", [(1, "")], OPEN),
        ("Download 3 PDFs about 6 rivers and 1 PNG", [(3, "pdf")], OPEN),
        # A topic without its own number, an article or the same preposition ends it.
        ("Download an EPUB about kings and 4 maps", [(1, "epub"), (4, "")], 5),
        ("Download a PDF about 2 wars and the EPUB", [(1, "pdf"), (1, "epub")], 2),
        ("Download one PDF on 2 wars and one on 3 kings", [(1, "pdf"), (1, "pdf")], 2),
        ("Download 2 PDFs from 3 sites and 4 photos", [(2, "pdf"), (4, "image")], 6),
    ],
)
def test_numbers_in_a_counted_topic_belong_to_the_topic(goal, items, count):
    assert read(goal) == (items, count)


@pytest.mark.parametrize(
    ("goal", "items", "count"),
    [
        ("Grab 4 photos of cats and 3 of dogs", [(4, "image"), (3, "image")], 7),
        ("Fetch 5 songs by Abba, 2 of Queen and 1 of Blur", [(5, ""), (2, ""), (1, "")], 8),
        ("Download a photo of Rome and one of the Eiffel Tower", [(1, "image")] * 2, 2),
        ("Download several photos of Oslo and 2 of Rome", [(1, "image"), (2, "image")], OPEN),
        # "of" with a noun or a pronoun names its own files.
        ("Download 2 PDFs about bees and 3 of the images", [(2, "pdf"), (3, "image")], 5),
        ("Download 4 PDFs and 2 of them as EPUB", [(2, "epub"), (2, "pdf")], 4),
    ],
)
def test_bare_number_before_of_repeats_the_noun(goal, items, count):
    assert read(goal) == (items, count)


@pytest.mark.parametrize(
    ("goal", "minimum"),
    [
        ("Download six PDFs, three about bees and two about ants", 6),
        ("Download 5 papers, two from arXiv and two from Nature", 5),
        ("Download 4 PDFs, one about bees", 4),
        ("Download 5 files, 3 PDFs", 5),
        # More parts than the total: the parts ask for 4 files, and never for 3 and 4 together.
        ("Download 3 PDFs, 2 about bees and 2 about ants", 4),
    ],
)
def test_total_and_described_parts_are_never_added_together(goal, minimum):
    requirements = requirements_for(goal)
    assert (requirements.minimum_files, requirements.file_count) == (minimum, OPEN)


@pytest.mark.parametrize(
    ("goal", "names"),
    [
        ("Download paper.pdf and slides.pdf", ["paper.pdf", "slides.pdf"]),
        ('Download "my report.pdf"', ["my report.pdf"]),
        ("Download arXiv 1706.03762 and 1810.04805", ["1706.03762", "1810.04805"]),
        ("Download the paper with DOI 10.1038/nature14539", ["10.1038/nature14539"]),
        ("Download RFCs 9110 and 9111", ["RFC 9110", "RFC 9111"]),
        ("Download 3 files including report.pdf", ["report.pdf"]),
    ],
)
def test_names_and_ids_are_kept(goal, names):
    assert [name for item in requirements_for(goal).items for name in item.names] == names


@pytest.mark.parametrize(
    ("requested", "saved", "matches"),
    [
        ("paper.pdf", "paper.pdf", True),
        ("paper.pdf", "paper_1.pdf", True),
        ("my report.pdf", "My_Report.PDF", True),
        ("paper.pdf", "paper.epub", False),
        ("paper.pdf", "whitepaper.pdf", False),
        ("1706.03762", "1706.03762v5.pdf", True),
        ("arXiv:1706.03762", "arxiv_1706-03762.pdf", True),
        ("10.1038/nature14539", "nature14539.pdf", True),
        ("RFC 9110", "rfc9110.html", True),
        ("RFC 911", "rfc9110.html", False),
    ],
)
def test_saved_name_is_compared_with_the_requested_one(requested, saved, matches):
    assert name_matches(requested, saved) is matches


def saved(*kinds):
    return [SavedFile(f"file{n}", frozenset(kind.split())) for n, kind in enumerate(kinds)]


@pytest.mark.parametrize(
    ("goal", "kinds", "files"),
    [
        ("Download 2 PDFs and 3 EPUBs", ["pdf"] * 5, 3),
        ("Download 2 PDFs and 3 EPUBs", ["pdf"] * 2 + ["epub"] * 3, 0),
        ("Download PDF or EPUB", ["epub"], 0),
        ("Download PDF or EPUB", ["image"], 1),
        # The EPUB is a ZIP file too, so it has to make room for the plain ZIP.
        ("Download the zip and the EPUB", ["epub zip", "zip"], 0),
        ("Download the zip and the EPUB", ["zip", "zip"], 1),
        ("Download the PDF and 1 file", ["pdf", "image"], 0),
    ],
)
def test_each_format_needs_its_own_files(goal, kinds, files):
    assert still_missing(requirements_for(goal).items, saved(*kinds)).files == files


def test_missing_files_are_named_by_format():
    missing = still_missing(requirements_for("Download 2 PDFs and 3 EPUBs").items, saved("pdf"))
    assert missing.explain(5) == (
        "Only 1 of 5 required files verified. Still missing: 1 pdf, 3 epub."
    )


@pytest.mark.parametrize(
    ("goal", "count", "items"),
    [
        ("Download several PDFs", 4, [(4, "pdf")]),
        ("Download the 2 PDFs", 1, [(1, "pdf")]),
        ("Download 2 PDFs and 3 EPUBs", 5, [(2, "pdf"), (3, "epub")]),
        ("Download 2 PDFs and 3 EPUBs", 3, [(3, "pdf|epub")]),
        ("Download the PDF and the EPUB", 4, [(1, "pdf"), (1, "epub"), (2, "pdf|epub")]),
    ],
)
def test_count_from_the_caller_replaces_the_guess(goal, count, items):
    plan = RunRequirements(minimum_files=count).resolve(goal)
    assert [(item.minimum, "|".join(item.types)) for item in plan.goal.items] == items
    assert plan.goal.auto_complete_at == count


def test_prompt_tells_the_model_what_is_unclear_and_what_is_named():
    hint = RunRequirements().resolve("Download all the PDFs and slides.pdf").prompt_hint()
    assert "At least 2 distinct verified file(s)" in hint
    assert 'unclear for: ["all the PDFs"]' in hint
    assert 'Named files: ["slides.pdf"]' in hint
    assert "unclear" not in RunRequirements().resolve("Download 2 PDFs").prompt_hint()


@pytest.mark.parametrize(("count", "auto"), [(3, 3), (None, None), (0, None)])
def test_checkpoint_of_the_first_version_is_still_read(count, auto):
    old = {
        "version": 1,
        "file_count": count,
        "minimum_sources": 0,
        "require_answer": False,
        "expected_type": "pdf" if count else None,
        "sha256": None,
    }
    plan = CompletionPlan.from_dict(old, RunRequirements())
    assert plan.goal.minimum_files == (1 if count is None else count)
    assert plan.goal.auto_complete_at == auto
    assert CompletionPlan.from_dict(plan.to_dict(), RunRequirements()) == plan


@pytest.mark.parametrize(
    "piece",
    [
        "1", "1,", "a,", "a.", "a-", "1-2-", "one ", "hundred and ", "a dozen ", "\n- ", "(", ")",
        "' ", '" ', "the PDF and ", "or the PDF ", "rfc 911 and ", "a.pdf ", "10.1000/", "a/b/",
        "any ", "how ", "about 2 ", "2 of a ", "between 1 and ", "at least ", "no. 3 ", "download 3 PDFs ", ": 2 files, ", "as ", "of ",
    ],
)  # fmt: skip
def test_long_goal_is_read_in_linear_time(piece):
    goal = "Download " + (piece * 20_000)[:20_000] + " PDFs"
    started = time.monotonic()
    try:
        RunRequirements().resolve(goal).prompt_hint()
    except ValueError as error:
        assert "too large" in str(error)
    # The slowest shape takes about 0.3 seconds. A quadratic rule takes minutes.
    assert time.monotonic() - started < 5
