# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""What the real-Odoo tests share: a stand-in for Tesote's API, and the records to sync into."""

import importlib.util
import json
from pathlib import Path

from odoo import Command, api
from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.tesote_connector.components import transaction_sync
from odoo.addons.tesote_connector.components.adapter import NetworkRetryableError, TesoteAdapter
from odoo.tests import new_test_user


class FakeTesote:
    """Answers the endpoints of Tesote's API v2 that the connector calls, in the shapes they have."""

    def __init__(self):
        self.accounts = {}
        self.events = {}
        self.sync_calls = []
        self.fail_sync_calls = set()
        self.lose_sync_answers = set()
        self.positions = {}
        self.down = False

    def add_account(self, tesote_id, currency="USD", **data):
        """`data` is what the API nests in "data"; a balance is there only when the test gives one."""
        self.accounts[tesote_id] = {
            "id": tesote_id,
            "name": f"Bank account {tesote_id}",
            "data": {
                "masked_account_number": "*****0001",
                "currency": currency,
                "transactions_data_current_as_of": None,
                "balance_data_current_as_of": "2026-01-15T10:30:00-05:00",
                **data,
            },
            "bank": {"name": "Example Bank"},
            "legal_entity": {"id": None, "legal_name": None},
            "tesote_created_at": "2026-01-01T09:15:30-05:00",
            "tesote_updated_at": "2026-01-15T10:30:00-05:00",
        }

    def add_movements(self, tesote_id, count, kind="added", first=0):
        self.events.setdefault(tesote_id, []).extend(
            (kind, self.movement(tesote_id, first + number)) for number in range(count)
        )

    @staticmethod
    def movement(tesote_id, number, amount_cents=100, **values):
        return {
            "transaction_id": f"{tesote_id}-{number}",
            "account_id": tesote_id,
            "amount": amount_cents / 100.0,  # in every currency, also without hundredths
            "iso_currency_code": "USD",
            "date": "2026-01-15",
            "datetime": "2026-01-15T10:30:00-05:00",
            "name": f"Movement {number}",
            "pending": False,
            "category": [],
            **values,
        }

    def request(self, method, endpoint, data=None, params=None, **kwargs):
        if self.down:
            raise NetworkRetryableError("Server error 503")
        if endpoint == "accounts":
            accounts = list(self.accounts.values())
            return {
                "total": len(accounts),
                "accounts": accounts,
                "pagination": {"current_page": 1, "per_page": 100, "total_pages": 1},
            }
        if endpoint == "account_detail":
            return {"account": self.accounts[kwargs["account_id"]]}
        if endpoint == "transactions_sync":
            return self._sync(kwargs["account_id"], data.get("cursor"), data["count"])
        raise AssertionError(f"Unexpected call: {method} {endpoint}")

    def _sync(self, tesote_id, cursor, count):
        self.sync_calls.append((tesote_id, cursor))
        if len(self.sync_calls) in self.fail_sync_calls:
            raise NetworkRetryableError("Server error 502")
        resolved_from = "explicit" if cursor else "beginning"
        if not cursor and tesote_id in self.positions:
            # Without a cursor it goes on after its last answer, whether that was stored or not
            cursor, resolved_from = self.positions[tesote_id], "stored"
        events = self.events.get(tesote_id, [])
        start = int(cursor.removeprefix("cursor-")) if cursor else 0
        page = events[start : start + count]
        self.positions[tesote_id] = f"cursor-{start + len(page)}"
        if len(self.sync_calls) in self.lose_sync_answers:
            raise NetworkRetryableError("Request timeout")
        return {
            **{
                kind: [movement for of_kind, movement in page if of_kind == kind]
                for kind in ("added", "modified", "removed")
            },
            "next_cursor": f"cursor-{start + len(page)}",
            "has_more": start + len(page) < len(events),
            "cursor_used": cursor,
            "cursor_resolved_from": resolved_from,
        }


class TesoteCase:
    """Mixin for an Odoo test case: Tesote's API answered by `self.tesote`, and commits that a test
    can roll back (each cursor the connector opens is a savepoint of the test's transaction)."""

    def setUp(self):
        super().setUp()
        self.tesote = FakeTesote()
        fake = self.tesote
        self.patch(TesoteAdapter, "_request", lambda adapter, *a, **kw: fake.request(*a, **kw))
        if self.registry.test_cr is None:
            self.registry.enter_test_mode(self.cr)
            self.addCleanup(self.registry.leave_test_mode)

    def create_backend(self, **values):
        return self.env["tesote.backend"].create({"api_token": "test-token", **values})

    def pages_take(self, seconds):
        """From now on every page of movements takes that long, by the clock of the sync."""
        clock = {"now": 0}
        answer = self.tesote._sync

        def slow_answer(*args):
            clock["now"] += seconds
            return answer(*args)

        self.patch(self.tesote, "_sync", slow_answer)
        self.patch(transaction_sync, "monotonic", lambda: clock["now"])

    def import_accounts(self, backend):
        """What the "Import Accounts" button does in its thread. Returns the log it wrote."""
        self.env.flush_all()
        backend._import_accounts_background(backend.id)
        self.env.invalidate_all()
        return self.last_log(backend)

    def run_upgrade_script(self, version, name):
        self.env.flush_all()
        script = Path(__file__).parents[2] / "migrations" / version / name
        spec = importlib.util.spec_from_file_location("upgrade_script", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.migrate(self.env.cr, "18.0.1.0.0")
        self.env.invalidate_all()

    def last_log(self, backend):
        return self.env["tesote.sync.log"].search(
            [("backend_id", "=", backend.id)], order="id desc", limit=1
        )

    def on_its_own_cursor(self, record, method, *args, user=None, **kwargs):
        """Call a method that commits, as a request or a scheduled action does."""
        self.env.flush_all()
        with self.registry.cursor() as cr:
            env = api.Environment(cr, user or self.env.uid, {})
            result = getattr(env[record._name].browse(record.ids), method)(*args, **kwargs)
        self.env.invalidate_all()
        return result


class CompaniesCase(TesoteCase, AccountTestInvoicingCommon):
    """`company` has the connection to Tesote, with one account of its own and one for `other`."""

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
