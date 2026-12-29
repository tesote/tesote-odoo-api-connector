# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""
Tell the stored balances that Tesote sent from the ones it did not.

Until this version an account without a balance was stored with 0, like a real 0. Next to the balance
the module keeps the payload it came from (`account_data`), written at the same moment: when the
payload has a number under one of the balance keys, the balance was received. The others wait for the
next import. No stored balance is changed.
"""


def migrate(cr, version):
    cr.execute(
        r"""
        UPDATE tesote_account
           SET balance_received = COALESCE(
               account_data ~ '''(available_)?balance_cents'': ''?-?[0-9]', FALSE
           )
        """
    )
