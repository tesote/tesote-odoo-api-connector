# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""Test how the balance of an account is read from the API's answer."""

import pytest

from components.mapper import balance_from_tesote


@pytest.mark.parametrize(
    ("data", "balance"),
    [
        # Tesote leaves the balances out unless the workspace turns them on
        ({"currency": "USD"}, None),
        ({"currency": "USD", "balance_cents": None, "available_balance_cents": ""}, None),
        # A real zero, as text and as a number, is not a missing balance
        ({"currency": "USD", "balance_cents": "0", "available_balance_cents": "990000"}, 0.0),
        ({"currency": "USD", "balance_cents": 0, "available_balance_cents": 990000}, 0.0),
        ({"currency": "USD", "balance_cents": "12550"}, 125.5),
        ({"currency": "USD", "balance_cents": "-12550"}, -125.5),
        ({"currency": "USD", "available_balance_cents": "9900"}, 99.0),
        # Not every currency has cents
        ({"currency": "CLP", "balance_cents": "250000"}, 250000.0),
        ({"currency": "KWD", "balance_cents": "1500"}, 1.5),
    ],
)
def test_nested_balance(data, balance):
    assert balance_from_tesote({"id": "acc-1", "data": data}) == balance


def test_balance_next_to_the_id():
    assert balance_from_tesote({"id": "acc-1", "balance_cents": 0}) == 0.0
    assert balance_from_tesote({"id": "acc-1", "data": None}) is None
