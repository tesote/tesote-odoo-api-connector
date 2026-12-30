from datetime import timedelta
from functools import partial

from odoo import fields
from odoo.exceptions import UserError

# Handle both package and direct imports for testing
try:
    from ..utils.colored_logger import get_logger
    from .adapter import TesoteAdapter
    from .importer import TesoteAccountImporter
    from .transaction_sync import Deadline, TransactionSync
except ImportError:
    from components.adapter import TesoteAdapter
    from components.importer import TesoteAccountImporter
    from components.transaction_sync import Deadline, TransactionSync
    from utils.colored_logger import get_logger

_logger = get_logger(__name__, category="webhook")

# An event still in "processing" after this long lost its process
INTERRUPTED_AFTER = timedelta(hours=1)


class WebhookProcessor:
    """
    Process the webhook events that the endpoint stored.

    A webhook only says what changed. The account and its transactions are read from the API,
    the same way the import and the sync read them.

    One processor is one run: after its deadline it takes no new event, and the sync of the current
    one stops at the next page.
    """

    def __init__(self, env):
        self.env = env
        self.deadline = Deadline()

    def process_event(self, webhook_event_id):
        """
        Process one webhook event. Commits, so that a failure is recorded and undoes nothing else.

        :param webhook_event_id: ID of the webhook event to process
        :return: Boolean indicating success
        """
        cr = self.env.cr
        webhook_event = self.env["tesote.webhook.event"].sudo().browse(webhook_event_id)

        if not webhook_event.exists():
            _logger.error(f"Webhook event {webhook_event_id} not found")
            return False

        webhook_event._compute_account_id()  # it may have arrived before its account was here
        webhook_event.log_processing_start()
        cr.commit()

        try:
            finished = self._handle_event(webhook_event)
            if finished:
                webhook_event.log_processing_complete()
            else:
                webhook_event.status = "pending"  # not a failure: the pages read so far are saved
            cr.commit()
            return True

        except Exception as e:
            cr.rollback()
            _logger.error(f"Error processing webhook {webhook_event_id}: {e}", exc_info=True)
            webhook_event.log_processing_error(str(e))
            cr.commit()
            return False

    def _handle_event(self, webhook_event):
        """Do what the event asks for. Returns False when a next run has to continue."""
        event_type = webhook_event.event_type
        backend = webhook_event.backend_id
        data = webhook_event.get_payload_data().get("data") or {}

        if event_type in ("accounts.created", "accounts.updated"):
            account_id = self._account_id(data, "account_id", "id")
            self._import_account(account_id, backend)
            webhook_event.account_id = self._find_account(account_id, backend)
            return True
        if event_type == "sync.updates_available":
            return self._sync_transactions(
                self._account_id(data, "account_id", "id"), webhook_event
            )
        if event_type in ("transactions.created", "transactions.updated"):
            # Here "id" is the transaction's
            return self._sync_transactions(self._account_id(data, "account_id"), webhook_event)

        raise ValueError(f"Unknown event type: {event_type}")

    def _account_id(self, data, *keys):
        for key in keys:
            if data.get(key):
                return data[key]
        raise ValueError("Missing account ID in the webhook payload")

    def _import_account(self, account_id, backend):
        TesoteAccountImporter(backend.env, backend.id).run(account_id, TesoteAdapter(backend))

    def _find_account(self, account_id, backend):
        return backend.env["tesote.account"]._find_by_tesote_id(backend, account_id)

    def _sync_transactions(self, account_id, webhook_event):
        backend = webhook_event.backend_id
        account = self._find_account(account_id, backend)
        if not account:
            _logger.info(f"Account {account_id} not found, importing it")
            self._import_account(account_id, backend)
            account = self._find_account(account_id, backend)
            webhook_event.account_id = account

        if not account.active:
            _logger.info(f"Account {account_id} is archived, its transactions are not synced")
            return True

        keep_notices = partial(
            self._keep_notices, account, webhook_event, webhook_event.processing_log
        )
        sync = TransactionSync(
            backend, TesoteAdapter(backend), deadline=self.deadline, keep_notices=keep_notices
        ).run(account)
        if sync.notices:
            keep_notices(sync)  # with the counts of the whole run
            self.env.cr.commit()
        if sync.failures:
            raise UserError("\n".join(sync.failures))
        return not sync.unfinished

    def _keep_notices(self, account, webhook_event, earlier_log, sync):
        """
        Write what a person has to know in the event and in a sync log, as other syncs do.

        A next attempt does not find it again, so it stays also when a later page failed.
        """
        notices = "\n".join(sync.notices)
        webhook_event.processing_log = "\n".join(filter(None, [earlier_log, notices]))
        # A page that failed was rolled back, and the log with it when it had just been created
        if not (sync.log and sync.log.exists()):
            sync.log = account.env["tesote.sync.log"].create_log(
                account.backend_id, "webhook", account_id=account.id
            )
        sync.log.set_warning(
            notices,
            records_added=sync.added,
            records_modified=sync.modified,
            records_removed=sync.removed,
            api_calls=sync.api_calls,
        )

    def process_pending_events(self, limit=100):
        """
        Process the events that wait: the new ones, and the failed ones whose next attempt is due.

        The scheduled action calls it. An event that used up its attempts stays failed, for a
        person to retry.
        """
        WebhookEvent = self.env["tesote.webhook.event"].sudo()
        now = fields.Datetime.now()

        for event in WebhookEvent.search(
            [
                ("status", "=", "processing"),
                ("processing_started_at", "<", now - INTERRUPTED_AFTER),
            ]
        ):
            event.processed_at = now  # it started too long ago for the figures to take it
            event.log_processing_error("The processing was interrupted")

        due_events = WebhookEvent.search(
            [
                "|",
                ("status", "=", "pending"),
                "&",
                ("status", "=", "failed"),
                ("next_retry_at", "<=", now),
            ],
            limit=limit,
            order="received_at asc",
        )

        processed = 0
        failed = 0

        for event in due_events:
            if self.process_event(event.id):
                processed += 1
            else:
                failed += 1
            if self.deadline.passed:
                break

        if WebhookEvent.search_count([("status", "=", "pending")], limit=1):
            WebhookEvent._schedule_processing()

        _logger.info(f"Processed {processed} webhook events, {failed} failed")
        return {"processed": processed, "failed": failed}
