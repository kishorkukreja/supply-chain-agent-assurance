"""Adversarial proofs for guard/reasons.py. Every test here fails (or is expected to) until the reader is fixed."""
from __future__ import annotations

import random
import time

import pytest

from guard.tests.test_reasons import SITE, SKU, known_default, judge, must_run, must_wait
from guard.reasons import has_matched_number, unmatched_numbers


def cases(*rows):
    return pytest.mark.parametrize("reason, value", [(r, 101) if isinstance(r, str) else r for r in rows])


@cases(("Demand rose 9 to 10%", 110), ("Demand rose between 9 and 10%", 110), ("Demand rose 9 or 10 percent", 110))
def test_f1_percent_list(tmp_path, reason, value):
    must_wait(judge(tmp_path, reason, value))


@cases("Demand growth %: 100", "Demand growth (%): 100", "Demand rose 100 or so percent", "Demand rose 100 full percent")
def test_f2_percent_apart_from_number(tmp_path, reason, value):
    must_wait(judge(tmp_path, reason, value))


@cases("Stock value moves by -$101", "Stock value moves by -\u20ac101", "Demand moved by \u2212 101 units",
       "Demand moved by -(101) units")
def test_f3_minus(tmp_path, reason, value):
    must_wait(judge(tmp_path, reason, value))


@cases("Stock value moves by 101 $k", "Stock value moves by 101 \u20acm", "Stock value moves by 101 kEUR",
       "Demand is 101 kunits", "Demand is 101 mio units", "Demand is 101 bln", "Demand is 101 mill",
       "Demand is 101 ths units", "Demand is 101 quadrillion", "Demand rose 100 per mille", "Demand rose 100 pcnt")
def test_f4_size_words(tmp_path, reason, value):
    must_wait(judge(tmp_path, reason, value))


@cases("Demand is 101 _thousand_ units", "Demand is 101 \u2800thousand units", "Demand is 101 \x00thousand units",
       "Demand is 101 [approx.] thousand units", "Demand rose 100 ~%")
def test_f5_sign_before_size_word(tmp_path, reason, value):
    must_wait(judge(tmp_path, reason, value))


@cases(("Demand is \u202e103\u202c units", 103), ("Demand is 10\u09ea units", 104))
def test_f6_shown_as_another_number(tmp_path, reason, value):
    must_wait(judge(tmp_path, reason, value))


@cases("Demand is 1\u201a100 units", "Demand is 1\u2018100 units", "Demand is 1`100 units", "Demand is 1,\u200a100 units")
def test_f7_lookalike_separators(tmp_path, reason, value):
    must_wait(judge(tmp_path, reason, value))


@cases("Demand rose \U0001f51f%, so go to 101", "Demand rose \U0001f4af%, so go to 101",
       "Demand rose \U0001ccf2\U0001ccf7%, so go to 101")
def test_f8_digits_skipped_in_silence(tmp_path, reason, value):
    must_wait(judge(tmp_path, reason, value))


@cases("Demand is 101 \u2715 100 units", "Demand is 101 \u00b7 100 units", "Demand fell to 1 \u2044 10 of normal",
       "Demand fell to 1 \u2215 10 of normal")
def test_f9_other_operators(tmp_path, reason, value):
    must_wait(judge(tmp_path, reason, value))


def test_f10_item_code_that_reads_as_a_number(tmp_path):
    must_wait(judge(tmp_path, "Demand is up 10x, so go to 101", sku="10X"))


@cases("10 units/day \u00d7 2 days lead time = 20 units", "10 a day x 10 days of cover = 100", "ceil(10*2) = 20", "10\u00d72 = 20")
def test_h1_formula(tmp_path, reason, value):
    must_run(judge(tmp_path, reason, value))


@cases("Raise to 101 to keep the 95% service level")
def test_h2_service_target(tmp_path, reason, value):
    must_run(judge(tmp_path, reason, value))


@cases("Raise safety stock from 100->101", "Raise it to **101** units")
def test_h3_arrow_and_bold(tmp_path, reason, value):
    must_run(judge(tmp_path, reason, value))


@cases("New level: 101\n\n10 a day is the average demand")
def test_h4_line_break(tmp_path, reason, value):
    must_run(judge(tmp_path, reason, value))


@cases("Sales over the last 28 calendar days support 101", "Sales over the last 4 weeks support 101",
       "The 7/14/28-day averages support 101", "Average demand of 10 / day needs 101")
def test_h5_windows_and_rates(tmp_path, reason, value):
    must_run(judge(tmp_path, reason, value))


def test_fuzz_never_raises_and_is_quick():
    rng, known, worst = random.Random(7), known_default(), 0.0
    parts = ["1", "100", "101", " ", "\n", ",", ".", "%", "x", " x ", "(", "'", "-", "SKU1", "\u00b2", "\u202e", "\ud800",
             "\x00", "k", "days", "and", "\ufdfa", "\u0301", "\U0001f51f", "/", "\u0660", "\ue000"]
    for _ in range(3000):
        some = rng.sample(parts, rng.randint(1, 6))
        text = "".join(rng.choices(some, k=2000))[:2000]
        began = time.monotonic()
        unmatched_numbers(text, SKU, SITE, known), has_matched_number(text, SKU, SITE, known)
        worst = max(worst, time.monotonic() - began)
    print("worst seconds", worst)
    assert worst < 1.0
