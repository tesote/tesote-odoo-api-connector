# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""
Tesote Transaction Sync.
Reads the transactions of accounts page by page, for every path that syncs them.
"""

from odoo import fields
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


class TransactionSync:
    """
    One run over some accounts.

    Each page is committed together with the cursor that follows it, so a run that stops anywhere
    is continued by the next one, which reads no page again. An account that fails does not stop
    the others. After `run`, the lists say what a person has to know.
    """

    def __init__(self, backend, adapter, log=None):
        """
        Initialize the run.

        Args:
            backend: tesote.backend record. Its cursor is committed: nothing half done may be on it
            adapter: TesoteAdapter instance
            log: tesote.sync.log record that shows the progress, if any
        """
        self.backend = backend
        self.adapter = adapter
        self.log = log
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
        cr = self.backend.env.cr
        for account in accounts:
            if self.log:
                self.log.update_progress(
                    details=f"Syncing account {account.name}", api_calls=self.api_calls
                )
            cr.commit()
            try:
                self._sync_account(account)
            except Exception as e:
                cr.rollback()  # the page that failed; the ones before it are committed
                _logger.warning(f"Transaction sync failed for account {account.name}: {e}")
                self.failures.append(f"{account.name}: {e}")
        cr.commit()
        return self

    def _sync_account(self, account):
        for _page in range(self.backend._sync_max_pages):
            position = account.sync_cursor or None
            try:
                self.api_calls += 1
                result = self.adapter.sync_transactions(
                    tesote_account_id=account.tesote_id, cursor=position, count=PAGE_SIZE
                )
            except UserError as e:
                if str(e) != "HISTORY_SYNC_FORBIDDEN:SKIP":
                    raise
                account.sync_cursor = WITHOUT_HISTORY
                self.notices.append(
                    f"{account.name}: transactions older than the period Tesote serves were not read"
                )
                if position in (None, WITHOUT_HISTORY):
                    return
                continue

            self._store_page(account, position, result)
            if not result.get("has_more"):
                account.sync_date = fields.Datetime.now()
                return

        self.unfinished.append(
            f"{account.name}: stopped after {self.backend._sync_max_pages} pages, "
            "the next sync continues from there"
        )

    def _store_page(self, account, position, result):
        next_cursor = result.get("next_cursor")
        if result.get("has_more") and next_cursor in (None, position):
            raise UserError("Tesote announced more pages without a new cursor")

        self.backend._process_sync_results(account, result)
        if next_cursor:
            account.sync_cursor = next_cursor
        self.backend.env.cr.commit()

        added, modified, removed = (
            len(result.get(kind, [])) for kind in ("added", "modified", "removed")
        )
        self.added += added
        self.modified += modified
        self.removed += removed
        _logger.info(f"Synced a page of {account.name}: +{added} ~{modified} -{removed}")
