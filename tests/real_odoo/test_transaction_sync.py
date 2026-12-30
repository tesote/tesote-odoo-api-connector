# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""The three ways movements are synced: the scheduled action, the backend's button, one account."""

from unittest.mock import patch

from odoo.addons.tesote_connector.components.adapter import NetworkRetryableError
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from .common import TesoteCase


class ProcessEnded(BaseException):
    """No code of the run goes on after it, as when Odoo stops."""


@tagged("post_install", "-at_install")
class TestTransactionSync(TesoteCase, TransactionCase):
    def setUp(self):
        super().setUp()
        self.backend = self.create_backend()

    def import_from_tesote(self, *tesote_ids):
        for tesote_id in tesote_ids:
            self.tesote.add_account(tesote_id)
        self.import_accounts(self.backend)
        return self.backend.account_ids

    def scheduled_sync(self):
        self.env.flush_all()
        try:
            self.backend._scheduled_full_sync_background(self.backend.id)
        finally:
            self.env.invalidate_all()
        return self.last_log(self.backend)

    def button_sync(self):
        self.env.flush_all()
        try:
            self.backend._sync_transactions_background(self.backend.id)
        finally:
            self.env.invalidate_all()
        return self.last_log(self.backend)

    def stored(self, tesote_id):
        return self.env["tesote.transaction"].search([("account_id.tesote_id", "=", tesote_id)])

    def test_every_path_reads_every_page(self):
        self.import_from_tesote("scheduled", "button", "account")
        paths = {
            "scheduled": self.scheduled_sync,
            "button": self.button_sync,
            "account": lambda: self.on_its_own_cursor(
                self.backend, "sync_transactions_v2", self.backend.account_ids.ids
            ),
        }
        for tesote_id, sync in paths.items():
            with self.subTest(path=tesote_id):
                self.tesote.add_movements(tesote_id, 250)

                sync()

                self.assertEqual(len(self.stored(tesote_id)), 250)
                account = self.backend.account_ids.filtered(lambda a: a.tesote_id == tesote_id)
                self.assertEqual(account.sync_cursor, "cursor-250")

    def test_a_failure_in_the_middle_resumes_at_the_failed_page(self):
        account = self.import_from_tesote("acc-1")
        self.tesote.add_movements("acc-1", 250)
        self.tesote.fail_sync_calls = {3}

        log = self.scheduled_sync()

        self.assertEqual(len(self.stored("acc-1")), 200)
        self.assertEqual(account.sync_cursor, "cursor-200")
        self.assertEqual(log.status, "warning")
        self.assertIn("Bank account acc-1", log.details)
        self.assertIn("502", log.details)

        log = self.scheduled_sync()

        self.assertEqual(self.tesote.sync_calls[3:], [("acc-1", "cursor-200")])
        self.assertEqual(len(self.stored("acc-1")), 250)
        self.assertEqual(log.status, "success")

    def test_one_failing_account_does_not_stop_the_others(self):
        self.import_from_tesote("acc-1", "acc-2")
        self.tesote.add_movements("acc-1", 10)
        self.tesote.add_movements("acc-2", 10)
        for sync in (self.scheduled_sync, self.button_sync):
            with self.subTest(sync=sync.__name__):
                self.tesote.sync_calls.clear()
                self.tesote.fail_sync_calls = {1}

                log = sync()

                self.assertEqual(log.status, "warning")
                self.assertEqual(len(self.tesote.sync_calls), 2)

    def test_a_failure_while_syncing_one_account_reaches_the_person(self):
        self.import_from_tesote("acc-1")
        self.tesote.add_movements("acc-1", 250)
        self.tesote.fail_sync_calls = {2}

        with self.assertRaisesRegex(UserError, "502"):
            self.on_its_own_cursor(self.backend.account_ids, "import_transactions")

        self.env.invalidate_all()
        self.assertEqual(len(self.stored("acc-1")), 100)
        self.assertEqual(self.backend.account_ids.sync_cursor, "cursor-100")

    def test_a_run_has_a_bound_and_the_next_one_continues(self):
        account = self.import_from_tesote("acc-1")
        self.tesote.add_movements("acc-1", 250)
        self.patch(type(self.backend), "_sync_max_pages", 2)
        cron = self.env.ref("tesote_connector.ir_cron_tesote_sync_transactions")
        cron.active = True

        log = self.scheduled_sync()

        self.assertEqual(account.sync_cursor, "cursor-200")
        self.assertEqual(log.status, "warning")
        self.assertIn("Bank account acc-1", log.details)
        self.assertTrue(
            self.env["ir.cron.trigger"].search([("cron_id", "=", cron.id)]),
            "the next run does not wait for the interval",
        )

        self.assertEqual(self.scheduled_sync().status, "success")
        self.assertEqual(len(self.stored("acc-1")), 250)

    def test_a_cursor_that_does_not_advance_stops_the_sync(self):
        self.import_from_tesote("acc-1")
        self.tesote.add_movements("acc-1", 10)
        answer = self.tesote._sync("acc-1", None, 100) | {"has_more": True}
        self.patch(self.tesote, "_sync", lambda *args: self.tesote.sync_calls.append(1) or answer)

        log = self.scheduled_sync()

        self.assertLess(len(self.tesote.sync_calls), 5)
        self.assertEqual(log.status, "warning")

    def test_an_account_whose_cursor_expired_goes_on_without_it(self):
        account = self.import_from_tesote("acc-1")
        account.sync_cursor = "expired"
        self.tesote.add_movements("acc-1", 5)
        answer = self.tesote._sync

        def expired_or_answer(tesote_id, cursor, count):
            if cursor == "expired":
                raise UserError("HISTORY_SYNC_FORBIDDEN:SKIP")
            return answer(tesote_id, cursor, count)

        self.patch(self.tesote, "_sync", expired_or_answer)

        log = self.scheduled_sync()

        self.assertEqual(len(self.stored("acc-1")), 5)
        self.assertEqual(account.sync_cursor, "cursor-5")
        self.assertIn("older than", log.details)

    def test_a_movement_created_and_changed_in_one_page_is_stored(self):
        self.import_from_tesote("acc-1")
        self.tesote.add_movements("acc-1", 1, kind="modified")

        self.scheduled_sync()

        self.assertEqual(self.stored("acc-1").name, "Movement 0")

    def test_a_page_read_twice_changes_nothing(self):
        account = self.import_from_tesote("acc-1")
        self.tesote.add_movements("acc-1", 20)
        self.scheduled_sync()
        account.sync_cursor = "cursor-0"

        self.scheduled_sync()

        self.assertEqual(len(self.tesote.sync_calls), 2)
        self.assertEqual(len(self.stored("acc-1")), 20)

    def test_amounts_are_read_in_the_smallest_unit_of_their_currency(self):
        for currency, cents, amount in (
            ("USD", -1501, -15.01),
            ("CLP", -250_000, -250_000.0),
            ("KWD", 1501, 1.501),
        ):
            with self.subTest(currency=currency):
                self.tesote.add_account(currency, currency=currency)
                self.import_accounts(self.backend)
                movement = self.tesote.movement(currency, 1, cents, iso_currency_code=currency)
                self.tesote.events[currency] = [("added", movement)]
                self.scheduled_sync()
                self.assertRecordValues(
                    self.stored(currency),
                    [{"amount": amount, "currency_id": self.currency(currency)}],
                )

                self.stored(currency).amount = 0
                self.tesote.events[currency].append(("modified", movement))
                self.scheduled_sync()
                self.assertEqual(self.stored(currency).amount, amount)

    def test_the_upgrade_reads_the_stored_amounts_in_the_same_unit(self):
        amounts = {"USD": (-15.01, -15.01), "CLP": (-2500.0, -250_000.0), "KWD": (15.01, 1.501)}
        for currency, (stored, _amount) in amounts.items():
            self.tesote.add_account(currency, currency=currency)
            self.tesote.add_movements(currency, 1)
        self.import_accounts(self.backend)
        self.scheduled_sync()
        for currency, (stored, _amount) in amounts.items():
            self.env.cr.execute(
                "UPDATE tesote_transaction SET amount = %s WHERE id = %s",
                (stored, self.stored(currency).id),
            )

        self.run_upgrade_script("18.0.1.1.0", "post-read_amounts_in_smallest_unit.py")

        for currency, (_stored, amount) in amounts.items():
            self.assertEqual(self.stored(currency).amount, amount, currency)

    def currency(self, name):
        return self.env["res.currency"].search([("name", "=", name)]).id

    def test_the_first_page_waits_in_odoo_when_it_cannot_be_stored(self):
        """Tesote sends it only once: a second call without a cursor goes on after it."""
        account = self.import_from_tesote("acc-1")
        self.tesote.add_movements("acc-1", 150)
        self.tesote.events["acc-1"][5][1]["date"] = None

        for _attempt in range(2):
            log = self.scheduled_sync()
            self.assertFalse(self.stored("acc-1"))
            self.assertEqual(log.status, "warning")

        Transaction = type(self.env["tesote.transaction"])
        with patch.object(Transaction, "_parse_date", lambda record, date: date or "2026-01-15"):
            log = self.scheduled_sync()

        self.assertEqual(log.status, "success", log.details)
        self.assertEqual(len(self.stored("acc-1")), 150)
        self.assertFalse(account.page_to_store)

    def test_a_first_page_that_never_arrived_is_said(self):
        self.import_from_tesote("acc-1")
        self.tesote.add_movements("acc-1", 250)
        self.tesote.lose_sync_answers = {1}
        self.scheduled_sync()

        log = self.scheduled_sync()

        self.assertEqual(len(self.stored("acc-1")), 150)
        self.assertEqual(log.status, "warning")
        self.assertIn("Bank account acc-1", log.details)
        self.assertIn("new API token", log.details)

        self.tesote.positions.clear()  # what a new token does
        self.backend.account_ids.sync_cursor = False
        self.assertEqual(self.scheduled_sync().status, "success")
        self.assertEqual(len(self.stored("acc-1")), 250)

    def test_a_notice_stays_when_the_process_ends_before_the_run(self):
        account = self.import_from_tesote("acc-1")
        self.tesote.add_movements("acc-1", 250)
        answer = self.tesote._sync
        for notice, cursor in (("new API token", False), ("older than", "expired")):
            with self.subTest(notice):
                account.transaction_ids.unlink()
                account.sync_cursor = cursor
                self.tesote.positions["acc-1"] = "cursor-100"
                answers = []

                def one_answer(tesote_id, cursor, count):
                    if cursor == "expired":
                        raise UserError("HISTORY_SYNC_FORBIDDEN:SKIP")
                    if answers:
                        raise ProcessEnded("Odoo stops")
                    answers.append(answer(tesote_id, cursor, count))
                    return answers[0]

                # Not assertRaises: Odoo's rolls back what happened in it, the log too
                with (
                    patch.object(self.tesote, "_sync", one_answer),
                    self.assertRaisesRegex(ProcessEnded, "Odoo stops"),
                ):
                    self.scheduled_sync()

                self.assertEqual(account.sync_cursor, "cursor-200")
                self.assertIn(f"{account.name}: ", self.last_log(self.backend).details)
                self.assertIn(notice, self.last_log(self.backend).details)

                log = self.scheduled_sync()
                self.assertEqual(log.status, "success", "the next run does not find it again")
                self.assertEqual(len(self.stored("acc-1")), 150)

    def test_a_person_does_not_wait_longer_than_odoo_lets_a_request_run(self):
        account = self.import_from_tesote("acc-1")
        self.tesote.add_movements("acc-1", 250)
        self.pages_take(40)

        action = self.on_its_own_cursor(account, "import_transactions")

        self.assertEqual(action["params"]["type"], "warning")
        self.assertEqual(account.sync_cursor, "cursor-200")

    def test_a_failed_run_leaves_its_log(self):
        self.import_from_tesote("acc-1")
        self.tesote.down = True

        # Not assertRaises: Odoo's rolls back what happened in it, the log too
        with self.assertRaisesRegex(NetworkRetryableError, "503"):
            self.scheduled_sync()

        log = self.last_log(self.backend)
        self.assertEqual((log.operation, log.status), ("scheduled_sync", "error"))
        self.assertIn("503", log.error_message)

        self.import_accounts(self.backend)
        log = self.last_log(self.backend)
        self.assertEqual((log.operation, log.status), ("import_accounts", "error"))
