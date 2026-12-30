# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""An Odoo with several companies: what each one sees, and in which one an entry is posted."""

import json

from lxml import etree
from odoo import Command, fields
from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.exceptions import AccessError, UserError
from odoo.tests import new_test_user, tagged

from .common import TesoteCase

MODELS = (
    "tesote.backend",
    "tesote.account",
    "tesote.transaction",
    "tesote.sync.log",
    "tesote.webhook.config",
    "tesote.webhook.event",
    "tesote.webhook.monitor",
)


@tagged("post_install", "-at_install")
class TestCompanies(TesoteCase, AccountTestInvoicingCommon):
    """`company` has the connection to Tesote, with one account of its own and one of `other`."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.company_data["company"]
        cls.other = cls.setup_other_company(name="Other company")["company"]
        groups = "base.group_user,account.group_account_manager"
        cls.manager = new_test_user(cls.env, "tesote_manager", groups, company_id=cls.company.id)
        cls.other_manager = new_test_user(
            cls.env, "tesote_other_manager", groups, company_id=cls.other.id
        )

    def setUp(self):
        super().setUp()
        self.backend = self.create_backend(company_id=self.company.id)
        self.config = self.env["tesote.webhook.config"].create({"backend_id": self.backend.id})
        for number in (1, 2):
            self.tesote.add_account(f"acc-{number}", balance_cents="10000")
            self.tesote.add_movements(f"acc-{number}", 2)
        self.import_accounts(self.backend)
        self.account, self.other_account = self.backend.account_ids.sorted("tesote_id")

    def receive(self, tesote_id):
        """The event as the endpoint stores it, processed by the scheduled action."""
        event = self.env["tesote.webhook.event"].create(
            {
                "event_id": f"evt-{tesote_id}",
                "event_type": "accounts.updated",
                "payload": json.dumps({"data": {"id": tesote_id, "account_name": "Bank account"}}),
                "backend_id": self.backend.id,
                "webhook_config_id": self.config.id,
            }
        )
        self.on_its_own_cursor(event.browse(), "_cron_process_events")
        self.assertEqual(event.status, "completed", event.error_message)
        return event

    def seen_by(self, user, model, companies=None):
        context = {"allowed_company_ids": companies.ids} if companies else {}
        return self.env[model].with_user(user).with_context(**context).search([])

    def create_bank(self, company, code="101901"):
        return (
            self.env["account.account"]
            .with_company(company)
            .create(
                {
                    "name": f"Bank {company.name}",
                    "code": code,
                    "account_type": "asset_cash",
                    "company_ids": [Command.set(company.ids)],
                }
            )
        )

    def create_suspense(self):
        self.backend.suspense_account_id = self.env["account.account"].create(
            {
                "name": "Suspense",
                "code": "190001",
                "account_type": "asset_current",
                "company_ids": [Command.set(self.company.ids)],
            }
        )

    def share_suspense(self):
        self.backend.suspense_account_id.with_context(
            allowed_company_ids=(self.company + self.other).ids
        ).write(
            {
                "company_ids": [Command.link(self.other.id)],
                "code_mapping_ids": [
                    Command.create({"company_id": self.other.id, "code": "190001"})
                ],
            }
        )

    def map_accounts(self):
        """Each one to the bank account of its company."""
        self.other_account.company_id = self.other
        self.account.odoo_account_id = self.create_bank(self.company)
        self.other_account.odoo_account_id = self.create_bank(self.other)

    def entry(self, account):
        return self.env["account.move"].search([("ref", "=", f"TESOTE-BAL-{account.tesote_id}")])

    # What each company sees

    def test_a_company_sees_nothing_of_another(self):
        self.on_its_own_cursor(self.backend, "sync_transactions_v2", user=self.manager.id)
        self.receive("acc-1")
        self.env["tesote.webhook.monitor"].update_recent_metrics()

        for model in MODELS:
            with self.subTest(model):
                self.assertTrue(self.seen_by(self.manager, model))
                self.assertFalse(self.seen_by(self.other_manager, model))

    def test_an_account_brings_what_is_its_own_to_its_company(self):
        for account in self.backend.account_ids:
            self.on_its_own_cursor(account, "import_transactions")
            self.receive(account.tesote_id)
        self.other_account.company_id = self.other

        for user, account in (
            (self.manager, self.account),
            (self.other_manager, self.other_account),
        ):
            with self.subTest(user.login):
                self.assertEqual(self.seen_by(user, "tesote.account"), account)
                self.assertEqual(self.seen_by(user, "tesote.transaction"), account.transaction_ids)
                for model in ("tesote.sync.log", "tesote.webhook.event"):
                    seen = self.seen_by(user, model)
                    self.assertIn(account, seen.account_id)
                    self.assertLessEqual(seen.account_id, account)

    def test_a_person_with_two_companies_sees_the_ones_they_chose(self):
        self.other_account.company_id = self.other
        self.manager.company_ids |= self.other

        for companies, accounts in (
            (self.company, self.account),
            (self.other, self.other_account),
            (self.company + self.other, self.account + self.other_account),
        ):
            with self.subTest(companies.mapped("name")):
                self.assertEqual(self.seen_by(self.manager, "tesote.account", companies), accounts)

    def test_nobody_reaches_a_record_of_another_company_by_its_id(self):
        account = self.account.with_user(self.other_manager)
        backend = self.backend.with_user(self.other_manager)
        for name, action in (
            ("read", lambda: account.read(["name"])),
            ("sync", account.import_transactions),
            ("account", account.sync_from_tesote),
            ("entry", account.sync_balance_to_odoo),
            ("take", lambda: account.write({"company_id": self.other.id})),
            ("settings", lambda: backend.read(["name"])),
            ("import", backend.import_accounts),
        ):
            with self.subTest(name), self.assertRaises(AccessError):
                action()

    def test_the_other_company_works_with_its_own_account(self):
        self.other_account.company_id = self.other
        account = self.other_account.with_user(self.other_manager)

        self.on_its_own_cursor(account, "import_transactions", user=self.other_manager.id)

        self.assertEqual(account.transaction_count, 2)
        self.assertEqual(self.seen_by(self.other_manager, "tesote.sync.log").status, "success")
        for record in (account, account.transaction_ids[0]):
            arch = etree.fromstring(record.get_view(view_type="form")["arch"])
            names = {node.get("name") for node in arch.iter("field")} & record._fields.keys()
            values = record.web_read(
                {
                    name: {"fields": {"display_name": {}}}
                    if record._fields[name].type == "many2one"
                    else {}
                    for name in names
                }
            )
            self.assertEqual(values[0]["backend_id"]["display_name"], self.backend.name)

    def test_the_settings_say_that_they_are_of_another_company(self):
        for model in ("tesote.backend", "tesote.webhook.config"):
            with self.subTest(model), self.assertRaisesRegex(UserError, "another company"):
                self.env[model].with_user(self.other_manager).action_open_configuration()
            self.assertEqual(self.env[model].search_count([]), 1)
        with self.assertRaisesRegex(UserError, "Only one"):
            self.env["tesote.backend"].with_user(self.other_manager).create({"api_token": "x"})

    def test_an_odoo_with_one_company_is_not_asked_for_it(self):
        user = new_test_user(
            self.env,
            "tesote_one_company",
            "base.group_user,account.group_account_manager",
            company_id=self.company.id,
        )
        user.groups_id -= self.env.ref("base.group_multi_company")
        for model, view_type, view in (
            ("tesote.backend", "form", "view_tesote_backend_form"),
            ("tesote.account", "form", "view_tesote_account_form"),
            ("tesote.account", "list", "view_tesote_account_tree"),
            ("tesote.account", "list", "view_tesote_account_mapping_tree"),
            ("tesote.sync.log", "list", "view_tesote_sync_log_list"),
            ("tesote.sync.log", "form", "view_tesote_sync_log_form"),
        ):
            with self.subTest(view):
                arch = etree.fromstring(
                    self.env[model]
                    .with_user(user)
                    .get_view(self.env.ref(f"tesote_connector.{view}").id, view_type)["arch"]
                )
                company_fields = arch.xpath("//field[@name='company_id']")
                if arch.xpath("//field[@name='odoo_account_id' or @name='suspense_account_id']"):
                    self.assertTrue(company_fields, "the choice of Odoo accounts depends on it")
                for field in company_fields:
                    self.assertIn("True", (field.get("invisible"), field.get("column_invisible")))

    # Which company an account has

    def test_a_new_account_starts_in_the_company_of_the_settings(self):
        self.assertEqual(self.backend.account_ids.company_id, self.company)

        self.tesote.add_account("acc-3")
        event = self.receive("acc-3")
        self.assertEqual(event.account_id.company_id, self.company)
        self.assertEqual(event.company_id, self.company)

        event.account_id.company_id = self.other
        self.assertEqual(event.company_id, self.other)

    def test_an_account_is_linked_to_an_odoo_account_of_its_company(self):
        with self.assertRaisesRegex(UserError, "Incompatible companies"):
            self.account.odoo_account_id = self.create_bank(self.other)

    def test_the_accounts_follow_the_settings_to_another_company(self):
        third = self.setup_other_company(name="Third company")["company"]
        self.other_account.company_id = self.other
        self.tesote.add_account("acc-3")
        self.import_accounts(self.backend)
        closed = self.backend.account_ids - self.account - self.other_account
        closed.active = False

        self.backend.company_id = third

        self.assertEqual(self.account.company_id, third)
        self.assertEqual(closed.company_id, third)
        self.assertEqual(self.other_account.company_id, self.other)

    def test_an_account_linked_to_a_company_stays_there_when_the_settings_move(self):
        self.account.odoo_account_id = self.create_bank(self.company)

        self.backend.company_id = self.other

        self.assertEqual(self.account.company_id, self.company)
        self.assertEqual(self.other_account.company_id, self.other)

    def test_what_is_left_of_a_deleted_account_stays_in_its_company(self):
        self.other_account.company_id = self.other
        event = self.receive("acc-2")
        self.on_its_own_cursor(self.other_account, "import_transactions")
        log = self.last_log(self.backend)

        self.other_account.unlink()

        self.assertFalse(event.account_id + log.account_id)
        self.assertEqual(event.company_id + log.company_id, self.other)

    # The imports, for every company

    def test_an_import_posts_each_entry_in_the_company_of_its_account(self):
        self.create_suspense()
        self.share_suspense()
        self.map_accounts()

        # Started by somebody who does not see the other company
        self.import_accounts(self.backend.with_user(self.manager))

        self.assertEqual(self.env["tesote.account"].search_count([]), 2)
        for account in (self.account, self.other_account):
            entry = self.entry(account)
            self.assertEqual(entry.company_id, account.company_id)
            self.assertEqual(entry.journal_id.company_id, account.company_id)
            self.assertEqual(
                entry.line_ids.account_id,
                account.odoo_account_id + self.backend.suspense_account_id,
            )
        for user, imported in ((self.manager, 2), (self.other_manager, 0)):
            log = self.seen_by(user, "tesote.sync.log").sorted("id")[-1]
            self.assertRecordValues(log, [{"status": "success", "records_added": imported}])
            self.assertIn("1 balance entries posted", log.details)

        self.import_accounts(self.backend)
        self.assertEqual(len(self.entry(self.account) + self.entry(self.other_account)), 2)

    def test_the_log_of_a_company_does_not_name_the_accounts_of_another(self):
        self.create_suspense()
        self.map_accounts()

        self.import_accounts(self.backend)

        self.assertEqual(self.entry(self.account).company_id, self.company)
        self.assertFalse(self.entry(self.other_account))
        log = self.seen_by(self.other_manager, "tesote.sync.log")
        self.assertRecordValues(log, [{"status": "warning", "operation": "import_accounts"}])
        self.assertIn("suspense account", log.details)
        self.assertIn(self.other_account.name, log.details)
        for log in self.seen_by(self.manager, "tesote.sync.log"):
            self.assertNotIn(self.other_account.name, log.details)

    def test_two_companies_share_an_odoo_account(self):
        shared = self.env["account.account"].create(
            {"name": "Shared", "code": "101955", "account_type": "asset_current"}
        )
        self.create_suspense()
        self.share_suspense()
        shared.with_context(allowed_company_ids=(self.company + self.other).ids).write(
            {
                "company_ids": [Command.link(self.other.id)],
                "code_mapping_ids": [
                    Command.create({"company_id": self.other.id, "code": "101955"})
                ],
            }
        )
        self.other_account.company_id = self.other
        self.backend.account_ids.odoo_account_id = shared

        self.import_accounts(self.backend)

        self.assertEqual(self.entry(self.account).company_id, self.company)
        self.assertEqual(self.entry(self.other_account).company_id, self.other)

    def test_a_company_and_its_branch_do_not_share_an_odoo_account(self):
        """The balance of the parent has the lines of the branch too."""
        branch = self.env["res.company"].create({"name": "Branch", "parent_id": self.company.id})
        self.create_suspense()
        self.other_account.company_id = branch
        self.backend.account_ids.odoo_account_id = self.create_bank(self.company)

        self.import_accounts(self.backend)

        self.assertFalse(self.entry(self.account) + self.entry(self.other_account))

    def test_a_scheduled_sync_reads_the_accounts_of_every_company(self):
        self.other_account.company_id = self.other
        cron = self.env.ref("tesote_connector.ir_cron_tesote_sync_transactions")
        self.env.flush_all()

        self.backend.with_user(cron.user_id)._scheduled_full_sync_background(self.backend.id)
        self.env.invalidate_all()

        for user, account in (
            (self.manager, self.account),
            (self.other_manager, self.other_account),
        ):
            with self.subTest(user.login):
                movements = self.seen_by(user, "tesote.transaction")
                self.assertEqual(len(movements), 2)
                self.assertEqual(movements.account_id, account)
                log = self.seen_by(user, "tesote.sync.log").sorted("id")[-1]
                self.assertRecordValues(log, [{"operation": "scheduled_sync", "status": "success"}])
                self.assertIn("1 accounts synced: 2 transactions added", log.details)

    def test_a_movement_without_a_known_currency_has_the_one_of_its_company(self):
        self.other.currency_id = self.setup_other_currency("EUR")
        self.other_account.write({"company_id": self.other.id, "currency_id": False})

        movement = self.env["tesote.transaction"].create_from_sync_data(
            self.other_account, self.tesote.movement("acc-2", 9, iso_currency_code="XXX")
        )

        self.assertEqual(movement.currency_id.name, "EUR")

    def test_the_entry_of_a_movement_is_posted_in_the_company_of_its_account(self):
        self.other_account.company_id = self.other
        movement = self.env["tesote.transaction"].create(
            {
                "name": "Movement",
                "tesote_id": "movement-1",
                "account_id": self.other_account.id,
                "backend_id": self.backend.id,
                "amount": 120.0,
                "currency_id": self.other.currency_id.id,
                "transaction_date": fields.Date.today(),
            }
        )

        entry = movement.with_user(self.other_manager).create_journal_entry()

        self.assertEqual(entry.company_id, self.other)
        self.assertEqual(entry.line_ids.account_id.company_ids, self.other)
