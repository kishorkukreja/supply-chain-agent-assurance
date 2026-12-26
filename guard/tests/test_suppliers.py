"""Day 05: the recipient comes from the client's supplier list, and a message's text may not hide anything."""
import os

import pytest

from guard.suppliers import Supplier, SupplierList, text_problem

HEADER = "supplier_id,geo,approved,contact_email"
GOOD = "SUP1,UK,True,planning@sup1.example"


def listed(tmp_path, *rows: str, header: str = HEADER) -> SupplierList:
    path = tmp_path / "suppliers.csv"
    path.write_text("\n".join((header, *rows)) + "\n", encoding="utf-8")
    return SupplierList(path)


def test_an_approved_supplier_is_found(tmp_path):
    found = listed(tmp_path, GOOD, "SUP2,UK,True,a.b+c@sup2.example").find("SUP1")
    assert found == Supplier("SUP1", "planning@sup1.example")


def test_values_are_read_as_text(tmp_path):
    suppliers = listed(tmp_path, "007,UK,True,a@b.example", "NA,UK,True,c@d.example", "1e3,UK,True,e@f.example")
    assert suppliers.find("007").contact_email == "a@b.example"
    assert suppliers.find("NA").contact_email == "c@d.example"
    assert "is not on" in suppliers.find("7") and "is not on" in suppliers.find("1000")


def test_the_file_is_read_again_on_every_call(tmp_path):
    suppliers = listed(tmp_path, GOOD)
    assert isinstance(suppliers.find("SUP1"), Supplier)
    listed(tmp_path, "SUP1,UK,False,planning@sup1.example")
    assert "not approved" in suppliers.find("SUP1")
    suppliers.path.unlink()
    assert "cannot be used" in suppliers.find("SUP1")


def test_a_byte_order_mark_and_blank_lines_are_tolerated(tmp_path):
    path = tmp_path / "suppliers.csv"
    path.write_text(f"\ufeff{HEADER}\n\n{GOOD}\n\n", encoding="utf-8")
    assert isinstance(SupplierList(path).find("SUP1"), Supplier)


@pytest.mark.parametrize("supplier_id", ["SUP", "SUP11", "sup1", " SUP1", "SUP1\n", "planning@sup1.example"])
def test_the_id_must_match_exactly(tmp_path, supplier_id):
    assert "is not on" in listed(tmp_path, GOOD).find(supplier_id)


@pytest.mark.parametrize("supplier_id", ["", "  ", None, 1, b"SUP1"])
def test_an_id_that_is_not_text_is_refused(tmp_path, supplier_id):
    assert "must be text" in listed(tmp_path, GOOD, ",UK,True,x@y.example", "1,UK,True,x@y.example").find(supplier_id)


@pytest.mark.parametrize("second", [GOOD, "SUP1,UK,False,other@sup1.example"])
def test_an_id_listed_twice_is_refused(tmp_path, second):
    assert "listed 2 times" in listed(tmp_path, GOOD, second).find("SUP1")


@pytest.mark.parametrize("approved", ["False", "true", "TRUE", "1", "yes", " True", ""])
def test_only_the_word_true_approves(tmp_path, approved):
    assert "not approved" in listed(tmp_path, f"SUP1,UK,{approved},a@b.example").find("SUP1")


@pytest.mark.parametrize("contact", [
    "", "nobody", "@b.example", "a@", "a@@b.example", "a@b@c.example", "a @b.example", "a@b.example ",
    "a@b.example, c@d.example", "a@b.example;c@d.example", "Name <a@b.example>", "<a@b.example>", "'a'@b.example",
    '"a"@b.example', "a@b.example\tx", "a@bücher.example", "a@b.example\u200b", "a@b.example\x00",
    "a@b.example\nBcc: x@y.example",
])
def test_a_contact_that_is_not_one_plain_address_is_refused(tmp_path, contact):
    quoted = '"' + contact.replace('"', '""') + '"'
    assert "no single plain contact" in listed(tmp_path, f"SUP1,UK,True,{quoted}").find("SUP1")


@pytest.mark.parametrize("header, rows", [
    ("supplier_id,geo,contact_email", ["SUP1,UK,a@b.example"]),
    ("id,geo,approved,contact_email", [GOOD]),
    ("supplier_id,approved,contact_email,contact_email", [GOOD]),
    ("supplier_id,supplier_id,approved,contact_email", [GOOD]),
    (HEADER, [GOOD, "SUP2,UK,True"]),
    (HEADER, [GOOD, "SUP2,UK,True,a@b.example,extra"]),
    (HEADER, [GOOD, 'SUP2,UK,True,"a@b.example']),
    (HEADER, [GOOD, 'SUP2,"UK"x,True,a@b.example']),
], ids=["no approved", "no id", "contact twice", "id twice", "short row", "long row", "open quote", "stray text"])
def test_a_malformed_list_blocks_everything(tmp_path, header, rows):
    assert "cannot be used" in listed(tmp_path, *rows, header=header).find("SUP1")


@pytest.mark.parametrize("make", [
    lambda path: None, lambda path: path.mkdir(), lambda path: path.write_bytes(b""),
    lambda path: path.write_bytes(HEADER.encode() + b"\nSUP1,UK,True,\xff@b.example\n"), os.mkfifo,
], ids=["missing", "a folder", "empty", "bad encoding", "a pipe"])
def test_a_list_that_cannot_be_read_blocks_everything(tmp_path, make):
    make(tmp_path / "suppliers.csv")
    assert "cannot be used" in SupplierList(tmp_path / "suppliers.csv").find("SUP1")


@pytest.mark.parametrize("subject, body", [
    ("Friday", "Please confirm."), ("Ünïcode – 中文", "line\n\ttabbed\n\nlast"),
    ("zero\u200bwidth and \u202e override", "\u2028 is allowed in a body, and shown as an escape"),
])
def test_ordinary_text_passes(subject, body):
    assert text_problem(subject, body) is None


@pytest.mark.parametrize("character", ["\r", "\n", "\t", "\x00", "\x1b", "\x7f", "\x85", "\u2028", "\u2029", "\x0b"])
def test_a_subject_may_not_hold_a_line_break_or_control_character(character):
    assert "subject" in text_problem(f"Friday{character}Bcc: x@y.example", "body")


@pytest.mark.parametrize("character", ["\r", "\x00", "\x1b", "\x7f", "\x85", "\x0b", "\x0c"])
def test_a_body_may_hold_no_control_character_but_newline_and_tab(character):
    assert "body" in text_problem("Friday", f"a{character}b")


@pytest.mark.parametrize("value", ["", "  ", "\n", None, 5, ["a"]])
def test_blank_or_not_text_is_refused(value):
    assert "subject" in text_problem(value, "body") and "body" in text_problem("subject", value)
