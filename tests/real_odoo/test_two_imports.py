# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""Two imports at the same time, on two connections to the database as in two processes."""

from unittest.mock import patch

from odoo import SUPERUSER_ID, api
from odoo.modules.registry import Registry
from odoo.service.model import retrying
from odoo.tests import BaseCase, get_db_name, tagged
from odoo.tools import mute_logger


@tagged("post_install", "-at_install")
class TestTwoImports(BaseCase):
    """Really commits, so it removes what it created, and nothing else."""

    def setUp(self):
        super().setUp()
        self.registry = Registry(get_db_name())
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            bank, suspense = env["account.account"].create(
                [
                    {"name": "Bank", "code": "199001", "account_type": "asset_cash"},
                    {"name": "Suspense", "code": "199002", "account_type": "asset_current"},
                ]
            )
            backend = env["tesote.backend"].create(
                {"api_token": "test-token", "suspense_account_id": suspense.id}
            )
            account = env["tesote.account"].create(
                {
                    "name": "Bank account",
                    "tesote_id": "acc-1",
                    "backend_id": backend.id,
                    "balance": 100.0,
                    "balance_received": True,
                    "currency_id": backend.company_id.currency_id.id,
                    "odoo_account_id": bank.id,
                }
            )
            journals = env["account.journal"].search([])
            journal = account._get_adjustment_journal() - journals  # empty when there was one
            self.account_id = account.id
            self.bank_id = bank.id
            created = [(each._name, each.ids) for each in (backend, journal, bank + suspense)]
        # Only now are they in the database: a setUp that fails before leaves nothing to remove
        self.addCleanup(self.remove, created)

    def remove(self, created):
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            entries = self.entries(env)
            entries.button_draft()
            entries.with_context(force_delete=True).unlink()
            for model, ids in created:
                env[model].browse(ids).unlink()

    def entries(self, env):
        """The entries on the bank account that this test created."""
        return env["account.move"].search([("line_ids.account_id", "=", self.bank_id)])

    def test_the_difference_is_posted_once(self):
        with self.registry.cursor() as first_cr, self.registry.cursor() as second_cr:
            first, second = (
                api.Environment(cr, SUPERUSER_ID, {})["tesote.account"].browse(self.account_id)
                for cr in (first_cr, second_cr)
            )
            self.assertFalse(self.entries(second.env), "the second one sees Odoo as it is now")
            self.assertTrue(first.sync_balance_to_odoo())
            first_cr.commit()

            with patch("time.sleep"), mute_logger("odoo.sql_db", "odoo.service.model"):
                retrying(second.sync_balance_to_odoo, second.env)

            self.assertEqual(len(self.entries(second.env)), 1)
