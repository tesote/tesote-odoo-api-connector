# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""The Spanish texts, where Odoo shows them: it skips an entry of the catalogue in another format."""

from odoo.tests import TransactionCase, tagged
from odoo.tools.misc import file_open
from odoo.tools.translate import TranslationFileReader, code_translations

from .common import TesoteCase

SPANISH = "es_419"


@tagged("post_install", "-at_install")
class TestTranslations(TesoteCase, TransactionCase):
    def setUp(self):
        super().setUp()
        self.env["res.lang"]._activate_lang(SPANISH)
        self.env["ir.module.module"].search(
            [("name", "=", "tesote_connector")]
        )._update_translations([SPANISH])
        self.backend = self.create_backend().with_context(lang=SPANISH)

    def catalogue(self):
        with file_open("tesote_connector/i18n/es.po", "rb") as file:
            return list(TranslationFileReader(file, fileformat="po"))

    def test_every_text_of_the_code_is_found(self):
        found = code_translations.get_python_translations("tesote_connector", SPANISH)
        for row in self.catalogue():
            if row["type"] == "code":
                self.assertIn(row["src"], found)

    def test_every_text_of_a_view_is_declared_as_one(self):
        for row in self.catalogue():
            if row["name"] == "ir.ui.view,arch_db":
                self.assertEqual(row["type"], "model_terms", row["src"])

    def test_the_webhook_settings(self):
        config = self.env["tesote.webhook.config"].with_context(lang=SPANISH)
        view = config.get_view(self.env.ref("tesote_connector.tesote_webhook_config_form").id)
        self.assertIn("Pega aquí la clave secreta que Tesote muestra", view["arch"])
        field = config.fields_get(["secret_key"])["secret_key"]
        self.assertIn("Pega aquí la que Tesote muestra", field["help"])

        wizard = self.env["tesote.webhook.secret.wizard"].with_context(lang=SPANISH)
        self.assertIn("Copia la <strong>URL", wizard.default_get(["instructions"])["instructions"])
        help_text = wizard.fields_get(["secret_key"])["secret_key"]["help"]
        self.assertEqual(help_text, "Debe ser la que Tesote muestra para el webhook")

    def test_what_a_sync_log_says(self):
        self.tesote.add_account("acc-1")
        self.tesote.add_movements("acc-1", 1)
        self.import_accounts(self.backend)
        self.backend.suspense_account_id = self.env["account.account"].create(
            {"name": "Suspense", "code": "190001", "account_type": "asset_current"}
        )
        self.backend.account_ids.odoo_account_id = self.env["account.account"].create(
            {"name": "Bank", "code": "101901", "account_type": "asset_cash"}
        )

        log = self.import_accounts(self.backend)
        self.assertEqual(
            log.details,
            "1 cuentas importadas\nNo se publicó ningún asiento de saldo para:\n"
            "Bank account acc-1: Tesote no envió su saldo. Activa en Tesote los saldos en la API",
        )

        self.patch(type(self.backend), "_sync_max_pages", 0)
        self.env.flush_all()
        self.backend._sync_transactions_background(self.backend.id)
        self.env.invalidate_all()
        self.assertEqual(
            self.last_log(self.backend).details,
            "1 cuentas sincronizadas: 0 transacciones agregadas, 0 modificadas, 0 eliminadas\n"
            "Incompleto:\nBank account acc-1: quedan más transacciones, "
            "la próxima sincronización continúa desde aquí",
        )
