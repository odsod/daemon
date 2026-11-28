"""The ``calendar`` config section."""

from __future__ import annotations

from pydantic import BaseModel, Field, model_validator

# A source name becomes a Secret Service attribute and part of a fix command.
NAME = r"^[a-z][a-z0-9-]{0,31}$"


class CalendarSource(BaseModel):
    name: str = Field(pattern=NAME)
    # The owner's addresses on this calendar; a declined one drops the event.
    owner_emails: list[str] = Field(default_factory=list)


class CalendarConfig(BaseModel):
    sources: list[CalendarSource] = Field(default_factory=list)
    poll_s: float = Field(default=300, gt=0)
    window_back_h: float = Field(default=48, gt=0)
    window_ahead_h: float = Field(default=24, gt=0)
    unavailable_s: float = Field(default=3600, gt=0)

    @model_validator(mode="after")
    def _names_are_unique(self) -> CalendarConfig:
        names = [source.name for source in self.sources]
        if len(names) != len(set(names)):
            raise ValueError("calendar source names must be unique")
        return self
