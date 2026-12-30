# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""Who sees the connection to Tesote, and who sees only what it brought."""

from unittest.mock import Mock

from lxml import etree
from odoo import Command
from odoo.addons.tesote_connector.models import tesote_backend
from odoo.api import call_kw
from odoo.exceptions import AccessError, ValidationError
from odoo.service.model import get_public_method
from odoo.tests import TransactionCase, new_test_user, tagged

from .common import TesoteCase


@tagged("post_install", "-at_install")
class TestAccess(TesoteCase, TransactionCase):
    def setUp(self):
        super().setUp()
        self.backend = self.create_backend(webhook_secret="test-secret")
        self.config = self.env["tesote.webhook.config"].create({"backend_id": self.backend.id})
        self.tesote.add_account("acc-1")
        self.tesote.add_movements("acc-1", 1)
        self.import_accounts(self.backend)
        self.on_its_own_cursor(self.backend, "sync_transactions_v2")
        self.others = [
            new_test_user(self.env, "tesote_employee", groups="base.group_user"),
            new_test_user(
                self.env,
                "tesote_biller",
                groups="base.group_user,account.group_account_invoice",
            ),
        ]
        self.manager = new_test_user(
            self.env,
            "tesote_accounting_manager",
            groups="base.group_user,account.group_account_manager",
        )

    def assert_denied(self, message, action):
        with self.subTest(message), self.assertRaises(AccessError):
            action()

    def test_other_users_do_not_reach_the_token_or_the_secrets(self):
        wizard_id = self.config.action_show_secret()["res_id"]
        secrets = [
            (self.backend, "api_token"),
            (self.backend, "webhook_secret"),
            (self.config, "secret_key"),
            (self.env["tesote.webhook.secret.wizard"].browse(wizard_id), "secret_key"),
        ]
        for user in self.others:
            for record, field in secrets:
                Model = self.env[record._name].with_user(user)
                name = f"{user.login} {record._name}.{field}"
                self.assert_denied(f"{name} read", lambda: record.with_user(user).read([field]))
                self.assert_denied(f"{name} search_read", lambda: Model.search_read([], [field]))
                self.assert_denied(
                    f"{name} search", lambda: Model.search_count([(field, "!=", False)])
                )
                self.assert_denied(
                    f"{name} read_group", lambda: Model.read_group([], [field], [field])
                )

    def test_other_users_read_the_rest_of_the_backend(self):
        for user in self.others:
            with self.subTest(user.login):
                values = self.backend.with_user(user).read()[0]
                self.assertEqual(values["name"], self.backend.name)
                self.assertFalse({"api_token", "webhook_secret"} & values.keys())

    def test_other_users_do_not_change_the_connection(self):
        for user in self.others:
            backend = self.backend.with_user(user)
            self.assert_denied("url", lambda: backend.write({"api_url": "https://example.com"}))
            self.assert_denied("token", lambda: backend.write({"api_token": "x"}))
            self.assert_denied(
                "secret", lambda: self.config.with_user(user).regenerate_secret_key()
            )
            self.assert_denied("show", lambda: self.config.with_user(user).action_show_secret())
            self.assert_denied(
                "menu",
                lambda: self.env.ref("tesote_connector.action_tesote_backend_open")
                .with_user(user)
                .run(),
            )

    def test_only_an_accounting_manager_starts_a_sync_or_an_entry(self):
        """Each method checks it by itself, whatever the views show."""
        self.config.enabled = True
        event = self.env["tesote.webhook.event"].create(
            {
                "event_id": "evt-1",
                "event_type": "sync.updates_available",
                "payload": '{"data": {"id": "acc-1"}}',
                "status": "failed",
                "backend_id": self.backend.id,
                "webhook_config_id": self.config.id,
            }
        )
        account = self.backend.account_ids
        thread = Mock()
        self.patch(tesote_backend, "threading", thread)
        self.tesote.sync_calls.clear()
        logs = self.env["tesote.sync.log"].search([])
        methods = [
            (event, "process_webhook"),
            (event, "action_retry"),
            (event, "retry_failed_event"),
            (event, "action_mark_completed"),
            (self.backend, "test_connection"),
            (self.backend, "import_accounts"),
            (self.backend, "import_all_accounts"),
            (self.backend, "sync_all_transactions"),
            (self.backend, "sync_transactions_v2"),
            (self.backend, "import_transactions"),
            (account, "sync_from_tesote"),
            (account, "import_transactions"),
            (account, "sync_balance_to_odoo"),
            (account.transaction_ids, "create_journal_entry"),
            (self.config, "action_test_webhook"),
            (self.config, "action_verify_signature"),
            (self.config, "action_regenerate_secret"),
            (self.config, "action_show_secret"),
        ]
        for user in self.others:
            for record, method in methods:
                Model = self.env[record._name].with_user(user)
                self.assertTrue(get_public_method(Model, method))
                self.assert_denied(
                    f"{user.login} {record._name}.{method}",
                    lambda: call_kw(Model, method, [record.ids], {}),
                )
        self.assertFalse(thread.mock_calls)
        self.assertFalse(self.tesote.sync_calls)
        self.assertEqual(event.status, "failed")
        self.assertEqual(self.env["tesote.sync.log"].search([]), logs)

        self.on_its_own_cursor(event, "action_retry", user=self.manager.id)
        self.assertEqual(event.status, "completed", event.error_message)

    def test_the_scheduled_actions_are_started_only_by_odoo(self):
        triggers = self.env["ir.cron.trigger"].search([])
        for model in ("tesote.webhook.event", "tesote.backend"):
            Model = self.env[model].with_user(self.others[0])
            for method in dir(type(Model)):
                if "schedul" in method or "cron" in method:
                    with self.subTest(f"{model}.{method}"), self.assertRaises(AccessError):
                        call_kw(Model, get_public_method(Model, method).__name__, [], {})
        self.assertEqual(self.env["ir.cron.trigger"].search([]), triggers)

    def test_other_users_do_not_write_the_sync_logs(self):
        log = self.last_log(self.backend)
        for user in self.others:
            Log = self.env["tesote.sync.log"].with_user(user)
            self.assert_denied("change", lambda: Log.browse(log.id).set_success())
            self.assert_denied("create", lambda: Log.create_log(self.backend, "manual_sync"))

    def test_other_users_read_accounts_and_movements_as_before(self):
        for user in self.others:
            with self.subTest(user.login):
                for model in ("tesote.account", "tesote.transaction", "tesote.sync.log"):
                    Model = self.env[model].with_user(user)
                    for view_type in ("list", "form", "search"):
                        Model.get_view(view_type=view_type)
                    fields = {
                        node.get("name")
                        for node in etree.fromstring(Model.get_view(view_type="form")["arch"]).iter(
                            "field"
                        )
                    }
                    specification = {
                        name: {"fields": {"display_name": {}}}
                        if Model._fields[name].type == "many2one"
                        else {}
                        for name in fields
                        if name in Model._fields
                    }
                    rows = Model.web_search_read([], specification)["records"]
                    self.assertEqual(len(rows), self.env[model].search_count([]), model)

    def test_other_users_get_no_button_that_needs_the_connection(self):
        for view_type in ("form", "list"):
            for user, shown in ((self.others[0], False), (self.manager, True)):
                Account = self.env["tesote.account"].with_user(user)
                arch = etree.fromstring(Account.get_view(view_type=view_type)["arch"])
                buttons = arch.xpath("//button[@name='import_transactions']")
                self.assertEqual(bool(buttons), shown, f"{view_type} {user.login}")

    def test_the_settings_menu_is_for_accounting_managers(self):
        menu = self.env.ref("tesote_connector.menu_tesote_backend")
        for name in ("menu_tesote_account", "menu_tesote_transaction", "menu_tesote_sync_log"):
            self.assertIn(
                self.env.ref(f"tesote_connector.{name}").id,
                self.env["ir.ui.menu"].with_user(self.others[0])._visible_menu_ids(),
            )
        for user, shown in ((self.others[0], False), (self.others[1], False), (self.manager, True)):
            visible = self.env["ir.ui.menu"].with_user(user)._visible_menu_ids()
            self.assertEqual(menu.id in visible, shown, user.login)

    def test_an_accounting_manager_manages_the_connection(self):
        backend = self.backend.with_user(self.manager)
        backend.write({"api_token": "new-token", "api_url": "https://example.com"})
        self.assertEqual(backend.read(["api_token"])[0]["api_token"], "new-token")

        backend.write({"auto_sync_enabled": True, "sync_interval_hours": 6})
        cron = self.env.ref("tesote_connector.ir_cron_tesote_sync_transactions")
        self.assertRecordValues(cron, [{"active": True, "interval_number": 6}])

        self.config.with_user(self.manager).secret_key = "from-tesote"
        self.on_its_own_cursor(
            self.backend.account_ids, "import_transactions", user=self.manager.id
        )

    def test_the_connection_of_a_record_is_set_by_the_sync_only(self):
        """The sync also creates the accounts. A person changes the rest."""
        account = self.backend.account_ids.with_user(self.manager)
        other = account.sudo().copy({"tesote_id": "acc-2"})
        values = {"name": "Account", "tesote_id": "acc-3", "backend_id": self.backend.id}
        defaults = {f"default_{name}": value for name, value in values.items()}
        Account = account.browse()
        for name, action in (
            ("create", lambda: Account.create(values)),
            ("create from defaults", lambda: Account.with_context(**defaults).create({})),
            (
                "create from the settings",
                lambda: self.backend.with_user(self.manager).write(
                    {"account_ids": [Command.create(values)]}
                ),
            ),
            ("copy", lambda: account.copy({"tesote_id": "acc-3"})),
            ("id", lambda: account.write({"tesote_id": "acc-3"})),
            ("settings", lambda: account.write({"backend_id": False})),
            ("movement id", lambda: account.transaction_ids.write({"tesote_id": "x"})),
            ("movement account", lambda: account.transaction_ids.write({"account_id": other.id})),
        ):
            self.assert_denied(name, action)
        self.assertFalse(Account.has_access("create"), "Odoo does not offer it either")

        account.write({"name": "Our account", "sync_cursor": False})
        account.transaction_ids.write({"categories": "Rent"})
        self.on_its_own_cursor(account, "import_transactions", user=self.manager.id)
        self.on_its_own_cursor(account, "sync_from_tesote", user=self.manager.id)
        self.assertRecordValues(account, [{"tesote_id": "acc-1", "name": "Bank account acc-1"}])

    def test_an_account_is_kept_once_whatever_the_case_of_its_id(self):
        account = self.backend.account_ids
        self.tesote.accounts.clear()
        self.tesote.add_account("ACC-1", balance_cents="700")

        self.import_accounts(self.backend)
        event = self.env["tesote.webhook.event"].create(
            {
                "event_id": "evt-1",
                "event_type": "accounts.updated",
                "payload": '{"data": {"id": "Acc-1"}}',
                "backend_id": self.backend.id,
            }
        )

        self.assertEqual(self.backend.account_ids, account)
        self.assertEqual(account.balance, 7.0)
        self.assertEqual(event.account_id, account)
        account.active = False
        with self.assertRaisesRegex(ValidationError, "must be unique"):
            account.sudo().copy({"tesote_id": "ACC-1"})
        self.assertTrue(account.sudo().copy({"tesote_id": "acc_1"}), "not a pattern")

    def test_an_accounting_manager_types_the_secret_tesote_shows(self):
        view = (
            self.env["tesote.webhook.config"]
            .with_user(self.manager)
            .get_view(self.env.ref("tesote_connector.tesote_webhook_config_form").id)
        )
        field = etree.fromstring(view["arch"]).xpath("//field[@name='secret_key']")[0]
        self.assertNotIn(field.get("readonly"), ("1", "True"))

    def test_a_user_who_becomes_accounting_manager_sees_the_token(self):
        user = self.others[0]
        user.groups_id = [Command.link(self.env.ref("account.group_account_manager").id)]
        self.assertTrue(self.backend.with_user(user).api_token)
