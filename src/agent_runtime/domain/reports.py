"""Transitional typed output boundary: the NotesReport schema until schema-driven output."""

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ReportSource(BaseModel):
    """A reference to a note file with a supporting quote from it."""

    model_config = ConfigDict(extra="forbid")

    file: str = Field(min_length=1)
    quote: str = Field(min_length=1)

    @field_validator("file", "quote")
    @classmethod
    def _must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value


class NotesReport(BaseModel):
    """Transitional typed result schema of a Run (replaced by profile JSON Schema later)."""

    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=1)
    entities: list[str] = Field(min_length=1)
    observations: list[str] = Field(min_length=1)
    sources: list[ReportSource] = Field(min_length=1)

    @field_validator("summary")
    @classmethod
    def _summary_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("entities", "observations")
    @classmethod
    def _items_must_not_be_blank(cls, values: list[str]) -> list[str]:
        if any(not value.strip() for value in values):
            raise ValueError("items must not be blank")
        return values
