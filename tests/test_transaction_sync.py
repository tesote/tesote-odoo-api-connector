# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""Test how the pages of transactions are read. tests/real_odoo stores them."""

import json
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
    return new_account("Account", "acc-1")


def new_account(name, tesote_id, cursor=False):
    return SimpleNamespace(
        name=name, tesote_id=tesote_id, sync_cursor=cursor, sync_date=False, page_to_store=False
    )


def sync(backend, answers, *accounts, **options):
    from components.transaction_sync import TransactionSync

    adapter = MagicMock()
    adapter.sync_transactions.side_effect = answers
    return TransactionSync(backend, adapter, **options).run(accounts), adapter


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
        (backend._process_sync_results.call_count, account.sync_cursor, bool(account.page_to_store))
    )

    sync(backend, [page(1, "c1", True), page(1, "c2", False)], account)

    before, after = [(0, False, False)], [(2, "c2", False)]
    assert committed == [*before, (0, False, True), (1, "c1", False), (2, "c2", False), *after]


@pytest.mark.parametrize("cursor", [False, "now", "synced_without_history"])
def test_a_page_asked_for_without_a_position_is_kept_until_it_is_stored(backend, account, cursor):
    account.sync_cursor = cursor
    backend._process_sync_results.side_effect = [Exception("not stored"), None]
    first = page(3, "c1", False)

    result, _adapter = sync(backend, [first], account)
    assert result.failures == ["Account: not stored"]
    assert json.loads(account.page_to_store) == first

    result, adapter = sync(backend, [], account)
    adapter.sync_transactions.assert_not_called()
    assert (account.sync_cursor, account.page_to_store, result.added) == ("c1", False, 3)


def test_no_page_is_started_after_the_deadline(backend, account):
    deadline = SimpleNamespace(passed=False)
    backend._process_sync_results.side_effect = lambda *args: setattr(deadline, "passed", True)

    result, adapter = sync(backend, [page(1, "c1", True)], account, deadline=deadline)

    assert adapter.sync_transactions.call_count == 1
    assert (account.sync_cursor, account.sync_date) == ("c1", False)
    assert (result.failures, len(result.unfinished)) == ([], 1)


def test_a_failed_page_is_rolled_back_and_the_next_account_is_synced(backend, account):
    other = new_account("Other", "acc-2", cursor="x")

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
    assert "the next sync continues" in result.unfinished[0]
    assert not account.sync_date


def test_more_pages_without_a_new_cursor_is_a_failure(backend, account):
    account.sync_cursor = "c1"

    result, _adapter = sync(backend, [page(1, "c1", True)], account)

    backend._process_sync_results.assert_not_called()
    assert "without a new cursor" in result.failures[0]
    assert not account.page_to_store


def test_an_expired_cursor_is_dropped_and_said(backend, account):
    from components.transaction_sync import WITHOUT_HISTORY

    account.sync_cursor = "old"

    result, adapter = sync(
        backend, [UserError("HISTORY_SYNC_FORBIDDEN:SKIP"), page(1, "c1", False)], account
    )

    assert cursors_sent(adapter) == ["old", WITHOUT_HISTORY]
    assert account.sync_cursor == "c1"
    assert "older than" in result.notices[0]


@pytest.mark.parametrize("cursor", [False, "old"])
def test_a_notice_is_committed_with_the_position_it_is_about(backend, account, cursor):
    account.sync_cursor = cursor
    answers = [page(1, "c1", True) | {"cursor_resolved_from": "stored"}, page(1, "c2", False)]
    if cursor:
        answers.insert(0, UserError("HISTORY_SYNC_FORBIDDEN:SKIP"))
    log, kept, committed = MagicMock(), [], []
    log.update_progress.side_effect = lambda details, api_calls: kept.append(details)
    backend.env.cr.commit.side_effect = lambda: committed.append((account.sync_cursor, kept[-1]))

    result, _adapter = sync(backend, answers, account, log=log)

    assert len(result.notices) == len(answers) - 1
    for position, details in committed:
        assert ("older than" in details) == (bool(cursor) and position != cursor)
        assert ("new API token" in details) == (position in ("c1", "c2"))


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
