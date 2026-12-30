import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

# Import mocking setup (sets up all Odoo mocks)
import tests.conftest  # noqa: F401
from components.webhook_processor import WebhookProcessor


class TestWebhookProcessor(unittest.TestCase):
    """Test webhook processor component. tests/real_odoo processes the events in a database."""

    def setUp(self):
        super().setUp()
        self.env = MagicMock()
        self.processor = WebhookProcessor(self.env)

        self.event = MagicMock(id=1, event_type="accounts.created")
        self.event.get_payload_data.return_value = {"data": {"id": "acc_1"}}
        self.backend = self.event.backend_id
        self.event_model = self.env["tesote.webhook.event"].sudo.return_value
        self.event_model.browse.return_value = self.event
        self.accounts = self.backend.env["tesote.account"].with_context.return_value.search

        for name in ("TesoteAccountImporter", "TransactionSync", "TesoteAdapter"):
            patcher = patch(f"components.webhook_processor.{name}")
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)
        self.importer = self.TesoteAccountImporter.return_value.run
        self.sync = self.TransactionSync.return_value.run
        self.sync.return_value = MagicMock(failures=[], unfinished=[], notices=[])

    def process(self, event_type, data):
        """Process an event; the mocks know only the calls of this one."""
        for mock in (self.event, self.accounts, self.TesoteAccountImporter, self.TransactionSync):
            mock.reset_mock()
        self.event.event_type = event_type
        self.event.get_payload_data.return_value = {"data": data}
        return self.processor.process_event(1)

    def test_event_not_found(self):
        """Test processing non-existent webhook event."""
        self.event.exists.return_value = False

        self.assertFalse(self.processor.process_event(999))

    def test_accounts_are_imported_from_the_api(self):
        """Test that created and updated accounts take the path of the import."""
        payloads = [
            {"id": "acc_1", "account_name": "Account", "account_type": "checking"},
            {"account_id": "acc_1", "account_name": "Account", "currency": "USD"},
        ]
        for event_type in ("accounts.created", "accounts.updated"):
            for data in payloads:
                with self.subTest(event_type=event_type, data=data):
                    self.assertTrue(self.process(event_type, data))

                    self.TesoteAccountImporter.assert_called_once_with(
                        self.backend.env, self.backend.id
                    )
                    self.importer.assert_called_once_with("acc_1", self.TesoteAdapter.return_value)
                    self.event.log_processing_complete.assert_called_once()

    def test_transactions_are_synced(self):
        """Test the events that say an account has new transactions."""
        for event_type, data in (
            ("sync.updates_available", {"id": "acc_1", "new_transactions": 2}),
            ("transactions.created", {"id": "tr_1", "account_id": "acc_1"}),
            ("transactions.updated", {"id": "tr_1", "account_id": "acc_1"}),
        ):
            with self.subTest(event_type=event_type):
                self.assertTrue(self.process(event_type, data))

                self.accounts.assert_called_once()
                self.assertIn(("tesote_id", "=", "acc_1"), self.accounts.call_args[0][0])
                self.sync.assert_called_once_with(self.accounts.return_value)
                self.importer.assert_not_called()
                self.event.log_processing_complete.assert_called_once()

    def test_an_unknown_account_is_imported_before_its_transactions(self):
        """Test sync.updates_available when the account does not exist."""
        account = MagicMock()
        self.accounts.side_effect = [None, account]

        self.assertTrue(self.process("sync.updates_available", {"id": "acc_1"}))

        self.importer.assert_called_once()
        self.sync.assert_called_once_with(account)

    def test_an_archived_account_is_left_alone(self):
        """Test that its transactions are not synced, as in the scheduled sync."""
        self.accounts.return_value = MagicMock(active=False)

        self.assertTrue(self.process("sync.updates_available", {"id": "acc_1"}))

        self.sync.assert_not_called()

    def test_an_unfinished_sync_stays_pending(self):
        """Test that the next run continues a long backlog."""
        self.sync.return_value = MagicMock(failures=[], unfinished=["Account: stopped"], notices=[])

        self.assertTrue(self.process("sync.updates_available", {"id": "acc_1"}))

        self.assertEqual(self.event.status, "pending")
        self.event.log_processing_complete.assert_not_called()

    def test_failures_are_recorded_after_a_rollback(self):
        """Test everything that makes an event fail."""
        self.sync.return_value = MagicMock(failures=["Account: 502"], unfinished=[], notices=[])
        for event_type, data, message in (
            ("sync.updates_available", {"id": "acc_1"}, "Account: 502"),
            ("sync.updates_available", {"new_transactions": 1}, "Missing account ID"),
            ("transactions.created", {"id": "tr_1"}, "Missing account ID"),
            ("unknown", {"id": "acc_1"}, "Unknown event type"),
        ):
            with self.subTest(event_type=event_type, data=data):
                self.env.cr.reset_mock()

                self.assertFalse(self.process(event_type, data))

                self.assertIn(message, self.event.log_processing_error.call_args[0][0])
                self.assertEqual(
                    [name for name, _args, _kwargs in self.env.cr.mock_calls],
                    ["commit", "rollback", "commit"],
                )

    def test_process_pending_events(self):
        """Test which events a run takes, and that all are processed."""
        now = datetime(2024, 1, 1, 10, 0, 0)
        interrupted = MagicMock()
        waiting = [MagicMock(id=number) for number in (1, 2, 3)]
        self.event_model.search.side_effect = [[interrupted], waiting]
        self.event_model.search_count.return_value = 0

        with (
            patch.object(self.processor, "process_event", side_effect=[True, False, True]),
            patch("components.webhook_processor.fields.Datetime.now", return_value=now),
        ):
            result = self.processor.process_pending_events(limit=10)

        self.assertEqual(result, {"processed": 2, "failed": 1})
        interrupted.log_processing_error.assert_called_once()
        interrupted_domain, due_domain = (
            search.args[0] for search in self.event_model.search.call_args_list
        )
        self.assertIn(("processing_started_at", "<", now - timedelta(hours=1)), interrupted_domain)
        self.assertIn(("next_retry_at", "<=", now), due_domain)
        self.event_model._schedule_processing.assert_not_called()

    def test_a_run_that_takes_too_long_leaves_the_rest_to_the_next(self):
        """Test the limit in time."""
        waiting = [MagicMock(id=number) for number in (1, 2, 3)]
        self.event_model.search.side_effect = [[], waiting]
        self.event_model.search_count.return_value = 1

        with (
            patch.object(WebhookProcessor, "process_event", return_value=True),
            patch("components.transaction_sync.monotonic", side_effect=[0, 30, 61]),
        ):
            result = WebhookProcessor(self.env).process_pending_events()

        self.assertEqual(result["processed"], 2)
        self.event_model._schedule_processing.assert_called_once()
