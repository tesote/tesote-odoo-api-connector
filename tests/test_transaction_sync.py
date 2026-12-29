# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""Test how the pages of transactions are read. tests/real_odoo stores them."""

from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest
from odoo.exceptions import UserError


def page(size, following, has_more):
    return {
        "added": [{"transaction_id": f"{following}-{number}"} for number in range(size)],
        "modified": [],
        "removed": [],
        "next_cursor": following,
        "has_more": has_more,
    }


@pytest.fixture
def backend():
    return MagicMock(_sync_max_pages=5)


@pytest.fixture
def account():
    return SimpleNamespace(name="Account", tesote_id="acc-1", sync_cursor=False, sync_date=False)


def sync(backend, answers, *accounts):
    from components.transaction_sync import TransactionSync

    adapter = MagicMock()
    adapter.sync_transactions.side_effect = answers
    return TransactionSync(backend, adapter).run(accounts), adapter


def cursors_sent(adapter):
    return [sent.kwargs["cursor"] for sent in adapter.sync_transactions.call_args_list]


def test_reads_every_page(backend, account):
    pages = [page(100, "c1", True), page(100, "c2", True), page(50, "c3", False)]

    result, adapter = sync(backend, pages, account)

    assert cursors_sent(adapter) == [None, "c1", "c2"]
    assert account.sync_cursor == "c3"
    assert (result.added, result.api_calls, result.remarks) == (250, 3, [])


def test_the_page_and_its_cursor_are_committed_together(backend, account):
    committed = []
    backend.env.cr.commit.side_effect = lambda: committed.append(
        (backend._process_sync_results.call_count, account.sync_cursor)
    )

    sync(backend, [page(1, "c1", True), page(1, "c2", False)], account)

    assert committed == [(0, False), (1, "c1"), (2, "c2"), (2, "c2")]


def test_a_failed_page_is_rolled_back_and_the_next_account_is_synced(backend, account):
    other = SimpleNamespace(name="Other", tesote_id="acc-2", sync_cursor="x", sync_date=False)

    result, _adapter = sync(
        backend, [page(100, "c1", True), Exception("502"), page(3, "y", False)], account, other
    )

    backend.env.cr.rollback.assert_called_once()
    assert (account.sync_cursor, other.sync_cursor) == ("c1", "y")
    assert result.failures == ["Account: 502"]
    assert result.added == 103


def test_stops_at_the_bound_and_says_so(backend, account):
    backend._sync_max_pages = 2

    result, adapter = sync(backend, [page(1, "c1", True), page(1, "c2", True)], account)

    assert adapter.sync_transactions.call_count == 2
    assert "2 pages" in result.unfinished[0]
    assert not account.sync_date


def test_more_pages_without_a_new_cursor_is_a_failure(backend, account):
    account.sync_cursor = "c1"

    result, _adapter = sync(backend, [page(1, "c1", True)], account)

    backend._process_sync_results.assert_not_called()
    assert "without a new cursor" in result.failures[0]


def test_an_expired_cursor_is_dropped_and_said(backend, account):
    from components.transaction_sync import WITHOUT_HISTORY

    account.sync_cursor = "old"

    result, adapter = sync(
        backend, [UserError("HISTORY_SYNC_FORBIDDEN:SKIP"), page(1, "c1", False)], account
    )

    assert cursors_sent(adapter) == ["old", WITHOUT_HISTORY]
    assert account.sync_cursor == "c1"
    assert "older than" in result.notices[0]


def test_an_account_without_history_waits_for_the_next_sync(backend, account):
    result, adapter = sync(backend, [UserError("HISTORY_SYNC_FORBIDDEN:SKIP")], account)

    assert adapter.sync_transactions.call_count == 1
    assert len(result.notices) == 1


def test_the_backend_updates_known_transactions_and_creates_the_others():
    from models.tesote_backend import TesoteBackend

    known = MagicMock()
    model = MagicMock()
    model.search.side_effect = lambda domain: known if domain[0][2] == "known" else None
    backend = MagicMock()
    backend.env.__getitem__.return_value = model
    account = MagicMock(id=1)
    changed = [{"transaction_id": "known"}, {"transaction_id": "new"}]

    TesoteBackend._process_sync_results(
        backend, account, {"modified": changed, "added": changed, "removed": []}
    )

    assert known.update_from_sync_data.call_args_list == [call(changed[0])] * 2
    assert model.create_from_sync_data.call_args_list == [call(account, changed[1])] * 2
