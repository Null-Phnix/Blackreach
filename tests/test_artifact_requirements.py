"""Caller constraints survive serialization. Model guesses cannot relax them."""

import pytest

from blackreach.artifact_requirements import (
    ArtifactRequirement,
    artifact_requirement_for_goal,
    infer_artifact_type,
)
from blackreach.content_verify import FileType


@pytest.mark.parametrize(
    ("goal", "kind"),
    [
        ("Download the PDF, not HTML", "pdf"),
        ("Get the PDF", "pdf"),
        ("Download three PDFs and summarize them", "pdf"),
        ("Fetch the top 1,000 PDFs", "pdf"),
        ("Get the most downloaded PDF", "pdf"),
        ("Save a PDF of the HTML page", "pdf"),
        ("Download the PDF about HTML from https://example.org/archive.zip", "pdf"),
        ("Download a ZIP containing PDFs", "zip"),
        ("Do not download images. Save two EPUBs.", "epub"),
        ("Don't download the PDF, but save the HTML.", "html"),
        ("Download the report in PDF format", "pdf"),
        ("Download the 2024 report.pdf", "pdf"),
        ("Grab the Kindle book as AZW3", "azw3"),
        ("Download an image and a photo", "image"),
        ("Save the text file", "text"),
        ("Download a TXT file", "text"),
        ("Download the PDF from the site and a PDF from the mirror", "pdf"),
        ("Download one PDF, then compare it with the HTML source", "pdf"),
        ("Get the author of the PDF", None),
        ("Download the PDF metadata", None),
        ("Download a list of PDF links", None),
        ("Download a paper about PDF compression", None),
        ("Download the files from the HTML page", None),
        ("Download a file. Open a PDF for reference.", None),
        ("Read the PDF and download the file", None),
        ("Download a file from https://example.org/file.pdf", None),
        ("Download 0 PDFs", None),
        ("Don't download the PDF", None),
        ("Download anything except PDFs", None),
        ("Download a report, no HTML", None),
        ("Don't save the PDF or HTML", None),
        ("Save a PDF and an EPUB", None),
        ("Download one PDF from this site and HTML from the other", None),
        ("Download a PDF or a CSV", None),
        ("Save a PDF and download another file", None),
        ("Download PDF/HTML", None),
        ("Save the EPUB. Download the PDF too.", None),
    ],
)
def test_infer_format_only_for_unambiguous_objects(goal, kind):
    assert infer_artifact_type(goal) == kind


def test_explicit_contract_overrides_inference_and_round_trips():
    policy = ArtifactRequirement("HTML", "Ab" * 32)
    assert policy.file_type is FileType.HTML
    assert policy.to_dict() == {"expected_type": "html", "sha256": "ab" * 32}
    assert ArtifactRequirement.from_dict(policy.to_dict()) == policy
    assert artifact_requirement_for_goal("Download the PDF", policy) == policy


def test_digest_only_request_preserves_inferred_format():
    policy = ArtifactRequirement(sha256="AB" * 32)
    assert artifact_requirement_for_goal("Download the PDF", policy) == ArtifactRequirement(
        "pdf", "ab" * 32
    )


@pytest.mark.parametrize("value", [None, {}, {"expected_type": None, "sha256": None}])
def test_legacy_empty_contract(value):
    assert ArtifactRequirement.from_dict(value) == ArtifactRequirement()


@pytest.mark.parametrize(
    "value",
    [
        False,
        [],
        "pdf",
        {"type": "pdf"},
        {"expected_type": "unknown"},
        {"expected_type": ""},
        {"expected_type": "csv"},
        {"expected_type": []},
        {"sha256": b"00" * 32},
        {"sha256": "a" * 63},
        {"sha256": "a" * 65},
        {"sha256": "g" * 64},
        {"sha256": "a" * 64 + "\n"},
        {"sha256": ""},
    ],
)
def test_malformed_contract_cannot_silently_lose_constraints(value):
    with pytest.raises(ValueError):
        ArtifactRequirement.from_dict(value)
