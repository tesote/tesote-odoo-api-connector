# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""An account, or the settings, that go to another company: the balance, the logs and the events."""

import json

from odoo import Command
from odoo.tests import tagged

from .common import CompaniesCase


@tagged("post_install", "-at_install")
class TestChangingCompany(CompaniesCase):
    def create_branch(self):
        branch = self.env["res.company"].create({"name": "Branch", "parent_id": self.company.id})
        self.env.user.company_ids |= branch
        return branch

    def create_shared_account(self, companies):
        return (
            self.env["account.account"]
            .with_context(allowed_company_ids=companies.ids)
            .create(
                {
                    "name": "Shared",
                    "account_type": "asset_current",
                    "company_ids": [Command.set(companies.ids)],
                    "code_mapping_ids": [
                        Command.create({"company_id": company.id, "code": "101955"})
                        for company in companies
                    ],
                }
            )
        )

    def balance_of(self, odoo_account, company):
        """As the reports of the company show it: with its branches."""
        lines = self.env["account.move.line"].search(
            [
                ("account_id", "=", odoo_account.id),
                ("parent_state", "=", "posted"),
                ("company_id", "child_of", company.id),
            ]
        )
        return sum(lines.mapped("balance"))

    def log_of(self, company):
        return self.env["tesote.sync.log"].search(
            [("company_id", "=", company.id)], order="id desc", limit=1
        )

    # The balance entries

    def post_and_move(self, record, company, bank):
        """Post the balance of the account, take `record` to `company`, and import again."""
        self.create_suspense()
        self.account.odoo_account_id = bank
        self.import_accounts(self.backend)
        self.assertEqual(self.balance_of(bank, self.company), 100.0)

        record.company_id = company
        self.assertEqual(self.account.company_id, company)
        self.import_accounts(self.backend)

    def test_a_balance_counts_once_when_the_account_goes_to_a_branch(self):
        branch = self.create_branch()
        bank = self.create_bank(self.company)

        self.post_and_move(self.account, branch, bank)

        self.assertEqual(self.balance_of(bank, self.company), 100.0)
        self.assertEqual(self.entry(self.account).company_id, self.company)
        log = self.log_of(branch)
        self.assertEqual(log.status, "warning")
        self.assertIn(
            f"{self.account.name}: It has balance entries in another company", log.details
        )

    def test_a_balance_counts_once_when_the_settings_go_to_a_branch(self):
        branch = self.create_branch()
        bank = self.create_bank(self.company)

        self.post_and_move(self.backend, branch, bank)

        self.assertEqual(self.balance_of(bank, self.company), 100.0)
        self.assertIn("balance entries in another company", self.log_of(branch).details)

    def test_the_balance_is_posted_after_the_earlier_entry_was_reversed(self):
        branch = self.create_branch()
        bank = self.create_bank(self.company)
        self.post_and_move(self.account, branch, bank)

        reversal = self.entry(self.account)._reverse_moves()
        self.import_accounts(self.backend)
        self.assertEqual(len(self.entry(self.account)), 1, "a draft reverses nothing yet")

        reversal.action_post()
        self.import_accounts(self.backend)
        self.import_accounts(self.backend)

        self.assertEqual(len(self.entry(self.account)), 2)
        self.assertEqual(self.balance_of(bank, branch), 100.0)
        self.assertEqual(self.balance_of(bank, self.company), 100.0)
        self.assertEqual(self.log_of(branch).status, "success", self.log_of(branch).details)

    def test_nothing_is_posted_when_the_reversal_was_itself_reversed(self):
        branch = self.create_branch()
        bank = self.create_bank(self.company)
        self.post_and_move(self.account, branch, bank)

        reversal = self.entry(self.account)._reverse_moves()
        reversal.action_post()
        reversal._reverse_moves().action_post()
        self.assertEqual(self.balance_of(bank, self.company), 100.0, "the first entry counts again")
        self.import_accounts(self.backend)

        self.assertEqual(self.balance_of(bank, self.company), 100.0)
        self.assertIn("balance entries in another company", self.log_of(branch).details)

    def test_nothing_is_posted_in_a_company_that_shares_the_odoo_account(self):
        bank = self.create_shared_account(self.company + self.other)

        self.create_suspense()
        self.share_suspense()
        self.account.odoo_account_id = bank
        self.import_accounts(self.backend)
        self.account.company_id = self.other
        self.import_accounts(self.backend)

        self.assertEqual(self.entry(self.account).company_id, self.company)
        self.assertEqual(self.balance_of(bank, self.other), 0.0)
        log = self.log_of(self.other)
        self.assertIn("balance entries in another company", log.details)
        self.assertNotIn(self.company.name, log.details)

    # The settings

    def test_the_settings_go_without_an_account_of_an_odoo_account_of_two_companies(self):
        third = self.setup_other_company(name="Third company")["company"]
        self.account.odoo_account_id = self.create_shared_account(self.company + self.other)

        self.backend.company_id = third

        self.assertEqual(self.account.company_id, self.company)
        self.assertEqual(self.other_account.company_id, third)

    def test_the_settings_go_without_an_account_whose_company_the_update_could_not_tell(self):
        third = self.setup_other_company(name="Third company")["company"]
        fourth = self.setup_other_company(name="Fourth company")["company"]
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE tesote_account SET odoo_account_id = %s WHERE id = %s",
            (self.create_shared_account(self.other + third).id, self.account.id),
        )
        self.env.invalidate_all()

        self.backend.company_id = fourth

        self.assertEqual(self.account.company_id, self.company)
        self.assertEqual(self.other_account.company_id, fourth)

    def test_the_settings_leave_no_account_in_an_archived_company(self):
        archived = self.setup_other_company(name="Archived company")["company"]
        bank = self.create_bank(archived)
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE tesote_account SET odoo_account_id = %s WHERE id = %s",
            (bank.id, self.account.id),
        )
        archived.active = False
        self.env.flush_all()
        self.env.invalidate_all()

        self.backend.company_id = self.other

        self.assertEqual(self.account.company_id, self.company)

    # The logs

    def test_the_log_of_a_company_names_its_own_accounts_only(self):
        branch = self.create_branch()
        self.tesote.add_account("acc-3")
        self.import_accounts(self.backend)
        third_account = self.backend.account_ids - self.account - self.other_account
        self.create_suspense()
        self.other_account.company_id = branch
        self.backend.account_ids.odoo_account_id = self.create_bank(self.company)
        self.backend.account_ids.balance_received = True
        self.tesote.add_account("acc-3", balance_cents="10000")

        self.import_accounts(self.backend)

        own, of_the_branch = self.log_of(self.company).details, self.log_of(branch).details
        self.assertIn(f"linked to {third_account.name}, an account of another company too", own)
        self.assertNotIn(self.other_account.name, own)
        self.assertIn("linked to an account of another company too", of_the_branch)
        self.assertNotIn(self.account.name, of_the_branch)
        self.assertNotIn(third_account.name, of_the_branch)

    def test_a_log_about_an_account_is_for_who_sees_the_account(self):
        log = self.env["tesote.sync.log"].create_log(
            self.backend, "manual_sync", account_id=self.account.id
        )
        log.company_id = self.other

        self.assertNotIn(log, self.seen_by(self.other_manager, "tesote.sync.log"))

    # The events

    def create_events(self, tesote_id, *event_types):
        return self.env["tesote.webhook.event"].create(
            [
                {
                    "event_id": f"evt-{number}",
                    "event_type": event_type,
                    "payload": json.dumps({"data": {"account_id": tesote_id}}),
                    "backend_id": self.backend.id,
                    "webhook_config_id": self.config.id,
                }
                for number, event_type in enumerate(event_types)
            ]
        )

    def test_every_event_of_a_new_account_goes_with_it(self):
        """Also the ones that arrived before the first was processed."""
        self.tesote.add_account("acc-3")
        events = self.create_events(
            "acc-3", "accounts.created", "sync.updates_available", "transactions.created"
        )

        self.on_its_own_cursor(events.browse(), "_cron_process_events")

        account = self.env["tesote.account"].search([("tesote_id", "=", "acc-3")])
        self.assertEqual(events.mapped("status"), ["completed"] * 3)
        account.company_id = self.other
        for event in events:
            self.assertEqual((event.account_id, event.company_id), (account, self.other))

    def test_an_event_that_fails_goes_with_its_account_too(self):
        self.tesote.add_account("acc-3")
        event = self.create_events("acc-3", "accounts.updated")
        self.import_accounts(self.backend)
        self.tesote.down = True

        self.on_its_own_cursor(event.browse(), "_cron_process_events")

        self.assertEqual(event.status, "failed")
        event.account_id.company_id = self.other
        self.assertEqual(event.company_id, self.other)
