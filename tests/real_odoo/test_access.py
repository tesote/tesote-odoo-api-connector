# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""Who sees the connection to Tesote, and who sees only what it brought."""

from lxml import etree
from odoo import Command
from odoo.exceptions import AccessError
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
