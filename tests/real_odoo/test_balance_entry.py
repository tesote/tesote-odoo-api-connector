# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""The entry that brings an Odoo account to the balance Tesote reports."""

from datetime import timedelta

from freezegun import freeze_time
from odoo import Command, fields
from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import TesoteCase


@tagged("post_install", "-at_install")
class TestBalanceEntry(TesoteCase, AccountTestInvoicingCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.company_data["company"]
        cls.usd = cls.company.currency_id
        cls.today = fields.Date.today()
        cls.ves = cls.setup_other_currency("VES", rates=[(cls.today - timedelta(days=30), 300.0)])

    def setUp(self):
        super().setUp()
        self.suspense = self.create_account("190001", account_type="asset_current")
        self.backend = self.create_backend(
            company_id=self.company.id, suspense_account_id=self.suspense.id
        )

    def create_account(self, code, account_type="asset_cash", **values):
        return self.env["account.account"].create(
            {"name": f"Account {code}", "code": code, "account_type": account_type, **values}
        )

    def book(self, account, debit, amount_currency=None, company=None):
        """Post `debit` of the company's currency (negative: a credit) on `account`."""
        company = company or self.company
        journal = self.env["account.journal"].search(
            [("type", "=", "general"), ("company_id", "parent_of", company.id)], limit=1
        )
        counterpart = self.env["account.account"].search(
            [
                *self.env["account.account"]._check_company_domain(company),
                ("account_type", "=", "equity"),
            ],
            limit=1,
        )
        line = {"account_id": account.id, "balance": debit}
        if amount_currency is not None:
            line |= {"currency_id": self.ves.id, "amount_currency": amount_currency}
        move = self.env["account.move"].create(
            {
                "journal_id": journal.id,
                "company_id": company.id,
                "line_ids": [
                    Command.create(line),
                    Command.create({"account_id": counterpart.id, "balance": -debit}),
                ],
            }
        )
        move.action_post()

    def map_account(self, odoo_account, tesote_id="acc-1"):
        """Import the account from Tesote, then map it, as a person does."""
        suspense, self.backend.suspense_account_id = self.backend.suspense_account_id, False
        self.import_accounts(self.backend)
        self.backend.suspense_account_id = suspense
        account = self.backend.account_ids.filtered(lambda a: a.tesote_id == tesote_id)
        account.odoo_account_id = odoo_account
        return account

    def entries(self, tesote_id="acc-1"):
        return self.env["account.move"].search([("ref", "=", f"TESOTE-BAL-{tesote_id}")])

    def balance_of(self, account):
        lines = self.env["account.move.line"].search(
            [("account_id", "=", account.id), ("parent_state", "=", "posted")]
        )
        return sum(lines.mapped("balance")), sum(lines.mapped("amount_currency"))

    # The account's currency

    def test_an_account_in_the_company_currency_is_brought_to_tesotes_balance(self):
        bank = self.create_account("101901")
        self.book(bank, 50.0)
        self.tesote.add_account("acc-1", balance_cents="10000", available_balance_cents="10000")
        self.map_account(bank)

        self.import_accounts(self.backend)

        self.assertEqual(self.balance_of(bank)[0], 100.0)
        self.assertEqual(self.balance_of(self.suspense)[0], -50.0)
        self.assertEqual(self.entries().state, "posted")

    def test_an_account_in_another_currency_that_matches_gets_no_entry(self):
        bank = self.create_account("101902", currency_id=self.ves.id)
        self.book(bank, 500.0, amount_currency=150_000.0)
        self.tesote.add_account("acc-1", currency="VES", balance_cents="15000000")
        self.map_account(bank)

        self.import_accounts(self.backend)

        self.assertFalse(self.entries())
        self.assertEqual(self.balance_of(bank), (500.0, 150_000.0))

    def test_a_difference_in_another_currency_is_posted_at_odoos_rate(self):
        bank = self.create_account("101903", currency_id=self.ves.id)
        self.book(bank, 500.0, amount_currency=150_000.0)
        self.tesote.add_account("acc-1", currency="VES", balance_cents="18000000")
        self.map_account(bank)

        self.import_accounts(self.backend)

        self.assertEqual(self.balance_of(bank), (600.0, 180_000.0))
        self.assertRecordValues(
            self.entries().line_ids.sorted("balance"),
            [
                {
                    "account_id": self.suspense.id,
                    "balance": -100.0,
                    "currency_id": self.ves.id,
                    "amount_currency": -30_000.0,
                },
                {
                    "account_id": bank.id,
                    "balance": 100.0,
                    "currency_id": self.ves.id,
                    "amount_currency": 30_000.0,
                },
            ],
        )

        self.import_accounts(self.backend)
        self.assertEqual(len(self.entries()), 1, "the second import finds nothing left to post")

    def test_a_decrease_in_another_currency_credits_the_bank(self):
        bank = self.create_account("101904", currency_id=self.ves.id)
        self.book(bank, 500.0, amount_currency=150_000.0)
        self.tesote.add_account("acc-1", currency="VES", balance_cents="12000000")
        self.map_account(bank)

        self.import_accounts(self.backend)

        self.assertEqual(self.balance_of(bank), (400.0, 120_000.0))

    def test_a_difference_worth_less_than_a_cent_of_the_company_currency_is_posted_once(self):
        bank = self.create_account("101905", currency_id=self.ves.id)
        self.book(bank, 500.0, amount_currency=150_000.0)
        self.tesote.add_account("acc-1", currency="VES", balance_cents="15000001")
        self.map_account(bank)

        self.import_accounts(self.backend)
        self.import_accounts(self.backend)

        self.assertEqual(self.balance_of(bank), (500.0, 150_000.01))
        self.assertEqual(len(self.entries()), 1)

    def test_without_a_rate_nothing_is_posted_and_the_log_says_why(self):
        for rates in ([], [(self.today + timedelta(days=5), 300.0)]):
            with self.subTest(rates=rates):
                self.setup_other_currency("VES", rates=rates)
                bank = self.create_account(f"10192{len(rates)}", currency_id=self.ves.id)
                self.tesote.add_account("acc-1", currency="VES", balance_cents="18000000")
                self.map_account(bank)

                log = self.import_accounts(self.backend)

                self.assertFalse(self.entries())
                self.assertEqual(log.status, "warning")
                self.assertIn("no exchange rate for VES", log.details)

    def test_the_company_currency_needs_a_rate_too_once_it_has_any(self):
        bank = self.create_account("101914", currency_id=self.ves.id)
        self.tesote.add_account("acc-1", currency="VES", balance_cents="18000000")
        self.map_account(bank)
        rate = self.env["res.currency.rate"].create(
            {
                "currency_id": self.usd.id,
                "company_id": self.company.id,
                "name": self.today + timedelta(days=5),
                "rate": 2.0,
            }
        )

        log = self.import_accounts(self.backend)

        self.assertFalse(self.entries())
        self.assertIn("no exchange rate for USD", log.details)
        with self.assertRaisesRegex(UserError, "no exchange rate for USD"):
            self.movement(30_000.0, self.ves, 1).create_journal_entry()

        rate.name = self.today
        self.import_accounts(self.backend)

        self.assertEqual(self.balance_of(bank), (1_200.0, 180_000.0))

    def test_an_account_in_another_currency_than_tesotes_gets_no_entry(self):
        bank = self.create_account("101907")
        self.tesote.add_account("acc-1", currency="VES", balance_cents="18000000")
        self.map_account(bank)

        log = self.import_accounts(self.backend)

        self.assertFalse(self.entries())
        self.assertEqual(log.status, "warning")
        self.assertIn("VES", log.details)

    def test_a_shared_account_counts_the_lines_of_its_own_company_only(self):
        other = self.setup_other_company(name="Other company")["company"]
        self.env.user.company_ids |= other
        self.env = self.env(
            context={**self.env.context, "allowed_company_ids": (self.company + other).ids}
        )
        self.backend = self.backend.with_env(self.env)
        bank = self.create_account("101908", account_type="asset_current")
        bank.write(
            {
                "company_ids": [Command.link(other.id)],
                "code_mapping_ids": [
                    Command.create({"company_id": other.id, "code": "101908"}),
                ],
            }
        )
        self.book(bank, 100.0)
        self.book(bank, 7_000.0, company=other)
        self.tesote.add_account("acc-1", balance_cents="10000")
        self.map_account(bank)

        self.import_accounts(self.backend)

        self.assertFalse(self.entries())

        # Pressed by somebody who works in the other company at that moment
        self.backend = self.backend.with_context(allowed_company_ids=other.ids)
        log = self.import_accounts(self.backend)

        self.assertFalse(self.entries(), log.details)
        self.assertEqual(log.status, "success", log.details)

    def test_the_lines_of_a_branch_count_for_whoever_starts_the_import(self):
        branch = self.env["res.company"].create({"name": "Branch", "parent_id": self.company.id})
        self.env.user.company_ids |= branch
        bank = self.create_account("101916")
        self.book(bank, 40.0)
        self.book(bank, 60.0, company=branch)
        self.tesote.add_account("acc-1", balance_cents="10000")
        self.map_account(bank)
        self.backend.account_ids._get_adjustment_journal()

        for companies in (self.company, branch):
            with self.subTest(chosen_company=companies.name):
                self.backend = self.backend.with_context(allowed_company_ids=companies.ids)

                log = self.import_accounts(self.backend)

                self.assertFalse(self.entries(), log.details)
                self.assertEqual(log.status, "success", log.details)

    def test_two_accounts_linked_to_one_odoo_account_get_no_entry(self):
        bank = self.create_account("101917")
        self.tesote.add_account("acc-1", balance_cents="10000")
        self.tesote.add_account("acc-2", balance_cents="5000")
        self.map_account(bank)
        second = self.map_account(bank, tesote_id="acc-2")

        log = self.import_accounts(self.backend)

        self.assertFalse(self.entries() + self.entries("acc-2"))
        self.assertEqual(log.status, "warning")
        self.assertIn("Bank account acc-2", log.details)

        self.tesote.add_account("acc-2", currency="VES", balance_cents="5000")
        log = self.import_accounts(self.backend)
        self.assertEqual(self.balance_of(bank)[0], 100.0, "another currency posts nothing there")
        self.book(bank, -100.0)

        self.tesote.add_account("acc-2", balance_cents="5000")
        second.active = False  # closed: the other one alone is the balance
        self.import_accounts(self.backend)
        self.assertEqual(self.balance_of(bank)[0], 100.0)

    def test_the_entry_has_the_date_of_the_person_who_starts_it(self):
        bank = self.create_account("101918")
        self.tesote.add_account("acc-1", balance_cents="10000")
        self.map_account(bank)
        self.backend = self.backend.with_context(tz="America/Caracas")

        with freeze_time("2026-01-01 01:30:00"):  # still New Year's Eve there
            self.import_accounts(self.backend)

        self.assertEqual(self.entries().date, fields.Date.to_date("2025-12-31"))

    def test_a_currency_without_cents_is_read_in_whole_units(self):
        clp = self.setup_other_currency("CLP", rates=[(self.today, 1000.0)])
        bank = self.create_account("101909", currency_id=clp.id)
        self.tesote.add_account("acc-1", currency="CLP", balance_cents="250000")
        self.map_account(bank)

        self.import_accounts(self.backend)

        self.assertEqual(self.balance_of(bank), (250.0, 250_000.0))

    def test_a_balance_with_three_decimals_keeps_them(self):
        kwd = self.setup_other_currency("KWD", rates=[(self.today, 0.5)])
        bank = self.create_account("101915", currency_id=kwd.id)
        self.tesote.add_account("acc-1", currency="KWD", balance_cents="1501")
        account = self.map_account(bank)
        self.assertEqual(account.balance, 1.501)

        self.tesote.add_account("acc-1", currency="KWD", balance_cents="2503")
        self.import_accounts(self.backend)

        self.assertEqual(account.balance, 2.503)
        self.assertEqual(self.balance_of(bank)[1], 2.503)

    def test_an_entry_odoo_refuses_leaves_nothing_behind_and_the_others_are_posted(self):
        eur = self.setup_other_currency("EUR", rates=[(self.today, 2.0)])
        refused = self.create_account("101910", currency_id=self.ves.id)
        posted = self.create_account("101911", currency_id=eur.id)
        self.suspense.currency_id = eur
        self.tesote.add_account("acc-1", currency="VES", balance_cents="3000000")
        self.tesote.add_account("acc-2", currency="EUR", balance_cents="4000")
        self.map_account(refused)
        self.map_account(posted, tesote_id="acc-2")

        log = self.import_accounts(self.backend)

        self.assertFalse(self.entries("acc-1"))
        self.assertEqual(self.balance_of(posted), (20.0, 40.0))
        self.assertEqual(log.status, "warning")
        self.assertIn("acc-1", log.details)

    # A balance that did not arrive

    def test_a_balance_that_did_not_arrive_posts_nothing(self):
        for number, currency in enumerate((self.env["res.currency"], self.usd)):
            with self.subTest(account_currency=currency.name):
                bank = self.create_account(f"10194{number}", currency_id=currency.id)
                self.book(bank, 80_000.0)
                self.tesote.add_account("acc-1")
                self.map_account(bank)

                log = self.import_accounts(self.backend)

                self.assertEqual(self.balance_of(bank)[0], 80_000.0)
                self.assertFalse(self.entries())
                self.assertEqual(log.status, "warning")
                self.assertIn("no balance", log.details)

    def test_a_balance_that_stops_arriving_is_not_posted_from_the_last_one(self):
        bank = self.create_account("101913")
        self.tesote.add_account("acc-1", balance_cents="10000")
        self.map_account(bank)
        self.import_accounts(self.backend)
        self.book(bank, 25.0)
        self.tesote.add_account("acc-1")

        self.import_accounts(self.backend)

        self.assertEqual(len(self.entries()), 1)
        self.assertFalse(self.backend.account_ids.balance_received)

    def test_a_real_zero_empties_the_account(self):
        for number, zero in enumerate(("0", 0)):
            with self.subTest(zero=zero):
                bank = self.create_account(f"10193{number}")
                self.book(bank, 75.0)
                self.tesote.accounts.clear()
                tesote_id = f"zero-{number}"
                self.tesote.add_account(
                    tesote_id, balance_cents=zero, available_balance_cents="990000"
                )
                self.map_account(bank, tesote_id=tesote_id)

                self.import_accounts(self.backend)

                self.assertEqual(self.balance_of(bank)[0], 0.0)

    def test_the_upgrade_believes_a_stored_balance_only_when_the_payload_had_one(self):
        self.tesote.add_account("never-sent")
        self.tesote.add_account("real-zero", balance_cents="0", available_balance_cents="0")
        self.tesote.add_account("number", balance_cents=0)
        self.tesote.add_account("empty", balance_cents="", available_balance_cents=None)
        self.tesote.add_account("overdrawn", balance_cents="-1250")
        self.import_accounts(self.backend)
        self.env.cr.execute("UPDATE tesote_account SET balance_received = NULL")

        self.run_upgrade_script("18.0.1.1.0", "post-mark_received_balances.py")

        received = self.backend.account_ids.filtered("balance_received")
        self.assertEqual(sorted(received.mapped("tesote_id")), ["number", "overdrawn", "real-zero"])

    # The entry of one movement

    def movement(self, amount, currency, number):
        account = self.backend.account_ids[:1]
        if not account:
            self.tesote.add_account("acc-1", balance_cents="0")
            self.import_accounts(self.backend)
            account = self.backend.account_ids
        return self.env["tesote.transaction"].create(
            {
                "name": f"Movement {number}",
                "tesote_id": f"movement-{number}",
                "account_id": account.id,
                "backend_id": self.backend.id,
                "amount": amount,
                "currency_id": currency.id,
                "transaction_date": self.today,
            }
        )

    def test_the_entry_of_a_movement_in_the_company_currency(self):
        for number, amount in enumerate((120.0, -45.0)):
            move = self.movement(amount, self.usd, number).create_journal_entry()

            bank_line = move.line_ids.filtered(
                lambda line: line.account_id.account_type == "asset_cash"
            )
            self.assertEqual(bank_line.balance, amount)
            self.assertEqual(move.company_id, self.company)

    def test_the_entry_of_a_movement_in_another_currency_is_converted(self):
        move = self.movement(30_000.0, self.ves, 1).create_journal_entry()

        bank_line = move.line_ids.filtered(
            lambda line: line.account_id.account_type == "asset_cash"
        )
        self.assertEqual(bank_line.balance, 100.0)
        self.assertEqual(bank_line.currency_id, self.ves)
        self.assertEqual(bank_line.amount_currency, 30_000.0)

    def test_a_movement_without_a_rate_gets_no_entry(self):
        self.setup_other_currency("VES", rates=[])

        with self.assertRaisesRegex(UserError, "no exchange rate for VES"):
            self.movement(30_000.0, self.ves, 1).create_journal_entry()
