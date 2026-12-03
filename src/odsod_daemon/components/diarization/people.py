"""The owner's people: names, vault entities, aliases and voice references.

``config/people.yaml`` is a list of entries (ADR-0028). An entry has ``name``
and may have ``entity``, ``aliases`` and ``voices``. Other keys are kept for
agents and tools; the daemon ignores them. The file lives in the brain vault
and holds names and references only, never embeddings.

This module follows ``lib/glossary.py``: ``load`` raises on a bad file, so
``odsodctl config check`` can report it, and ``current`` logs a warning and
gives nothing, so a bad file never stops diarization.
"""

from __future__ import annotations

import logging
from pathlib import Path

import yaml
from pydantic import ValidationError

from odsod_daemon.components.diarization.contract import Person
from odsod_daemon.lib import paths

log = logging.getLogger(__name__)

FILE = "people.yaml"


def path(roots: paths.Roots | None = None) -> Path | None:
    """The people file, or None when the owner has none."""
    found = (roots or paths.roots()).config / FILE
    return found if found.exists() else None


def load(roots: paths.Roots | None = None) -> list[Person]:
    """Read the people file. Raise ValueError on a bad YAML file."""
    found = path(roots)
    if found is None:
        return []
    try:
        raw = yaml.safe_load(found.read_text())
        # An empty file means no people; any other non-list is an error.
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise ValueError("people.yaml must be a list of entries")
        return [Person.model_validate(item) for item in raw]
    except (yaml.YAMLError, ValidationError) as error:
        raise ValueError(f"bad people.yaml: {error}") from error


def current(roots: paths.Roots | None = None) -> list[Person]:
    """Read the people file for a run. A bad file logs and gives none, so
    diarization still clusters and numbers voices; ``config check`` reports
    the error."""
    try:
        return load(roots)
    except ValueError as error:
        log.warning("%s; matching no people", error)
        return []
