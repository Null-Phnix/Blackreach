"""Planning and completion must interpret the same request the same way."""

import time

import pytest

from blackreach.agent import download_quota, goal_needs_download
from blackreach.goal_engine import GoalEngine, GoalType
from blackreach.goal_requirements import _WORDS


@pytest.mark.parametrize(
    ("goal", "quota"),
    [
        ("Get the PDF", 1),
        ("Get 1,000 files", 1000),
        ("Download several documents", None),
        ("Do not click, submit forms, or download 4 images. Save two PDFs.", 2),
        ("Get the most downloaded PDF", 1),
        ("Get the wallpaper", 1),
        ("Get the image", 1),
        ("get the pdf about journalistic methods", 1),
        ("Get the author of the PDF", 0),
        ("Get the summary of the PDF", 0),
        ("Don't get the PDF", 0),
        ("Don't download 4 images. Save two documents.", 2),
        ("Do not download the PDF", 0),
        ("What is the download count?", 0),
        ("Visit https://example.org/download/4/file.pdf", 0),
        ("Summarize the PDF", 0),
        ("Open the PDF", 0),
        ("Download three PDFs", 3),
        ("Download the top five papers", 5),
        ("Download the 2024 paper", None),
        ("Download the 2024 report", None),
        ("Save 2024 PDF", None),
        ("Fetch the 1999 book", None),
        ("Download 2024 files", 2024),
        ("Fetch 10 papers from 2024", 10),
        ("Download the 2024 paper and download 3 files", 3),
        ("Download 2401.12345", None),
        ("download 2301.14378 and download 3 files", 3),
        ("download 3 files and 2301.14378", 3),
        ("Save 0701.00001", None),
        ("Grab 2401.00001v1", None),
        ("Download 10.1038/nature14539", None),
        ("Download the top 1,000 PDFs", 1000),
        ("Fetch the 1,000 PDFs", 1000),
        ("Please download 2,500 documents", 2500),
        ("Download 1,000 files", 1000),
        ("Download 0 files", 0),
        ("Download chapters 1, 2, and 3", None),
        ("Download chapters 1-10 of the manual", None),
        ("Download the paper", 1),
        ("Download file no. 3", None),
        # Counts written as words follow the same rules as digits.
        ("Download a dozen papers", 12),
        ("Download twenty files", 20),
        ("Download twenty-five PDFs", 25),
        ("Fetch eleven documents", 11),
        ("Download two dozen images", 24),
        ("Download a hundred papers", 100),
        ("Download one hundred and twenty files", 120),
        ("Download two thousand files", 2000),
        ("Download twenty files from 2024", 20),
        ("Download 2401.12345 and twenty files", 20),
        ("Download the two thousand twenty-four paper", None),
        ("Download the twenty twenty-four report", None),
        ("Download five to ten files", None),
        ("Download five-ten files", None),
        ("Download chapters five to 10", None),
        ("Download a couple of papers", None),
        ("Download dozens of papers", None),
        ("Download the one PDF", 1),
        ("Get twenty-five files", 25),
        ("Get the top one hundred and twenty papers", 120),
        ("Download ten to a dozen files", None),
        ("Download 10 to a dozen files", None),
        ("Download half a dozen papers", 6),
        ("Download a dozen and a half papers", None),
        ("Download two thousand and fifty files", 2050),
        ("Download one hundred thousand files", 100000),
        ("Download one thousand-two thousand files", None),
        ("Download three to half a dozen files", None),
        ("Download 3 to half a dozen files", None),
        ("Download three - half a dozen files", None),
        ("Get the twenty-five files", 25),
    ],
)
def test_shared_file_requirement(goal, quota):
    minimum = 1 if quota is None else quota
    plan = GoalEngine().decompose(goal)
    assert download_quota(goal) == quota
    assert goal_needs_download(goal) is (minimum > 0)
    assert (plan.goal_type == GoalType.DOWNLOAD) is (minimum > 0)
    assert plan.target_downloads == minimum
    assert (
        sum(t.expected_count for t in plan.subtasks if t.task_type == GoalType.DOWNLOAD) == minimum
    )


def test_large_request_uses_one_counted_download_task():
    goal = "Download 1,000,000 papers"
    assert download_quota(goal) == 1_000_000
    plan = GoalEngine().decompose(goal)
    assert plan.target_downloads == 1_000_000
    files = [t for t in plan.subtasks if t.task_type == GoalType.DOWNLOAD]
    assert len(files) == 1
    assert files[0].expected_count == 1_000_000 and not files[0].optional


def test_long_number_run_in_a_get_request_is_read_in_linear_time():
    # Each extra word once multiplied the ways a failed match could be split.
    goal = "Get " + "one " * 200 + "results"
    started = time.monotonic()
    assert download_quota(goal) == 0
    assert time.monotonic() - started < 2


_UNITS = "one two three four five six seven eight nine".split()
_TENS = [word for word, value in _WORDS.items() if value >= 20]
_GET_COUNTS = [(word, value) for word, value in _WORDS.items() if value >= 2] + [
    (f"{ten}-{unit}", _WORDS[ten] + _WORDS[unit]) for ten in _TENS for unit in _UNITS
]


@pytest.mark.parametrize(("phrase", "quota"), _GET_COUNTS)
def test_get_request_reads_every_teen_and_ten(phrase, quota):
    # A word that starts with a shorter one, such as "sixteen", must be read whole.
    goal = f"Get {phrase} files"
    assert download_quota(goal) == quota
    assert GoalEngine().decompose(goal).target_downloads == quota


def test_get_modifier_that_starts_with_a_number_word_still_asks_for_files():
    assert goal_needs_download("Get sixth edition files")
