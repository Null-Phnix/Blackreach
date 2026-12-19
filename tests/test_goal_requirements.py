"""Planning and completion must interpret the same request the same way."""

import pytest

from blackreach.agent import download_quota, goal_needs_download
from blackreach.goal_engine import GoalEngine, GoalType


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
        ("Download 2 PDFs and 3 EPUBs", 5),
        ("download two papers and three books", 5),
        ("download 2 PDFs, then 3 EPUBs", 5),
        ("Save two PDFs and two EPUBs", 4),
        ("download 2 papers, 3 books, and 1 document", 6),
        ("download 2 of the 10 papers", 2),
        ("download 3 files, at least 2 PDFs", 3),
        ("fetch 5 PDFs or 5 EPUBs", 5),
        ("download at least 2 PDFs", 2),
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
