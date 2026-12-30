# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""A webhook from the request Tesote sends to the record it changes, and what happens when it fails."""

import hashlib
import hmac
import json
import time
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.addons.tesote_connector.components.adapter import NetworkRetryableError
from odoo.exceptions import UserError
from odoo.tests import HttpCase, tagged

from .common import TesoteCase


@tagged("post_install", "-at_install")
class TestWebhookEvents(TesoteCase, HttpCase):
    def setUp(self):
        super().setUp()
        self.backend = self.create_backend()
        self.config = self.env["tesote.webhook.config"].create(
            {"backend_id": self.backend.id, "secret_key": "test-secret", "enabled": True}
        )
        self.tesote.add_account("acc-1", currency="USD", balance_cents="12550")

    def deliver(
        self, event, data, event_id="evt-1", secret="test-secret", sent_ago=0, headers=None
    ):
        body = json.dumps(
            {
                "id": event_id,
                "event": event,
                "created_at": "2026-01-15T10:30:00Z",
                "data": data,
            }
        )
        timestamp = str(int(time.time()) - sent_ago)
        signature = hmac.new(
            secret.encode(), f"{timestamp}.{body}".encode(), hashlib.sha256
        ).hexdigest()
        response = self.url_open(
            "/tesote/webhook",
            data=body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "Tesote-Webhooks/1.0",
                "X-Tesote-Webhook-Signature": signature,
                "X-Tesote-Webhook-Timestamp": timestamp,
                "X-Tesote-Webhook-Id": event_id,
                "X-Tesote-Webhook-Event": event,
                **(headers or {}),
            },
        )
        self.env.invalidate_all()
        return response

    def run_scheduled_action(self, xmlid="ir_cron_webhook_process_events"):
        cron = self.env.ref(f"tesote_connector.{xmlid}")
        self.on_its_own_cursor(cron.ir_actions_server_id, "run", user=cron.user_id.id)

    def event(self, event_id="evt-1"):
        return self.env["tesote.webhook.event"].search([("event_id", "=", event_id)])

    def account(self, tesote_id="acc-1"):
        return self.env["tesote.account"].search([("tesote_id", "=", tesote_id)])

    def test_accounts_created_imports_the_account(self):
        response = self.deliver(
            "accounts.created",
            {"id": "acc-1", "account_name": "Bank account acc-1", "account_type": "checking"},
        )
        self.run_scheduled_action()

        self.assertEqual(response.json()["result"]["status"], "success")
        self.assertEqual(self.event().status, "completed", self.event().error_message)
        self.assertRecordValues(
            self.account(),
            [
                {
                    "name": "Bank account acc-1",
                    "bank_name": "Example Bank",
                    "balance": 125.5,
                    "currency_id": self.env.ref("base.USD").id,
                    "backend_id": self.backend.id,
                }
            ],
        )

    def test_the_id_may_come_under_the_name_the_documentation_gives_it(self):
        self.deliver("accounts.created", {"account_id": "acc-1", "account_name": "x"})
        self.run_scheduled_action()

        self.assertTrue(self.account())

    def test_accounts_updated_reads_the_account_again(self):
        self.import_accounts(self.backend)
        self.tesote.add_account("acc-1", balance_cents="9900")

        self.deliver("accounts.updated", {"id": "acc-1", "account_name": "Bank account acc-1"})
        self.run_scheduled_action()

        self.assertEqual(self.account().balance, 99.0)

    def test_sync_updates_brings_the_movements(self):
        self.tesote.add_movements("acc-1", 130)

        self.deliver("sync.updates_available", {"id": "acc-1", "new_transactions": 130})
        self.run_scheduled_action()

        self.assertEqual(self.event().status, "completed", self.event().error_message)
        self.assertEqual(self.account().transaction_count, 130)

    def test_a_backlog_longer_than_one_run_is_finished_by_the_next(self):
        self.tesote.add_movements("acc-1", 250)
        self.patch(type(self.backend), "_sync_max_pages", 2)
        self.deliver("sync.updates_available", {"id": "acc-1"})

        self.run_scheduled_action()
        self.assertEqual(self.event().status, "pending")
        self.assertEqual(self.account().transaction_count, 200)

        self.run_scheduled_action()
        self.assertEqual(self.event().status, "completed")
        self.assertEqual(self.account().transaction_count, 250)

    def test_a_sync_stops_in_time_and_the_next_run_goes_on_from_the_saved_page(self):
        self.tesote.add_movements("acc-1", 450)
        self.import_accounts(self.backend)
        self.deliver("sync.updates_available", {"id": "acc-1"})
        self.pages_take(40)

        for stored, status in ((200, "pending"), (400, "pending"), (450, "completed")):
            self.run_scheduled_action()

            self.assertRecordValues(
                self.event(), [{"status": status, "retry_count": 0, "error_message": False}]
            )
            self.assertEqual(self.account().transaction_count, stored)

        self.assertEqual(
            [cursor for _account, cursor in self.tesote.sync_calls],
            [None, "cursor-100", "cursor-200", "cursor-300", "cursor-400"],
            "no page is read twice or left out",
        )

    def test_the_time_is_shared_by_the_events_of_a_run(self):
        self.tesote.add_account("acc-2")
        self.tesote.add_movements("acc-1", 100)
        self.tesote.add_movements("acc-2", 300)
        self.import_accounts(self.backend)
        for number in (1, 2):
            self.deliver(
                "sync.updates_available", {"id": f"acc-{number}"}, event_id=f"evt-{number}"
            )
        self.pages_take(40)

        self.run_scheduled_action()

        self.assertEqual(self.event("evt-1").status, "completed")
        self.assertRecordValues(self.event("evt-2"), [{"status": "pending", "retry_count": 0}])
        self.assertEqual(len(self.tesote.sync_calls), 2)

        self.run_scheduled_action()
        self.assertEqual(self.event("evt-2").status, "completed")
        self.assertEqual(self.account("acc-2").transaction_count, 300)

    def assert_notice_kept_once(self):
        """In the event, and in a sync log as for a sync that a person starts."""
        self.assertEqual(self.event().processing_log.count("new API token"), 1)
        log = self.env["tesote.sync.log"].search([("operation", "=", "webhook")])
        self.assertRecordValues(log, [{"status": "warning", "account_id": self.account().id}])
        self.assertIn("new API token", log.details)

    def test_what_a_person_has_to_know_about_a_sync_is_kept(self):
        self.tesote.add_movements("acc-1", 150)
        self.tesote.positions["acc-1"] = "cursor-100"
        self.deliver("sync.updates_available", {"id": "acc-1"})

        self.run_scheduled_action()
        self.run_scheduled_action()

        self.assertRecordValues(
            self.event(), [{"status": "completed", "retry_count": 0, "next_retry_at": False}]
        )
        self.assertEqual(len(self.tesote.sync_calls), 1, "nothing is tried again for a notice")
        self.assert_notice_kept_once()

        self.deliver("sync.updates_available", {"id": "acc-1"}, event_id="evt-2")
        self.run_scheduled_action()
        self.assertEqual(self.event("evt-2").status, "completed")
        self.assertFalse(self.event("evt-2").processing_log)
        self.assert_notice_kept_once()

    def test_a_notice_is_kept_when_a_later_page_fails(self):
        self.tesote.add_movements("acc-1", 350)
        self.tesote.positions["acc-1"] = "cursor-100"
        self.tesote.fail_sync_calls = {2}
        self.deliver("sync.updates_available", {"id": "acc-1"})

        self.run_scheduled_action()
        self.assertRecordValues(self.event(), [{"status": "failed", "retry_count": 1}])
        self.assert_notice_kept_once()

        self.event().next_retry_at = fields.Datetime.now() - timedelta(minutes=1)
        self.run_scheduled_action()
        self.assertEqual(self.event().status, "completed")
        self.assertEqual(self.account().transaction_count, 250)
        self.assert_notice_kept_once()

    def test_a_notice_is_kept_when_the_page_after_it_fails(self):
        self.import_accounts(self.backend)
        self.account().sync_cursor = "expired"
        self.deliver("sync.updates_available", {"id": "acc-1"})

        def expired_or_down(tesote_id, cursor, count):
            if cursor == "expired":
                raise UserError("HISTORY_SYNC_FORBIDDEN:SKIP")
            raise NetworkRetryableError("Server error 502")

        self.patch(self.tesote, "_sync", expired_or_down)

        self.run_scheduled_action()

        self.assertEqual(self.event().status, "failed")
        self.assertEqual(self.event().processing_log.count("older than"), 1)
        log = self.env["tesote.sync.log"].search([("operation", "=", "webhook")])
        self.assertRecordValues(log, [{"status": "warning", "account_id": self.account().id}])
        self.assertIn("older than", log.details)

    def test_a_notice_stays_when_the_process_ends_before_the_sync(self):
        self.tesote.add_movements("acc-1", 250)
        self.tesote.positions["acc-1"] = "cursor-100"
        self.deliver("sync.updates_available", {"id": "acc-1"})
        answer = self.tesote._sync

        def one_answer(*args):
            if self.tesote.sync_calls:
                raise SystemExit("Odoo stops")
            return answer(*args)

        # Not assertRaises: Odoo's rolls back what happened in it
        with (
            patch.object(self.tesote, "_sync", one_answer),
            self.assertRaisesRegex(SystemExit, "Odoo stops"),
        ):
            self.run_scheduled_action()
        self.env.invalidate_all()

        self.assertEqual(self.event().status, "processing")
        self.assertEqual(self.account().sync_cursor, "cursor-200")
        self.assert_notice_kept_once()

        self.event().write({"status": "pending"})
        self.run_scheduled_action()
        self.assertEqual(self.event().status, "completed")
        self.assertEqual(self.account().transaction_count, 150)
        self.assert_notice_kept_once()

    def test_a_failed_event_is_tried_again(self):
        self.tesote.down = True
        self.deliver("accounts.created", {"id": "acc-1"})
        self.run_scheduled_action()

        event = self.event()
        self.assertRecordValues(event, [{"status": "failed", "retry_count": 1}])
        self.assertIn("503", event.error_message)
        self.assertGreater(event.next_retry_at, fields.Datetime.now())

        self.tesote.down = False
        self.run_scheduled_action()
        self.assertEqual(event.status, "failed", "it waits for the time of the next attempt")

        event.next_retry_at = fields.Datetime.now() - timedelta(minutes=1)
        self.run_scheduled_action()
        self.assertEqual(event.status, "completed")
        self.assertFalse(event.error_message)
        self.assertTrue(self.account())

    def test_the_attempts_have_a_limit(self):
        self.config.retry_max_attempts = 2
        self.tesote.down = True
        self.deliver("accounts.created", {"id": "acc-1"})
        event = self.event()
        for _attempt in range(6):
            self.run_scheduled_action()
            if event.next_retry_at:
                event.next_retry_at = fields.Datetime.now() - timedelta(minutes=1)

        self.assertRecordValues(
            event, [{"status": "failed", "retry_count": 3, "next_retry_at": False}]
        )

    def test_a_person_retries_an_event_that_gave_up(self):
        self.config.retry_max_attempts = 0
        self.tesote.down = True
        self.deliver("accounts.created", {"id": "acc-1"})
        self.run_scheduled_action()
        self.tesote.down = False

        self.on_its_own_cursor(self.event(), "action_retry")

        self.assertEqual(self.event().status, "completed")
        self.assertTrue(self.account())

    def test_an_error_of_the_database_is_recorded_and_the_next_event_is_processed(self):
        self.tesote.add_account("acc-2")
        self.tesote.accounts["acc-1"]["name"] = None
        self.deliver("accounts.created", {"id": "acc-1"}, event_id="evt-1")
        self.deliver("accounts.created", {"id": "acc-2"}, event_id="evt-2")

        self.run_scheduled_action()

        self.assertEqual(self.event("evt-1").status, "failed")
        self.assertTrue(self.event("evt-1").error_message)
        self.assertEqual(self.event("evt-2").status, "completed")
        self.assertTrue(self.account("acc-2"))

    def test_an_interrupted_event_is_taken_up_again(self):
        self.deliver("accounts.created", {"id": "acc-1"})
        event = self.event()
        event.write(
            {
                "status": "processing",
                "processing_started_at": fields.Datetime.now() - timedelta(hours=3),
            }
        )
        self.run_scheduled_action()
        self.assertRecordValues(event, [{"status": "failed", "retry_count": 1}])

    def test_an_event_that_arrives_twice_is_kept_once(self):
        self.tesote.down = True
        self.deliver("accounts.created", {"id": "acc-1"})
        self.run_scheduled_action()

        response = self.deliver("accounts.created", {"id": "acc-1"})

        self.assertEqual(response.json()["result"]["status"], "success")
        self.assertEqual(len(self.event()), 1)

    def test_a_wrong_signature_stores_nothing(self):
        response = self.deliver("accounts.created", {"id": "acc-1"}, secret="another")

        self.assertEqual(response.status_code, 401, "Tesote shows a refused webhook only then")
        self.assertFalse(self.event())
        self.assertEqual(self.config.failed_signature_count, 1)

    def test_only_what_tesote_just_signed_is_taken(self):
        refused = {
            "sent long ago": {"sent_ago": 600},
            "from the future": {"sent_ago": -600},
            "another id": {"headers": {"X-Tesote-Webhook-Id": "evt-2"}},
            "another event": {"headers": {"X-Tesote-Webhook-Event": "sync.updates_available"}},
        }
        for reason, how in refused.items():
            with self.subTest(reason):
                response = self.deliver("accounts.created", {"id": "acc-1"}, **how)

                self.assertGreaterEqual(response.status_code, 400)
                self.assertFalse(self.env["tesote.webhook.event"].search([]))

        self.deliver("accounts.created", {"id": "acc-1"}, sent_ago=60)
        self.assertTrue(self.event())

    def test_a_webhook_that_is_switched_off_is_not_answered_as_delivered(self):
        self.config.enabled = False

        response = self.deliver("accounts.created", {"id": "acc-1"})

        self.assertEqual(response.status_code, 503)
        self.assertFalse(self.event())

    def test_an_event_that_could_not_be_stored_is_answered_with_an_error(self):
        def refuse(*args, **kwargs):
            raise ValueError("not stored")

        self.patch(type(self.env["tesote.webhook.event"]), "log_webhook_receipt", refuse)

        response = self.deliver("accounts.created", {"id": "acc-1"})

        self.assertEqual(response.status_code, 500, "Tesote sends it again only then")
        self.assertFalse(self.event())

    def test_the_monitoring_actions_take_the_events_that_arrive(self):
        self.deliver("accounts.created", {"id": "acc-1"})
        self.run_scheduled_action()

        self.run_scheduled_action("ir_cron_webhook_metrics_update")
        self.run_scheduled_action("ir_cron_webhook_alert_check")

        monitor = self.env["tesote.webhook.monitor"].search([])
        self.assertEqual((monitor.backend_id, monitor.total_processed), (self.backend, 1))

    def test_the_figures_count_an_event_once(self):
        self.tesote.down = True
        self.deliver("accounts.created", {"id": "acc-1"})
        self.run_scheduled_action()
        self.run_scheduled_action("ir_cron_webhook_metrics_update")
        self.run_scheduled_action("ir_cron_webhook_metrics_update")

        monitor = self.env["tesote.webhook.monitor"].search([])
        self.assertRecordValues(
            monitor, [{"total_received": 1, "total_processed": 0, "total_failed": 1}]
        )

        self.tesote.down = False
        self.on_its_own_cursor(self.event(), "action_retry")
        self.run_scheduled_action("ir_cron_webhook_metrics_update")
        self.assertRecordValues(
            monitor,
            [
                {
                    "total_received": 1,
                    "total_processed": 1,
                    "total_failed": 0,
                    "total_retried": 1,
                    "success_rate": 100.0,
                }
            ],
        )
        by_type = json.loads(monitor.metrics_by_type)
        self.assertEqual(by_type["accounts.created"]["received"], 1)

    def test_an_update_of_the_module_makes_no_hour_be_counted_again(self):
        """It changes every event, and there may be tens of thousands."""
        now = fields.Datetime.now()
        for number in range(3):
            self.deliver("accounts.created", {"id": "acc-1"}, event_id=f"evt-{number}")
        self.run_scheduled_action()
        events = self.env["tesote.webhook.event"].search([]).sorted("event_id")
        for days, event in enumerate(events):
            started = now - timedelta(days=days)
            event.write(
                {
                    "received_at": started,
                    "processing_started_at": started,
                    "processed_at": started,
                }
            )
        counted = []
        Monitor = type(self.env["tesote.webhook.monitor"])
        update_metrics = Monitor.update_metrics
        self.patch(
            Monitor,
            "update_metrics",
            lambda monitor, event: counted.append(event.event_id) or update_metrics(monitor, event),
        )

        self.run_scheduled_action("ir_cron_webhook_metrics_update")

        just_now = now - timedelta(minutes=1)
        self.assertGreater(min(events.mapped("write_date")), just_now, "all of them changed")
        self.assertEqual(counted, ["evt-0"])

    def test_the_figures_have_an_event_whose_processing_was_interrupted(self):
        self.config.retry_max_attempts = 0
        self.deliver("accounts.created", {"id": "acc-1"})
        self.event().write(
            {
                "status": "processing",
                "processing_started_at": fields.Datetime.now() - timedelta(hours=3),
            }
        )

        self.run_scheduled_action()
        self.run_scheduled_action("ir_cron_webhook_metrics_update")

        self.assertEqual(self.env["tesote.webhook.monitor"].search([]).total_failed, 1)
