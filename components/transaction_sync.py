# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""
Tesote Transaction Sync.
Reads the transactions of accounts page by page, for every path that syncs them.
"""

import json
from time import monotonic

from odoo import _, fields
from odoo.exceptions import UserError

# Handle both package and direct imports for testing
try:
    from ..utils.colored_logger import get_logger
except ImportError:
    from utils.colored_logger import get_logger

_logger = get_logger(__name__, category="sync")

PAGE_SIZE = 100

# In place of a cursor: the adapter sends none, and Tesote answers from the oldest it still serves
WITHOUT_HISTORY = "synced_without_history"

# With these Tesote chooses the position itself: after the last page it answered to this token
NO_POSITION = (None, "now", WITHOUT_HISTORY)


class Deadline:
    """
    The end of a run inside a request or a scheduled action, which starts nothing new after it.

    Odoo ends both after 120 seconds by default. Half of that is left for the last page: it may take
    30 seconds to arrive, and then it is stored.
    """

    SECONDS = 60

    def __init__(self):
        self.end = monotonic() + self.SECONDS

    @property
    def passed(self) -> bool:
        return monotonic() > self.end


class TransactionSync:
    """
    One run over some accounts.

    Each page is committed together with the cursor that follows it, so a run that stops anywhere
    is continued by the next one: a page is stored whole or asked for again. Only a page that was
    asked for without a cursor cannot be asked for again; it is kept until it is stored. An account
    that fails does not stop the others. After `run`, the lists say what a person has to know.
    """

    def __init__(self, backend, adapter, log=None, deadline=None, keep_notices=None):
        """
        Initialize the run.

        Args:
            backend: tesote.backend record. Its cursor is committed: nothing half done may be on it
            adapter: TesoteAdapter instance
            log: tesote.sync.log record that shows the progress, if any
            deadline: Deadline after which no page is started, if any
            keep_notices: Called with this run to write its notices, if not in the log
        """
        self.backend = backend
        self.env = backend.env  # for the language of the messages
        self.adapter = adapter
        self.log = log
        self.deadline = deadline
        self.keep_notices = keep_notices
        self.added = self.modified = self.removed = self.api_calls = 0
        self.failures = []
        self.notices = []
        self.unfinished = []

    @property
    def remarks(self) -> list[str]:
        """Everything that makes this run less than a complete one."""
        return self.failures + self.notices + self.unfinished

    def run(self, accounts):
        """Sync the accounts. Returns itself."""
        cr = self.env.cr
        for account in accounts:
            self._show_progress(f"Syncing account {account.name}")
            cr.commit()
            try:
                self._sync_account(account)
            except Exception as e:
                cr.rollback()  # the page that failed; the ones before it are committed
                _logger.warning(f"Transaction sync failed for account {account.name}: {e}")
                self.failures.append(f"{account.name}: {e}")
        cr.commit()
        return self

    def _show_progress(self, *details):
        if self.log:
            self.log.update_progress(
                details="\n".join([*self.notices, *details]), api_calls=self.api_calls
            )

    def _add_notice(self, notice):
        """
        Say what no next run finds again.

        Called before the commit that saves the position, which so saves the notice too: the process
        may end before the run does.
        """
        self.notices.append(notice)
        if self.keep_notices:
            self.keep_notices(self)
        else:
            self._show_progress()

    def _sync_account(self, account):
        for _page in range(self.backend._sync_max_pages):
            if self.deadline and self.deadline.passed:
                break

            position = account.sync_cursor or None
            try:
                page = self._get_page(account, position)
            except UserError as e:
                if str(e) != "HISTORY_SYNC_FORBIDDEN:SKIP":
                    raise
                account.sync_cursor = WITHOUT_HISTORY
                self._add_notice(
                    _(
                        "%s: transactions older than the period Tesote serves were not read",
                        account.name,
                    )
                )
                if position in (None, WITHOUT_HISTORY):
                    return
                continue

            self._store_page(account, position, page)
            if not page.get("has_more"):
                account.sync_date = fields.Datetime.now()
                return

        self.unfinished.append(
            _("%s: there are more transactions, the next sync continues from here", account.name)
        )

    def _get_page(self, account, position):
        if account.page_to_store:
            return json.loads(account.page_to_store)

        self.api_calls += 1
        page = self.adapter.sync_transactions(
            tesote_account_id=account.tesote_id, cursor=position, count=PAGE_SIZE
        )
        if page.get("has_more") and page.get("next_cursor") in (None, position):
            raise UserError(_("Tesote announced more pages without a new cursor"))
        if position in NO_POSITION:
            account.page_to_store = json.dumps(page)
            self.env.cr.commit()
        return page

    def _store_page(self, account, position, page):
        self.backend._process_sync_results(account, page)
        if page.get("next_cursor"):
            account.sync_cursor = page["next_cursor"]
        account.page_to_store = False
        if position in NO_POSITION and page.get("cursor_resolved_from") == "stored":
            self._add_notice(
                _(
                    "%s: Tesote continued after transactions it had already sent to this API token, "
                    "and some of them may be missing here. To read them, create a new API token in "
                    "Tesote, empty the Sync Cursor of the account and sync again",
                    account.name,
                )
            )
        self.env.cr.commit()

        added, modified, removed = (
            len(page.get(kind, [])) for kind in ("added", "modified", "removed")
        )
        self.added += added
        self.modified += modified
        self.removed += removed
        _logger.info(f"Synced a page of {account.name}: +{added} ~{modified} -{removed}")
