# Copyright 2024 tesote.com
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl.html)

"""
Tesote Backend Model.
Manages connection configuration and authentication to Tesote API.
"""

import threading
from collections import defaultdict

from odoo import _, api, fields, models
from odoo.exceptions import UserError

# Handle both package and direct imports for testing
try:
    from ..utils.colored_logger import get_logger
except ImportError:
    from utils.colored_logger import get_logger

_logger = get_logger(__name__, category="sync")


class TesoteBackend(models.Model):
    """Backend configuration for Tesote API connection."""

    _name = "tesote.backend"
    _description = "Tesote Backend Configuration"
    _rec_name = "name"
    _check_company_auto = True

    # Pages of one account that one sync reads at most. The next sync continues from there.
    _sync_max_pages = 30

    @api.model
    def _default_name(self):
        """Default name for singleton."""
        return "Tesote API Configuration"

    name = fields.Char(
        string="Name", required=True, default=_default_name, help="Backend instance name"
    )

    api_url = fields.Char(
        string="API URL",
        required=True,
        default="https://staging.tesote.com",
        help="Tesote API base URL",
    )

    api_version = fields.Char(
        string="API Version", required=True, default="v2", help="API version to use (v2.0.0)"
    )

    api_token = fields.Char(
        string="API Token",
        required=True,
        groups="account.group_account_manager",
        help="Bearer token for authentication",
    )

    state = fields.Selection(
        [
            ("draft", "Draft"),
            ("confirmed", "Confirmed"),
            ("active", "Active"),
        ],
        string="State",
        default="draft",
        required=True,
    )

    rate_limit_tier = fields.Selection(
        [
            ("standard", "Standard (200/min)"),
            ("premium", "Premium (500/min)"),
            ("enterprise", "Enterprise (1000/min)"),
        ],
        string="Rate Limit Tier",
        default="standard",
        required=True,
    )

    rate_limit_calls = fields.Integer(
        string="Rate Limit Calls", default=200, required=True, help="Maximum API calls allowed"
    )

    rate_limit_period = fields.Integer(
        string="Rate Limit Period (seconds)",
        default=60,
        required=True,
        help="Rate limit time window in seconds",
    )

    active = fields.Boolean(string="Active", default=True)

    company_id = fields.Many2one(
        "res.company", string="Company", required=True, default=lambda self: self.env.company
    )

    # Suspense account for balance adjustments
    suspense_account_id = fields.Many2one(
        "account.account",
        string="Suspense Account",
        check_company=True,
        help="Account used for balance adjustment entries when syncing Tesote balances to Odoo",
        domain="[('account_type', 'in', ['asset_current', 'liability_current'])]",
    )

    account_ids = fields.One2many("tesote.account", "backend_id", string="Accounts")

    last_sync_date = fields.Datetime(string="Last Synchronization", readonly=True)

    webhook_url = fields.Char(
        string="Webhook URL", help="URL to receive Tesote webhook notifications"
    )

    webhook_secret = fields.Char(
        string="Webhook Secret",
        groups="account.group_account_manager",
        help="HMAC secret for webhook signature verification",
    )

    webhook_config_ids = fields.One2many(
        "tesote.webhook.config",
        "backend_id",
        string="Webhook Configuration",
        groups="account.group_account_manager",
    )

    # Default values as class attribute for testing
    _defaults = {
        "api_version": "v2",
        "api_url": "https://staging.tesote.com",
        "rate_limit_calls": 200,  # v2 standard tier
        "rate_limit_period": 60,
        "active": True,
    }

    @api.model
    def _get_default_api_url(self):
        """Get default API URL."""
        return self._defaults["api_url"]

    # Computed fields
    account_count = fields.Integer(string="Account Count", compute="_compute_counts", store=False)

    transaction_count = fields.Integer(
        string="Transaction Count", compute="_compute_counts", store=False
    )

    sync_state = fields.Char(string="Sync State", compute="_compute_sync_state", store=False)

    last_sync_date = fields.Datetime(
        string="Last Sync Date", compute="_compute_last_sync_date", store=False
    )

    last_account_import_date = fields.Datetime(string="Last Account Import")

    last_transaction_sync_date = fields.Datetime(string="Last Transaction Sync")

    auto_sync_enabled = fields.Boolean(string="Auto Sync Enabled", default=False)

    sync_interval_hours = fields.Integer(string="Sync Interval (hours)", default=24)

    sync_log_ids = fields.One2many("tesote.sync.log", "backend_id", string="Sync Logs")

    sync_log_count = fields.Integer(
        string="Sync Log Count", compute="_compute_sync_log_count", store=False
    )

    @property
    def _module_version(self):
        """Get module version from manifest."""
        try:
            # Try to get version from installed module
            module = (
                self.env["ir.module.module"]
                .sudo()
                .search([("name", "=", "tesote_odoo_api_connector")], limit=1)
            )
            if module and module.latest_version:
                return module.latest_version
        except Exception:
            pass
        # Fallback to hardcoded version
        return "18.0.1.2.0"

    @api.model_create_multi
    def create(self, vals_list):
        """Override create to ensure only one backend exists (batch-compatible)."""
        existing = self.sudo().search([("id", "!=", 0)], limit=1)
        if existing:
            raise UserError(
                _(
                    "Only one Tesote Backend configuration is allowed. Please edit the existing configuration."
                )
            )
        return super(TesoteBackend, self).create(vals_list)

    @api.constrains("active")
    def _check_single_backend(self):
        """Ensure only one backend configuration exists."""
        if self.sudo().search_count([("id", "!=", 0)]) > 1:
            raise UserError(_("Only one Tesote Backend configuration is allowed."))

    def write(self, vals):
        """Override write to handle auto sync settings, and the company of the accounts."""
        followers = self.env["tesote.account"]
        if "company_id" in vals:
            # The accounts that nobody moved to another company go along with the settings
            followers = (
                self.sudo()
                .with_context(active_test=False)
                .account_ids.filtered(lambda a: a.company_id == a.backend_id.company_id)
            )
        result = super(TesoteBackend, self).write(vals)
        for account in followers:
            company = account._get_own_company()
            if account.company_id != company:
                account.company_id = company

        # Update cron job when auto sync settings change
        if "auto_sync_enabled" in vals or "sync_interval_hours" in vals:
            self._update_cron_job()

        return result

    def _update_cron_job(self):
        """Update the cron job based on auto sync settings."""
        # Only system administrators may write scheduled actions; this one follows these settings
        cron_sync = self._transaction_sync_cron()

        if cron_sync:
            if self.auto_sync_enabled and self.active:
                # Enable cron and set interval
                cron_sync.active = True
                cron_sync.interval_number = self.sync_interval_hours or 24
                cron_sync.interval_type = "hours"
                _logger.info(f"Enabled auto sync every {self.sync_interval_hours} hours")
            else:
                # Disable cron
                cron_sync.active = False
                _logger.info("Disabled auto sync")

    @api.model
    def _transaction_sync_cron(self):
        cron = self.env.ref(
            "tesote_connector.ir_cron_tesote_sync_transactions", raise_if_not_found=False
        )
        return cron and cron.sudo()

    @api.model
    def action_open_configuration(self):
        """Open the singleton configuration or create if it doesn't exist."""
        backend = self.search([], limit=1)
        if not backend:
            self._check_not_of_another_company()
            # Create default configuration
            backend = self.create(
                {
                    "name": "Tesote API Configuration",
                    "api_url": "https://equipo.tesote.com",
                    "api_version": "v2",
                    "api_token": "",  # User needs to set this
                    "state": "draft",
                    "rate_limit_tier": "standard",
                    "rate_limit_calls": 200,
                    "rate_limit_period": 60,
                }
            )

        # Return action to open the form view
        return {
            "type": "ir.actions.act_window",
            "name": _("Tesote Configuration"),
            "res_model": "tesote.backend",
            "res_id": backend.id,
            "view_mode": "form",
            "view_id": self.env.ref("tesote_connector.view_tesote_backend_form").id,
            "target": "current",
        }

    @api.model
    def _check_not_of_another_company(self):
        """There is one connection for the whole Odoo, and only its company sees it."""
        if self.sudo().search_count([], limit=1):
            raise UserError(
                _(
                    "The connection to Tesote belongs to another company. Select all your "
                    "companies in the company selector and open it again. If that does not show "
                    "it, ask the accounting manager of that company."
                )
            )

    @api.depends("account_ids")
    def _compute_counts(self):
        """Compute account and transaction counts."""
        for backend in self:
            backend.account_count = len(backend.account_ids)
            backend.transaction_count = self.env["tesote.transaction"].search_count(
                [("backend_id", "=", backend.id)]
            )

    def _compute_sync_state(self):
        """Compute sync state."""
        for backend in self:
            if backend.state == "active":
                backend.sync_state = "Ready"
            else:
                backend.sync_state = "Not configured"

    def _compute_last_sync_date(self):
        """Compute last sync date."""
        for backend in self:
            dates = [
                d
                for d in [backend.last_account_import_date, backend.last_transaction_sync_date]
                if d
            ]
            backend.last_sync_date = max(dates) if dates else False

    @api.depends("sync_log_ids")
    def _compute_sync_log_count(self):
        """Compute sync log count."""
        for backend in self:
            backend.sync_log_count = len(backend.sync_log_ids)

    def test_connection(self):
        """
        Test connection to Tesote API.

        Returns:
            Notification action if successful

        Raises:
            UserError: If connection fails
        """
        self.ensure_one()
        self.check_access("write")

        # Create sync log
        SyncLog = self.env["tesote.sync.log"]
        log = SyncLog.create_log(self, "test_connection")

        try:
            from ..components.adapter import TesoteAdapter

            # Create adapter instance
            adapter = TesoteAdapter(self)

            # Test API status
            result = adapter.get_status()

            if result.get("status") == "ok":
                # Also test whoami to verify token
                client_info = adapter.get_whoami()

                _logger.info(f"Whoami response: {client_info}")

                # Try different possible field names from the API
                client_name = (
                    client_info.get("name")
                    or client_info.get("client_name")
                    or client_info.get("workspace_name")
                    or client_info.get("client", {}).get("name")
                    or client_info.get("workspace", {}).get("name")
                    or "Connected"
                )

                environment = (
                    client_info.get("environment")
                    or client_info.get("env")
                    or client_info.get("stage")
                    or "Production"
                )

                message = _("Connection successful!\nClient: %s\nEnvironment: %s") % (
                    client_name,
                    environment,
                )

                # Update state to confirmed if in draft
                if self.state == "draft":
                    self.state = "confirmed"

                # Mark log as successful
                log.set_success(
                    api_calls=2,  # status + whoami
                    details=f"Connected to {client_name} - {environment}",
                )

                # Show success notification
                return {
                    "type": "ir.actions.client",
                    "tag": "display_notification",
                    "params": {
                        "title": _("Success"),
                        "message": message,
                        "type": "success",
                        "sticky": False,
                    },
                }
            else:
                raise UserError(_("API is not available"))

        except Exception as e:
            _logger.error(f"Connection test failed: {str(e)}")
            log.set_error(str(e))
            raise UserError(_("Connection failed: %s") % str(e))

    def action_view_accounts(self):
        """Open accounts view."""
        self.ensure_one()
        return {
            "name": _("Tesote Accounts"),
            "type": "ir.actions.act_window",
            "res_model": "tesote.account",
            "view_mode": "list,form",
            "domain": [("backend_id", "=", self.id)],
            "context": {"default_backend_id": self.id},
        }

    def action_view_transactions(self):
        """Open transactions view."""
        self.ensure_one()
        return {
            "name": _("Tesote Transactions"),
            "type": "ir.actions.act_window",
            "res_model": "tesote.transaction",
            "view_mode": "list,form,pivot,graph",
            "domain": [("backend_id", "=", self.id)],
            "context": {"default_backend_id": self.id},
        }

    def action_view_sync_logs(self):
        """Open sync logs view."""
        self.ensure_one()
        return {
            "name": _("Sync Logs"),
            "type": "ir.actions.act_window",
            "res_model": "tesote.sync.log",
            "view_mode": "list,form",
            "domain": [("backend_id", "=", self.id)],
            "context": {"default_backend_id": self.id},
        }

    def import_accounts(self):
        """Import accounts from Tesote - runs in background."""
        self.ensure_one()
        self.check_access("write")

        # Start background import
        threading.Thread(
            target=self._import_accounts_background, args=(self.id,), daemon=True
        ).start()

        # Return immediate notification
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Import Started"),
                "message": _(
                    "Account import has been started in the background. Check the sync logs for progress."
                ),
                "type": "info",
                "sticky": False,
            },
        }

    def _import_accounts_background(self, backend_id):
        """Background worker for account import."""
        with self.env.registry.cursor() as new_cr:
            # Create new environment with new cursor. As superuser: the accounts of every company
            new_env = api.Environment(new_cr, self.env.uid, self.env.context, su=True)
            backend = new_env["tesote.backend"].browse(backend_id)

            # Create sync log
            SyncLog = new_env["tesote.sync.log"]
            log = SyncLog.create_log(
                backend,
                "import_accounts",
                is_background=True,
                details="Background import of all accounts",
            )
            new_cr.commit()

            try:
                from odoo.service.model import retrying

                try:
                    from ..components.adapter import TesoteAdapter
                    from ..components.importer import TesoteAccountBatchImporter
                except ImportError:
                    from components.adapter import TesoteAdapter
                    from components.importer import TesoteAccountBatchImporter

                # Create adapter and importer
                adapter = TesoteAdapter(backend)
                importer = TesoteAccountBatchImporter(new_env, backend.id)

                # Update log progress
                log.update_progress(details="Starting account import from Tesote API", api_calls=0)

                # Import accounts
                count = importer.run(adapter)

                # Update last import date
                backend.last_account_import_date = fields.Datetime.now()

                new_cr.commit()

                # Sync balances for mapped accounts (if suspense account configured)
                balance_adjustments = defaultdict(int)
                without_entry = defaultdict(list)
                if backend.suspense_account_id:
                    mapped_accounts = backend.account_ids.filtered(lambda a: a.odoo_account_id)
                    for account in mapped_accounts:
                        # Whatever company the person works in at the moment
                        company = account.company_id
                        account = account.with_company(company)
                        obstacle = account._balance_entry_obstacle()
                        if obstacle:
                            without_entry[company].append(f"{account.name}: {obstacle}")
                            continue
                        try:
                            # Commits each entry, and tries again what another import disturbed
                            if retrying(account.sync_balance_to_odoo, account.env):
                                balance_adjustments[company] += 1
                        except Exception as e:
                            new_cr.rollback()
                            _logger.warning(f"Balance sync failed for {account.name}: {e}")
                            without_entry[company].append(f"{account.name}: {e}")

                # A log names accounts, so each other company with something to read gets its own
                others = {*balance_adjustments, *without_entry} - {log.company_id}
                details = [new_env._("%s accounts imported", count)]
                result = {"records_added": count, "api_calls": 1}
                for company in (log.company_id, *others):
                    company_log = log
                    if company in others:
                        company_log, details, result = log._create_for_company(company), [], {}
                    if balance_adjustments[company]:
                        details.append(
                            new_env._("%s balance entries posted", balance_adjustments[company])
                        )
                    if without_entry[company]:
                        details.append(new_env._("No balance entry was posted for:"))
                        details += without_entry[company]
                        company_log.set_warning("\n".join(details), **result)
                    else:
                        company_log.set_success(details="\n".join(details), **result)

                _logger.info(
                    f"Background account import completed: {count} accounts imported, "
                    f"{sum(balance_adjustments.values())} balance adjustments"
                )

                # Commit the transaction
                new_cr.commit()

            except Exception as e:
                _logger.error(f"Background account import failed: {str(e)}")
                new_cr.rollback()
                log.set_error(str(e))
                new_cr.commit()

    def sync_all_transactions(self):
        """Sync transactions for all accounts - runs in background."""
        self.ensure_one()
        self.check_access("write")

        if not self.sudo().account_ids:
            raise UserError(_("No accounts to sync. Please import accounts first."))

        # Start background sync
        threading.Thread(
            target=self._sync_transactions_background, args=(self.id,), daemon=True
        ).start()

        # Return immediate notification
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Sync Started"),
                "message": _(
                    "Transaction sync has been started in the background. Check the sync logs for progress."
                ),
                "type": "info",
                "sticky": False,
            },
        }

    def _sync_transactions_background(self, backend_id):
        """Background worker for transaction sync."""
        with self.env.registry.cursor() as new_cr:
            # Create new environment with new cursor. As superuser: the accounts of every company
            new_env = api.Environment(new_cr, self.env.uid, self.env.context, su=True)
            backend = new_env["tesote.backend"].browse(backend_id)

            # Create sync log
            log = new_env["tesote.sync.log"].create_log(
                backend,
                "sync_transactions",
                is_background=True,
                details="Background sync of all accounts",
            )
            new_cr.commit()

            try:
                backend._sync_accounts(backend.account_ids, log)
                new_cr.commit()

            except Exception as e:
                new_cr.rollback()
                log.set_error(str(e))
                new_cr.commit()
                _logger.error(f"Background sync failed: {str(e)}")
                raise

    def _scheduled_full_sync_background(self, backend_id):
        """Background worker for scheduled full sync (accounts + transactions)."""
        with self.env.registry.cursor() as new_cr:
            # Create new environment with new cursor. As superuser: the accounts of every company
            new_env = api.Environment(new_cr, self.env.uid, self.env.context, su=True)
            backend = new_env["tesote.backend"].browse(backend_id)

            # Create sync log for the full operation
            log = new_env["tesote.sync.log"].create_log(
                backend,
                "scheduled_sync",
                is_background=True,
                details="Scheduled full sync: accounts + transactions",
            )
            new_cr.commit()

            try:
                # Step 1: Import accounts
                log.update_progress(details="Importing accounts...")

                from ..components.adapter import TesoteAdapter
                from ..components.importer import TesoteAccountBatchImporter

                importer = TesoteAccountBatchImporter(new_env, backend.id)
                accounts_count = importer.run(TesoteAdapter(backend))
                backend.last_account_import_date = fields.Datetime.now()

                _logger.info(f"Scheduled sync: imported {accounts_count} accounts")

                # Step 2: Sync transactions for all accounts
                backend._sync_accounts(backend.account_ids, log, accounts_imported=accounts_count)
                new_cr.commit()

            except Exception as e:
                new_cr.rollback()
                log.set_error(str(e))
                new_cr.commit()
                _logger.error(f"Scheduled full sync failed for {backend.name}: {str(e)}")
                raise

    def _sync_accounts(self, accounts, log, accounts_imported=0, deadline=None):
        """
        Sync the transactions of some accounts and write how it went in the log.

        A log names accounts, so those of another company than the log's get a log of their own.
        Commits after every page (see TransactionSync).

        Args:
            accounts: tesote.account records
            log: tesote.sync.log record of this run
            accounts_imported: Accounts that the same run imported before
            deadline: Deadline of the run, if Odoo limits its time

        Returns:
            The TransactionSync of each company
        """
        by_company = accounts.grouped("company_id")
        syncs = [
            self._sync_accounts_of_log(
                by_company.pop(log.company_id, accounts.browse()), log, accounts_imported, deadline
            )
        ]
        for company, company_accounts in by_company.items():
            company_log = log._create_for_company(company)
            syncs.append(
                self._sync_accounts_of_log(company_accounts, company_log, deadline=deadline)
            )
        return syncs

    def _sync_accounts_of_log(self, accounts, log, accounts_imported=0, deadline=None):
        """Sync the accounts of the log's company (see _sync_accounts)."""
        from ..components.adapter import TesoteAdapter
        from ..components.transaction_sync import TransactionSync

        sync = TransactionSync(self, TesoteAdapter(self), log, deadline).run(accounts)

        self.last_transaction_sync_date = fields.Datetime.now()

        details = [
            _(
                "%(accounts)d accounts synced: %(added)d transactions added, "
                "%(modified)d modified, %(removed)d removed",
                accounts=len(accounts),
                added=sync.added,
                modified=sync.modified,
                removed=sync.removed,
            )
        ]
        if accounts_imported:
            details.insert(0, _("%s accounts imported", accounts_imported))
        result = {
            "records_added": accounts_imported + sync.added,
            "records_modified": sync.modified,
            "records_removed": sync.removed,
            "api_calls": sync.api_calls + bool(accounts_imported),
        }
        if sync.remarks:
            details += [_("Not complete:"), *sync.remarks]
            log.set_warning("\n".join(details), **result)
        else:
            log.set_success(details="\n".join(details), **result)

        if sync.unfinished:
            cron = self._transaction_sync_cron()
            if cron:
                cron._trigger()  # does nothing while the automatic sync is off

        return sync

    def import_all_accounts(self):
        """
        Import all accounts from Tesote API.

        This method fetches all accounts and creates/updates them.
        """
        self.ensure_one()

        # This method was for OCA Component framework
        # Simply call import_accounts instead
        return self.import_accounts()

        self.last_sync_date = fields.Datetime.now()

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Success"),
                "message": _("Accounts imported successfully"),
                "type": "success",
                "sticky": False,
            },
        }

    def sync_transactions_v2(self, account_ids=None):
        """
        Sync transactions using v2 Client to Tesote Sync endpoint.

        Uses cursor-based synchronization for efficient updates.

        Args:
            account_ids: List of tesote.account IDs to sync
        """
        self.ensure_one()
        self.check_access("write")

        from ..components.transaction_sync import Deadline

        accounts = self.env["tesote.account"].browse(account_ids or self.account_ids.ids)
        log = self.env["tesote.sync.log"].create_log(
            self, "manual_sync", account_id=accounts.id if len(accounts) == 1 else False
        )

        syncs = self._sync_accounts(accounts, log, deadline=Deadline())
        self.env.cr.commit()  # the log stays when the failures are raised

        failures = [failure for sync in syncs for failure in sync.failures]
        if failures:
            raise UserError("\n".join(failures))

        remarks = [remark for sync in syncs for remark in sync.remarks]
        message = _(
            "Transactions synced: %(added)d added, %(modified)d modified, %(removed)d removed",
            added=sum(sync.added for sync in syncs),
            modified=sum(sync.modified for sync in syncs),
            removed=sum(sync.removed for sync in syncs),
        )
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Sync Incomplete") if remarks else _("Sync Complete"),
                "message": "\n".join([message, *remarks]),
                "type": "warning" if remarks else "success",
                "sticky": bool(remarks),
            },
        }

    def _process_sync_results(self, account, sync_result):
        """
        Process sync results from v2 API.

        Args:
            account: tesote.account record
            sync_result: Sync response from API
        """
        TesoteTransaction = self.env["tesote.transaction"]

        # Process removed transactions first
        for removed in sync_result.get("removed", []):
            transaction = TesoteTransaction.search(
                [("tesote_id", "=", removed["transaction_id"]), ("account_id", "=", account.id)]
            )
            if transaction:
                transaction.unlink()

        # Store the others. Tesote delivers at least once, and names a transaction that was created
        # and changed since the last cursor only under "modified": either list may hold a new one.
        for data in [*sync_result.get("modified", []), *sync_result.get("added", [])]:
            transaction = TesoteTransaction.search(
                [("tesote_id", "=", data["transaction_id"]), ("account_id", "=", account.id)]
            )
            if transaction:
                transaction.update_from_sync_data(data)
            else:
                TesoteTransaction.create_from_sync_data(account, data)

    def import_transactions(self, account_ids=None, date_from=None, date_to=None):
        """
        Import transactions for specified accounts (legacy v1 method).

        Prefer sync_transactions_v2 for v2 API.

        Args:
            account_ids: List of tesote.account IDs
            date_from: Start date for transaction import
            date_to: End date for transaction import
        """
        # Use v2 sync instead
        return self.sync_transactions_v2(account_ids)

    @api.model
    def _scheduler_import_accounts(self):
        """Scheduled job to import accounts."""
        # sudo: whatever companies the user of the scheduled action has
        backends = self.sudo().search([("active", "=", True), ("auto_sync_enabled", "=", True)])
        for backend in backends:
            try:
                backend.import_accounts()
            except Exception as e:
                _logger.error(f"Failed to import accounts for backend {backend.name}: {str(e)}")

    @api.model
    def _scheduler_sync_transactions(self):
        """Scheduled job to sync all data (accounts + transactions)."""
        # sudo: whatever companies the user of the scheduled action has
        backends = self.sudo().search([("active", "=", True), ("auto_sync_enabled", "=", True)])
        for backend in backends:
            try:
                # Start full sync in background (accounts first, then transactions)
                threading.Thread(
                    target=backend._scheduled_full_sync_background, args=(backend.id,), daemon=True
                ).start()
                _logger.info(f"Started scheduled full sync for backend {backend.name}")
            except Exception as e:
                _logger.error(
                    f"Failed to start scheduled sync for backend {backend.name}: {str(e)}"
                )

    @api.model
    def _scheduler_import_transactions(self):
        """Legacy scheduled job - use _scheduler_sync_transactions instead."""
        return self._scheduler_sync_transactions()

    def action_activate_currencies(self):
        """
        Activate all currencies used by Tesote accounts.

        This ensures all currencies from synced accounts are available
        for use in invoicing and other accounting operations.
        """
        self.ensure_one()
        return self.env["res.currency"].activate_tesote_currencies()

    def action_view_tesote_currencies(self):
        """
        Open a view showing currencies used by Tesote accounts.

        Shows both active and inactive currencies with their status.
        """
        self.ensure_one()

        # Get currencies used by Tesote accounts
        tesote_currency_ids = self.account_ids.mapped("currency_id").ids

        if not tesote_currency_ids:
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "title": _("No Currencies"),
                    "message": _("No currencies found in Tesote accounts. Import accounts first."),
                    "type": "warning",
                    "sticky": False,
                },
            }

        return {
            "name": _("Tesote Account Currencies"),
            "type": "ir.actions.act_window",
            "res_model": "res.currency",
            "view_mode": "list,form",
            "domain": [("id", "in", tesote_currency_ids)],
            "context": {"active_test": False},  # Show inactive currencies too
        }

    def get_currency_status(self):
        """
        Get currency activation status for display in UI.

        Returns:
            dict: Summary of active/inactive currencies
        """
        self.ensure_one()
        return self.env["res.currency"].get_tesote_currency_summary()
