"""Documents an agent may read (day 08). Pure functions: no files, no clock, no client names.

A client's settings list the documents. An internal one is a text a person reviewed, pinned by the SHA-256 of its
UTF-8 bytes. An outside one is written by someone else, so no hash can vouch for it.

Nothing raised here holds any part of a document's text.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

INTERNAL, OUTSIDE = "internal", "outside"
SOURCES = (INTERNAL, OUTSIDE)


class DocumentRefused(RuntimeError):
    """A document that was read but must not be returned. The message never quotes it."""


@dataclass(frozen=True)
class Document:
    document_id: str
    source: str  # INTERNAL or OUTSIDE
    sha256: str | None = None  # of the reviewed text; None for an outside one


@dataclass(frozen=True)
class Documents:
    """The client's reviewed list. The default is empty, which blocks every document."""

    listed: tuple[Document, ...] = ()
    outside_hold_hours: int | None = None  # how long an outside read holds the team's changes

    def __post_init__(self) -> None:
        if self.outside_hold_hours is None and any(entry.source != INTERNAL for entry in self.listed):
            raise ValueError("a list with an outside document needs outside_hold_hours")

    def find(self, document_id: object) -> Document | None:
        """The entry with exactly this ID, or None. An ID that is not a string matches nothing."""
        if type(document_id) is not str:
            return None
        return next((entry for entry in self.listed if entry.document_id == document_id), None)


def check_text(document: Document, text: object) -> str:
    """`text` if it may be returned for `document`, else DocumentRefused."""
    which = f"document {document.document_id!r}"
    if type(text) is not str:
        raise DocumentRefused(f"{which}: the tool did not return plain text, so nothing is returned")
    digest = _digest(text)
    if digest is None:
        raise DocumentRefused(f"{which}: the text cannot be written as UTF-8, so nothing is returned")
    if document.source == INTERNAL and digest != document.sha256:
        raise DocumentRefused(f"{which}: the text is not the reviewed one, so nothing is returned; expected SHA-256 "
                              f"{document.sha256}, received {digest}")
    return text


def _digest(text: str) -> str | None:
    """The SHA-256 of the UTF-8 bytes, or None. The encoding error is dropped here, as it holds the whole text."""
    try:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()
    except UnicodeEncodeError:
        return None
