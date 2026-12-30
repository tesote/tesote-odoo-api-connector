# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""
Two suites live here. `pytest` runs tests/test_*.py with Odoo mocked. Odoo runs the ones imported
below, in a real database (bin/test-odoo); they cannot load where `odoo` is a mock or is missing.
"""

import sys
from types import ModuleType

if isinstance(sys.modules.get("odoo"), ModuleType):
    from .real_odoo import (
        test_access,
        test_balance_entry,
        test_changing_company,
        test_companies,
        test_transaction_sync,
        test_translations,
        test_two_imports,
        test_webhook_events,
    )
