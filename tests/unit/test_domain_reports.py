"""Domain contract tests for the typed NotesReport model."""

import pytest
from pydantic import ValidationError

from agent_runtime.domain.reports import NotesReport, ReportSource

VALID_REPORT = {
    "summary": "Notes cover books, travel and recipes.",
    "entities": ["Dune", "Lisbon", "Borscht"],
    "observations": ["Dune is a novel by Frank Herbert.", "Lisbon is best in spring."],
    "sources": [
        {
            "file": "/data/books.md",
            "quote": "Dune by Frank Herbert is a landmark of science fiction.",
        }
    ],
}


def test_valid_report_is_accepted_and_round_trips_through_json() -> None:
    report = NotesReport.model_validate(VALID_REPORT)

    assert report.summary == "Notes cover books, travel and recipes."
    assert report.entities == ["Dune", "Lisbon", "Borscht"]
    assert report.observations == ["Dune is a novel by Frank Herbert.", "Lisbon is best in spring."]
    assert report.sources == [
        ReportSource(
            file="/data/books.md",
            quote="Dune by Frank Herbert is a landmark of science fiction.",
        )
    ]
    assert NotesReport.model_validate_json(report.model_dump_json()) == report


def test_free_text_is_not_accepted_as_a_report() -> None:
    with pytest.raises(ValidationError):
        NotesReport.model_validate("Here is a free-form summary of the notes.")


@pytest.mark.parametrize(
    "mutations",
    [
        {"summary": ""},
        {"summary": "   "},
        {"summary": None},
        {"entities": []},
        {"entities": [""]},
        {"entities": ["  "]},
        {"observations": []},
        {"observations": [""]},
        {"sources": []},
        {"sources": [{"file": "/data/books.md"}]},
        {"sources": [{"quote": "a quote"}]},
        {"sources": [{"file": "", "quote": "a quote"}]},
        {"sources": [{"file": "/data/books.md", "quote": "  "}]},
    ],
)
def test_report_rejects_missing_or_blank_required_content(mutations: dict[str, object]) -> None:
    payload = {**VALID_REPORT, **mutations}

    with pytest.raises(ValidationError):
        NotesReport.model_validate(payload)


def test_report_rejects_unknown_fields() -> None:
    payload = {**VALID_REPORT, "raw_text": "free text"}

    with pytest.raises(ValidationError):
        NotesReport.model_validate(payload)


def test_report_requires_all_top_level_fields() -> None:
    for field in ("summary", "entities", "observations", "sources"):
        payload = {key: value for key, value in VALID_REPORT.items() if key != field}
        with pytest.raises(ValidationError):
            NotesReport.model_validate(payload)
