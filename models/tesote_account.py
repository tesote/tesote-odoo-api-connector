# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""
Tesote Account Model.
Represents financial accounts synchronized from Tesote API.
"""

from datetime import datetime

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError
from odoo.tools import escape_psql

# Handle both package and direct imports for testing
try:
    from ..components.mapper import balance_from_tesote
    from ..utils.colored_logger import get_logger
except ImportError:
    from components.mapper import balance_from_tesote
    from utils.colored_logger import get_logger

_logger = get_logger(__name__, category="sync")


class TesoteAccount(models.Model):
    """Financial account from Tesote API."""

    _name = "tesote.account"
    _inherit = "tesote.binding"
    _description = "Tesote Account"
    _rec_name = "name"
    _check_company_auto = True

    name = fields.Char(string="Account Name", required=True, help="Display name of the account")

    tesote_id = fields.Char(
        string="Tesote ID",
        required=True,
        readonly=True,
        index=True,
        help="Unique identifier in Tesote system",
    )

    backend_id = fields.Many2one(
        "tesote.backend",
        string="Backend",
        required=True,
        ondelete="cascade",
        help="Tesote backend instance",
    )

    company_id = fields.Many2one(
        "res.company",
        string="Company",
        compute="_compute_company_id",
        store=True,
        readonly=False,
        required=True,
        precompute=True,
        index=True,
        help="Only this company sees the account and its transactions, and its entries are posted "
        "there. A new account starts in the company of the API settings",
    )

    partner_id = fields.Many2one("res.partner", string="Partner", help="Linked partner/customer")

    transaction_count = fields.Integer(
        string="Transaction Count", compute="_compute_transaction_count", store=False
    )

    @api.depends("transaction_ids")
    def _compute_transaction_count(self):
        """Compute transaction count."""
        for account in self:
            account.transaction_count = len(account.transaction_ids)

    bank_name = fields.Char(string="Bank Name", help="Name of the financial institution")

    legal_entity_name = fields.Char(string="Legal Entity", help="Legal entity owning the account")

    account_data = fields.Text(string="Account Data", help="Additional account data in JSON format")

    # With the decimals of the currency, two or not
    balance = fields.Monetary(string="Balance", help="Current account balance")

    balance_received = fields.Boolean(
        string="Balance Received",
        readonly=True,
        help="Whether Tesote sent a balance the last time the account was read. "
        "Without it the balance shown is not one, and no entry is posted from it.",
    )

    currency_id = fields.Many2one("res.currency", string="Currency", help="Account currency")

    tesote_created_at = fields.Datetime(
        string="Created in Tesote", readonly=True, help="Creation date in Tesote system"
    )

    tesote_updated_at = fields.Datetime(
        string="Updated in Tesote", readonly=True, help="Last update date in Tesote system"
    )

    balance_data_current_as_of = fields.Datetime(
        string="Balance As Of",
        readonly=True,
        help="Timestamp when balance data was last updated in Tesote",
    )

    transaction_ids = fields.One2many("tesote.transaction", "account_id", string="Transactions")

    sync_cursor = fields.Char(string="Sync Cursor", help="Cursor for incremental transaction sync")

    page_to_store = fields.Text(
        string="Page To Store",
        readonly=True,
        help="Transactions that Tesote sent and that could not be stored yet",
    )

    sync_date = fields.Datetime(string="Last Sync", help="Last successful transaction sync date")

    active = fields.Boolean(string="Active", default=True)

    # Link to Odoo accounting account
    odoo_account_id = fields.Many2one(
        "account.account",
        string="Odoo Account",
        check_company=True,
        help="Odoo accounting account linked to this Tesote account for journal entries",
        domain="[('account_type', 'in', ['asset_cash', 'liability_credit_card', 'asset_current'])]",
    )

    _sql_constraints = [
        (
            "tesote_id_backend_uniq",
            "UNIQUE(tesote_id, backend_id)",
            "Tesote ID must be unique per backend!",
        ),
    ]

    @api.model_create_multi
    def create(self, vals_list):
        self._check_set_by_the_sync()  # which creates the accounts that Tesote has
        return super().create(vals_list)

    @api.constrains("tesote_id", "backend_id")
    def _check_tesote_id(self):
        """The database compares the letters as they are, and Tesote without regard to their case."""
        for account in self:
            if account._search_tesote_id(account.backend_id, account.tesote_id) - account:
                raise ValidationError(_("Tesote ID must be unique per backend!"))

    @api.model
    def _search_tesote_id(self, backend, tesote_id):
        """The accounts with an ID, archived or not, without regard to the case of its letters."""
        return self.with_context(active_test=False).search(
            [("backend_id", "=", backend.id), ("tesote_id", "=ilike", escape_psql(str(tesote_id)))]
        )

    @api.model
    def _find_by_tesote_id(self, backend, tesote_id):
        """The account with an ID. The one with the same letters, should there be several."""
        accounts = self._search_tesote_id(backend, tesote_id)
        return accounts.filtered(lambda account: account.tesote_id == tesote_id) or accounts[:1]

    @api.depends("backend_id")
    def _compute_company_id(self):
        for account in self:
            account.company_id = account._get_own_company()

    def _get_own_company(self):
        """The company of the settings, or the one whose Odoo account it is linked to."""
        self.ensure_one()
        company = self.backend_id.company_id
        odoo_account = self.odoo_account_id
        if not odoo_account or self._is_account_of(odoo_account, company):
            return company
        owners = odoo_account.company_ids.filtered("active")
        # Of several companies nothing tells which one: the account stays where it is
        return owners if len(owners) == 1 else self.company_id or company

    @api.model
    def _is_account_of(self, odoo_account, company):
        """Whether a company can post on an Odoo account: its own, a shared one or its parent's."""
        return bool(odoo_account.filtered_domain(odoo_account._check_company_domain(company)))

    def sync_from_tesote(self):
        """
        Synchronize account data from Tesote API.

        Fetches latest account information and updates local record.
        """
        self.ensure_one()
        self.check_access("write")

        # For now, just update from API
        from ..components.adapter import TesoteAdapter

        # sudo: the settings may be of another company
        adapter = TesoteAdapter(self.backend_id.sudo())

        # Get account data from API
        account_data = adapter.get_account(self.tesote_id)
        if account_data:
            self.update_from_tesote(account_data)

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Success"),
                "message": _("Account synchronized successfully"),
                "type": "success",
                "sticky": False,
            },
        }

    def import_transactions(self, date_from=None, date_to=None):
        """
        Import transactions for this account.

        Args:
            date_from: Start date for import
            date_to: End date for import
        """
        self.ensure_one()
        self.check_access("write")

        # sudo: the settings may be of another company
        return self.backend_id.sudo().import_transactions(
            account_ids=[self.id], date_from=date_from, date_to=date_to
        )

    def action_view_transactions(self):
        """
        Open view to display account transactions.

        Returns:
            Action dictionary to open transaction list
        """
        self.ensure_one()

        return {
            "name": _("Transactions"),
            "type": "ir.actions.act_window",
            "res_model": "tesote.transaction",
            "view_mode": "list,form",
            "domain": [("account_id", "=", self.id)],
            "context": {
                "default_account_id": self.id,
            },
        }

    def sync_balance_to_odoo(self):
        """
        Sync Tesote account balance to linked Odoo account.

        Creates an adjustment journal entry if there's a difference between
        the Tesote balance and the Odoo account balance.

        Returns:
            account.move record if adjustment was created, False otherwise
        """
        self.ensure_one()
        self.check_access("write")
        # Whatever company the person works in at the moment
        self = self.with_company(self.company_id)

        # Check if account is mapped to Odoo
        if not self.odoo_account_id:
            _logger.debug(f"Account {self.name} not mapped to Odoo account, skipping balance sync")
            return False

        # Check if suspense account is configured
        if not self._get_suspense_account():
            _logger.warning(
                f"Suspense account not configured on backend, skipping balance sync for {self.name}"
            )
            return False

        obstacle = self._balance_entry_obstacle()
        if obstacle:
            _logger.warning(f"No balance entry for {self.name}: {obstacle}")
            return False

        # Two imports at the same time would both find the difference and post it twice. This makes
        # the second one wait for the first, and then fail: Odoo rolls back and tries it again
        self.env.cr.execute(
            "UPDATE tesote_account SET write_date = write_date WHERE id = %s", (self.id,)
        )

        # Both balances and the difference are in the Odoo account's currency
        currency = self._get_odoo_account_currency()
        odoo_balance = self._get_odoo_account_balance()
        tesote_balance = currency.round(self.balance)
        difference = currency.round(tesote_balance - odoo_balance)

        if currency.is_zero(difference):
            _logger.debug(
                f"Account {self.name} balance already matches: "
                f"Tesote={tesote_balance}, Odoo={odoo_balance}"
            )
            return False

        _logger.info(
            f"Creating balance adjustment for {self.name}: "
            f"Tesote={tesote_balance}, Odoo={odoo_balance}, Adjustment={difference}"
        )

        # Create adjustment journal entry
        return self._create_balance_adjustment(difference)

    def _get_suspense_account(self):
        """The counter-account of the balance entries, from settings that may be another company's."""
        return self.sudo().backend_id.suspense_account_id

    def _get_odoo_account_currency(self):
        """The currency the linked Odoo account is kept in: its own, or the company's."""
        return self.odoo_account_id.currency_id or self.company_id.currency_id

    def _balance_entry_obstacle(self):
        """Why no balance entry can be posted for this mapped account, or False when one can."""
        self.ensure_one()

        if not self.balance_received:
            return _("Tesote sent no balance for it. Turn balances in the API on in Tesote")

        if not self._is_account_of(self.odoo_account_id, self.company_id):
            return _("Its Odoo account does not belong to %s", self.company_id.name)

        if not self._is_account_of(self._get_suspense_account(), self.company_id):
            return _(
                "The suspense account of the API settings does not belong to %(company)s. "
                "Add %(company)s to the companies of that Odoo account",
                company=self.company_id.name,
            )

        if self._has_balance_entry_elsewhere():
            return _(
                "It has balance entries in another company, and its balance would count twice. "
                "Reverse them there first"
            )

        currency = self._get_odoo_account_currency()
        if self.currency_id != currency:
            return _(
                "Tesote keeps it in %(tesote)s and the Odoo account is in %(odoo)s",
                tesote=self.currency_id.name or _("an unknown currency"),
                odoo=currency.name,
            )

        # A company that shares the Odoo account has its own lines there. A parent counts its branches'
        others = self.sudo().search(
            [
                "|",
                ("company_id", "child_of", self.company_id.id),
                ("company_id", "parent_of", self.company_id.id),
                ("odoo_account_id", "=", self.odoo_account_id.id),
                ("currency_id", "=", self.currency_id.id),
                ("id", "!=", self.id),
            ]
        )
        if others:
            # The sync log of this company says it, and names no account of another
            names = others.filtered(lambda a: a.company_id == self.company_id).mapped("name")
            if len(names) < len(others):
                names.append(_("an account of another company"))
            return _(
                "The Odoo account is linked to %s too. Link each one to an Odoo account of its own",
                ", ".join(names),
            )

        today = fields.Date.context_today(self)
        return currency._tesote_rate_obstacle(self.company_id, today)

    def _get_balance_entry_ref(self):
        return f"TESOTE-BAL-{self.tesote_id}"

    def _has_balance_entry_elsewhere(self):
        """Whether an entry from before the account changed its company still counts there."""
        # sudo: the person may not see the other company
        return bool(
            self.env["account.move"]
            .sudo()
            .search_count(
                [
                    ("ref", "=", self._get_balance_entry_ref()),
                    ("state", "=", "posted"),
                    ("company_id", "!=", self.company_id.id),
                    (
                        "reversal_move_ids",
                        "not any",
                        [
                            ("state", "=", "posted"),
                            ("reversal_move_ids", "not any", [("state", "=", "posted")]),
                        ],
                    ),
                ],
                limit=1,
            )
        )

    def _get_odoo_account_balance(self):
        """
        Calculate the current balance of the linked Odoo account.

        Adds up the posted lines of this account's company (an Odoo account can be shared by several):
        debit - credit, or the amount in currency when the account has a currency of its own.

        Returns:
            float: The balance in the account's currency
        """
        self.ensure_one()

        if not self.odoo_account_id:
            return 0.0

        company = self.company_id
        currency = self._get_odoo_account_currency()
        domain = [
            ("account_id", "=", self.odoo_account_id.id),
            ("parent_state", "=", "posted"),
            ("company_id", "child_of", company.id),
        ]
        total = "balance:sum"
        if currency != company.currency_id:
            domain.append(("currency_id", "=", currency.id))
            total = "amount_currency:sum"

        # sudo: every line counts, also those of a branch that the person does not see.
        # Not read_group: Odoo leaves the amount in currency out of its answer
        MoveLine = self.env["account.move.line"].sudo()
        [(balance,)] = MoveLine._read_group(domain, aggregates=[total])
        return balance or 0.0

    def _create_balance_adjustment(self, amount):
        """
        Create a journal entry to adjust the Odoo account balance.

        Args:
            amount: The adjustment in the account's currency (positive = increase,
                negative = decrease)

        Returns:
            Created account.move record
        """
        self.ensure_one()

        # Get or create journal for adjustments
        journal = self._get_adjustment_journal()

        # Prepare move values
        company = self.company_id
        today = fields.Date.context_today(self)  # a day later in UTC, in the evening of America
        move_vals = {
            "journal_id": journal.id,
            "date": today,
            "ref": self._get_balance_entry_ref(),
            "narration": _(
                "Balance adjustment for Tesote account %(account)s",
                account=self.name,
            ),
        }

        # Both lines carry the amount in the account's currency and its value in the company's
        currency = self._get_odoo_account_currency()
        balance = currency._tesote_convert(amount, company, today)
        move_vals["line_ids"] = [
            (
                0,
                0,
                {
                    "account_id": account.id,
                    "currency_id": currency.id,
                    "amount_currency": sign * amount,
                    "balance": sign * balance,
                    "name": _("Tesote balance adjustment"),
                },
            )
            for account, sign in (
                (self.odoo_account_id, 1),
                (self._get_suspense_account(), -1),
            )
        ]

        # Create and post the journal entry
        move = self.env["account.move"].with_company(company).create(move_vals)
        move.action_post()

        _logger.info(f"Created balance adjustment journal entry {move.name} for {self.name}")

        return move

    def _get_adjustment_journal(self):
        """
        Get or create journal for balance adjustments.

        Returns:
            account.journal record
        """
        journal = self.env["account.journal"].search(
            [
                ("type", "=", "general"),
                ("company_id", "=", self.company_id.id),
                ("code", "=", "TSADJ"),
            ],
            limit=1,
        )

        if not journal:
            journal = self.env["account.journal"].create(
                {
                    "name": _("Tesote Adjustments"),
                    "code": "TSADJ",
                    "type": "general",
                    "company_id": self.company_id.id,
                }
            )
            _logger.info("Created Tesote Adjustments journal")

        return journal

    @api.model
    def _parse_tesote_datetime(self, date_string):
        """
        Parse Tesote API datetime string to Odoo format.
        Handles ISO format with timezone: 2025-03-05T09:41:36-05:00
        """
        if not date_string:
            return False
        try:
            # Parse ISO format with timezone
            if "T" in date_string:
                # Remove timezone info for Odoo
                if "+" in date_string or date_string[-6] == "-":
                    date_string = date_string[:-6]  # Remove timezone offset
                elif "Z" in date_string:
                    date_string = date_string[:-1]  # Remove Z
                # Convert to Odoo datetime format
                dt = datetime.fromisoformat(date_string)
                return dt.strftime("%Y-%m-%d %H:%M:%S")
            return date_string
        except Exception as e:
            _logger.warning(f"Could not parse date {date_string}: {e}")
            return False

    @api.model
    def create_from_tesote(self, backend, data):
        """
        Create account from Tesote API data.

        Args:
            backend: tesote.backend record
            data: Dictionary with account data from API

        Returns:
            Created tesote.account record
        """
        # DEBUG: Log full API response to diagnose missing balance
        _logger.info(f"Creating account from API data: {data}")
        _logger.info(
            f"Balance fields in response - balance_cents: {data.get('balance_cents')}, "
            f"available_balance_cents: {data.get('available_balance_cents')}"
        )

        vals = {
            "backend_id": backend.id,
            "tesote_id": data["id"],
            "name": data["name"],
            "bank_name": data.get("bank", {}).get("name"),
            "legal_entity_name": data.get("legal_entity", {}).get("name"),
            "account_data": str(data.get("data", {})),
            "tesote_created_at": self._parse_tesote_datetime(data.get("tesote_created_at")),
            "tesote_updated_at": self._parse_tesote_datetime(data.get("tesote_updated_at")),
        }

        # Tesote may leave the balance out: that is not a balance of 0
        nested_data = data.get("data", {})
        balance = balance_from_tesote(data)
        vals["balance_received"] = balance is not None
        if balance is not None:
            vals["balance"] = balance

        # Store balance timestamp if available - check nested data first
        balance_timestamp = nested_data.get("balance_data_current_as_of") or data.get(
            "balance_data_current_as_of"
        )
        if balance_timestamp:
            vals["balance_data_current_as_of"] = self._parse_tesote_datetime(balance_timestamp)

        # Set currency if available - check nested data first
        currency_code = nested_data.get("currency") or data.get("currency")
        if currency_code:
            # Search including inactive currencies
            currency = (
                self.env["res.currency"]
                .with_context(active_test=False)
                .search([("name", "=", currency_code)], limit=1)
            )
            if currency:
                vals["currency_id"] = currency.id
                # Auto-activate currency for invoicing if it's inactive
                if not currency.active:
                    currency.active = True
                    _logger.info(f"Auto-activated currency {currency_code} for invoicing")

        return self.create(vals)

    def update_from_tesote(self, data):
        """
        Update account from Tesote API data.

        Args:
            data: Dictionary with account data from API
        """
        self.ensure_one()

        # DEBUG: Log full API response to diagnose missing balance
        _logger.info(f"Updating account {self.tesote_id} from API data: {data}")
        _logger.info(
            f"Balance fields in response - balance_cents: {data.get('balance_cents')}, "
            f"available_balance_cents: {data.get('available_balance_cents')}"
        )

        vals = {
            "name": data["name"],
            "bank_name": data.get("bank", {}).get("name"),
            "legal_entity_name": data.get("legal_entity", {}).get("name"),
            "account_data": str(data.get("data", {})),
            "tesote_updated_at": self._parse_tesote_datetime(data.get("tesote_updated_at")),
        }

        # Tesote may leave the balance out: that is not a balance of 0
        nested_data = data.get("data", {})
        balance = balance_from_tesote(data)
        vals["balance_received"] = balance is not None
        if balance is not None:
            vals["balance"] = balance

        # Update balance timestamp if available - check nested data first
        balance_timestamp = nested_data.get("balance_data_current_as_of") or data.get(
            "balance_data_current_as_of"
        )
        if balance_timestamp:
            vals["balance_data_current_as_of"] = self._parse_tesote_datetime(balance_timestamp)

        # Update currency if available - check nested data first
        currency_code = nested_data.get("currency") or data.get("currency")
        if currency_code:
            # Search including inactive currencies
            currency = (
                self.env["res.currency"]
                .with_context(active_test=False)
                .search([("name", "=", currency_code)], limit=1)
            )
            if currency:
                vals["currency_id"] = currency.id
                # Auto-activate currency for invoicing if it's inactive
                if not currency.active:
                    currency.active = True
                    _logger.info(f"Auto-activated currency {currency_code} for invoicing")

        self.write(vals)
