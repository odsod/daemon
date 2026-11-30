"""The ``recorder`` config section (ADR-0026)."""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

from odsod_daemon.lib import paths


class Device(BaseModel):
    name: str
    serial: str
    profile: str

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        return paths.check_host(value)


class RecorderConfig(BaseModel):
    devices: list[Device] = Field(default_factory=list)
