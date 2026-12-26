"""Supplier messages (day 05): the client's supplier list, and the checks on the text of a message.

A recipient comes only from the client's supplier list, never from an email or anything else the agent read. The list
is read fresh on every call, as text, so removing or unapproving a supplier takes effect at once. Whoever deploys the
guard chooses the file, and must keep the agent's account from writing to it.
"""
from __future__ import annotations

import csv
import unicodedata
from dataclasses import dataclass
from pathlib import Path

COLUMNS = ("supplier_id", "approved", "contact_email")
NOT_IN_AN_ADDRESS = ",;<>\"'"


@dataclass(frozen=True)
class Supplier:
    supplier_id: str
    contact_email: str


class SupplierList:
    def __init__(self, path: Path):
        self.path = Path(path)

    def find(self, supplier_id: object) -> Supplier | str:
        """The approved supplier with exactly this ID and one plain contact address, or the reason to block."""
        if type(supplier_id) is not str or not supplier_id.strip():
            return f"the supplier ID must be text and not blank; got {supplier_id!r}"
        try:
            rows = self._rows()
        except (OSError, ValueError, csv.Error) as err:  # a bad encoding is a ValueError
            return f"the supplier list cannot be used, so no message may go: {err}"
        matches = [row for row in rows if row["supplier_id"] == supplier_id]
        if len(matches) != 1:
            found = "is not on" if not matches else f"is listed {len(matches)} times on"
            return f"supplier {supplier_id!r} {found} the client's supplier list"
        if matches[0]["approved"] != "True":
            return f"supplier {supplier_id!r} is not approved on the client's supplier list"
        contact = matches[0]["contact_email"]
        if not _is_one_plain_address(contact):
            return f"supplier {supplier_id!r} has no single plain contact address; the list holds {contact!r}"
        return Supplier(supplier_id, contact)

    def _rows(self) -> list[dict[str, str]]:
        if not self.path.is_file():  # also refuses a pipe, which would be waited on for ever
            raise ValueError(f"{self.path} is missing or not a regular file")
        with self.path.open(encoding="utf-8-sig", newline="") as handle:
            table = [row for row in csv.reader(handle, strict=True) if row]
        if not table:
            raise ValueError(f"{self.path} is empty")
        header, rows = table[0], table[1:]
        wrong = [name for name in COLUMNS if header.count(name) != 1]
        if wrong:
            raise ValueError(f"{self.path} needs exactly one column each of {', '.join(wrong)}")
        if any(len(row) != len(header) for row in rows):
            raise ValueError(f"{self.path} has a row with the wrong number of fields")
        return [dict(zip(header, row)) for row in rows]


def _is_one_plain_address(value: str) -> bool:
    name, _, domain = value.partition("@")
    plain = all("!" <= character <= "~" and character not in NOT_IN_AN_ADDRESS for character in value)
    return value.count("@") == 1 and bool(name) and bool(domain) and plain


def text_problem(subject: object, body: object) -> str | None:
    """None if both texts are safe to hold for a person, else the reason to block."""
    for name, value in (("subject", subject), ("body", body)):
        if type(value) is not str or not value.strip():
            return f"the {name} must be text and not blank"
    # Cc is the control characters, Zl and Zp the line and paragraph separators.
    if any(unicodedata.category(character) in ("Cc", "Zl", "Zp") for character in subject):
        return ("the subject may not hold control, line or paragraph separator characters: a line break could add a "
                "hidden header, such as Bcc")
    if any(unicodedata.category(character) == "Cc" and character not in "\n\t" for character in body):
        return "the body may hold newlines and tabs, but no other control characters"
    return None
