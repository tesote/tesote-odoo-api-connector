# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""
Correct the stored amounts of transactions in currencies whose smallest unit is not a hundredth.

Tesote sends the smallest units divided by 100 in every currency, and until this version the amount
was stored as it came: 250,000 CLP as 2,500. The sync does not read these transactions again. No
journal entry is changed.
"""

from odoo.addons.tesote_connector.components.mapper import SMALLEST_UNITS


def migrate(cr, version):
    for units in set(SMALLEST_UNITS.values()):
        cr.execute(
            """
            UPDATE tesote_transaction
               SET amount = tesote_transaction.amount * 100 / %s
              FROM res_currency
             WHERE res_currency.id = tesote_transaction.currency_id
               AND res_currency.name IN %s
            """,
            (units, tuple(name for name, of in SMALLEST_UNITS.items() if of == units)),
        )
