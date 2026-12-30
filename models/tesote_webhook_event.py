import json
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

# Handle both package and direct imports for testing
try:
    from ..utils.colored_logger import get_logger
except ImportError:
    from utils.colored_logger import get_logger

_logger = get_logger(__name__, category="webhook")

# How long a failed event waits for its next attempt: after the first failure, the second, the rest
RETRY_DELAYS = (timedelta(minutes=5), timedelta(hours=1), timedelta(hours=6))


class TesoteWebhookEvent(models.Model):
    _name = "tesote.webhook.event"
    _description = "Tesote Webhook Event"
    _order = "received_at desc"
    _rec_name = "event_id"

    event_id = fields.Char(
        string="Event ID",
        required=True,
        index=True,
        help="Unique ID from X-Tesote-Webhook-Id header",
    )
    event_type = fields.Char(
        string="Event Type",
        required=True,
        index=True,
        help="Type of webhook event (e.g., sync.updates_available)",
    )
    payload = fields.Text(string="Payload", required=True, help="Complete webhook payload as JSON")
    headers = fields.Text(string="Headers", help="All webhook headers received as JSON")
    signature = fields.Char(string="Signature", help="Webhook signature for verification audit")
    timestamp = fields.Datetime(string="Webhook Timestamp", help="Timestamp from webhook payload")
    received_at = fields.Datetime(
        string="Received At",
        default=fields.Datetime.now,
        required=True,
        help="When Odoo received the webhook",
    )
    processed_at = fields.Datetime(string="Processed At", help="When processing completed")
    processing_started_at = fields.Datetime(
        string="Processing Started At", help="When processing began"
    )
    status = fields.Selection(
        [
            ("pending", "Pending"),
            ("processing", "Processing"),
            ("completed", "Completed"),
            ("failed", "Failed"),
        ],
        string="Status",
        default="pending",
        required=True,
        index=True,
    )
    retry_count = fields.Integer(
        string="Retry Count", default=0, help="Number of processing retry attempts"
    )
    next_retry_at = fields.Datetime(
        string="Next Retry At",
        readonly=True,
        help="When a failed event is tried again. Empty when its attempts are used up",
    )
    error_message = fields.Text(string="Error Message", help="Error details if processing failed")
    sync_job_id = fields.Char(string="Sync Job ID", help="Reference to triggered sync job")
    processing_duration = fields.Float(
        string="Processing Duration (ms)", help="Time taken to process webhook in milliseconds"
    )
    backend_id = fields.Many2one(
        "tesote.backend", string="Backend", required=True, ondelete="cascade"
    )
    account_id = fields.Many2one(
        "tesote.account",
        string="Account",
        compute="_compute_account_id",
        store=True,
        index=True,
        help="The account the event is about, once it is known here",
    )
    company_id = fields.Many2one(
        "res.company",
        string="Company",
        compute="_compute_company_id",
        store=True,
        index=True,
        help="Only this company sees the event, which names its account",
    )
    ip_address = fields.Char(string="IP Address", help="IP address of webhook sender")
    raw_body = fields.Text(string="Raw Body", help="Raw webhook request body for debugging")

    # Additional fields for views
    webhook_config_id = fields.Many2one("tesote.webhook.config", string="Webhook Config")
    signature_valid = fields.Boolean(string="Signature Valid", default=True)
    signature_error = fields.Text(string="Signature Error")
    processing_log = fields.Text(string="Processing Log")

    _sql_constraints = [
        ("event_id_unique", "UNIQUE(event_id)", "Event ID must be unique for idempotency"),
    ]
    _inherit = ["mail.thread"]

    @api.depends("payload", "backend_id")
    def _compute_account_id(self):
        accounts = {}
        for account in (
            self.env["tesote.account"]
            .with_context(active_test=False)
            .search([("backend_id", "in", self.backend_id.ids)])
        ):
            accounts[account.backend_id, account.tesote_id] = account
            accounts.setdefault((account.backend_id, account.tesote_id.lower()), account)
        for event in self:
            payload = event.get_payload_data()
            data = payload.get("data") if isinstance(payload, dict) else None
            data = data if isinstance(data, dict) else {}
            # Of a movement "id" is its own, and no account has it
            tesote_id = str(data.get("account_id") or data.get("id"))
            event.account_id = accounts.get((event.backend_id, tesote_id)) or accounts.get(
                (event.backend_id, tesote_id.lower())
            )

    @api.depends("account_id.company_id", "backend_id")
    def _compute_company_id(self):
        """The company of the account, or else the one it had before, or the settings'."""
        for event in self:
            event.company_id = (
                event.account_id.company_id or event.company_id or event.backend_id.company_id
            )

    def log_webhook_receipt(self, request):
        """Log webhook receipt details from request."""
        self.ensure_one()
        try:
            self.headers = json.dumps(dict(request.httprequest.headers))
            self.raw_body = request.httprequest.data.decode("utf-8")
            self.received_at = fields.Datetime.now()
            if hasattr(request.httprequest, "remote_addr"):
                self.ip_address = request.httprequest.remote_addr
        except Exception as e:
            _logger.warning(f"Error logging webhook receipt: {e}")

    def log_processing_start(self):
        """Log when processing starts."""
        self.ensure_one()
        self.processing_started_at = fields.Datetime.now()
        self.status = "processing"
        _logger.info(f"Processing webhook {self.event_id} type {self.event_type}")

    def log_processing_complete(self):
        """Log when processing completes successfully."""
        self.ensure_one()
        self.processed_at = fields.Datetime.now()
        if self.processing_started_at:
            duration_delta = self.processed_at - self.processing_started_at
            self.processing_duration = duration_delta.total_seconds() * 1000
            _logger.info(f"Completed webhook {self.event_id} in {self.processing_duration:.2f}ms")
        self.status = "completed"
        self.error_message = False
        self.next_retry_at = False

    def log_processing_error(self, error):
        """Log processing error details."""
        self.ensure_one()
        self.error_message = str(error)
        self.status = "failed"
        self.retry_count += 1
        self.next_retry_at = self._get_next_retry_at()
        _logger.error(f"Failed webhook {self.event_id}: {error}", exc_info=True)

    def _get_next_retry_at(self):
        """When to try a failed event again, or False after the attempts of its configuration."""
        if self.retry_count > self.webhook_config_id.retry_max_attempts:
            return False
        delay = RETRY_DELAYS[min(self.retry_count, len(RETRY_DELAYS)) - 1]
        return fields.Datetime.now() + delay

    @api.model
    def _schedule_processing(self):
        """Run the scheduled action that processes the events now, without waiting for its time."""
        cron = self.env.ref(
            "tesote_connector.ir_cron_webhook_process_events", raise_if_not_found=False
        )
        if cron:
            cron.sudo()._trigger()
        else:
            _logger.error("The scheduled action that processes webhook events was deleted")

    @api.model
    def _cron_process_events(self):
        """Process the new events and the failed ones that are due."""
        from ..components.webhook_processor import WebhookProcessor

        WebhookProcessor(self.env).process_pending_events()

    @api.model
    def check_idempotency(self, event_id):
        """Check if the event was already received. Whatever is left to do for it, is scheduled."""
        return bool(self.search([("event_id", "=", event_id)], limit=1))

    @api.model
    def cleanup_old_events(self, days=90):
        """Remove webhook events older than specified days."""
        cutoff_date = fields.Datetime.now() - timedelta(days=days)
        old_events = self.search([("received_at", "<", cutoff_date)])
        count = len(old_events)
        old_events.unlink()
        _logger.info(f"Cleaned up {count} webhook events older than {days} days")
        return count

    def retry_failed_event(self):
        """Retry processing of a failed webhook event."""
        self.ensure_one()
        if self.status != "failed":
            raise UserError(_("Can only retry failed webhook events"))

        self.status = "pending"
        self.error_message = False
        _logger.info(f"Retrying webhook event {self.event_id} (attempt {self.retry_count + 1})")

        return True

    def get_payload_data(self):
        """Parse and return the payload data as dictionary."""
        self.ensure_one()
        try:
            return json.loads(self.payload)
        except (json.JSONDecodeError, TypeError) as e:
            _logger.error(f"Failed to parse webhook payload: {e}")
            return {}

    @api.model
    def get_statistics(self, hours=24):
        """Get webhook statistics for monitoring dashboard."""
        from datetime import timedelta

        cutoff = fields.Datetime.now() - timedelta(hours=hours)

        domain = [("received_at", ">=", cutoff)]
        events = self.search(domain)

        stats = {
            "total_received": len(events),
            "by_status": {},
            "by_type": {},
            "average_duration": 0,
            "failure_rate": 0,
            "signature_failures": 0,
            "retry_attempts": 0,
            "success_rate": 0,
            "queue_depth": 0,
            "syncs_triggered": 0,
            "syncs_completed": 0,
        }

        # Handle both Odoo recordsets and Python lists for testing
        if hasattr(events, "filtered"):
            # Odoo recordset
            for status in ["pending", "processing", "completed", "failed"]:
                stats["by_status"][status] = len(events.filtered(lambda e: e.status == status))

            event_types = events.mapped("event_type")
            for event_type in set(event_types):
                stats["by_type"][event_type] = len(
                    events.filtered(lambda e: e.event_type == event_type)
                )

            completed = events.filtered(lambda e: e.status == "completed" and e.processing_duration)
            if completed:
                stats["average_duration"] = sum(completed.mapped("processing_duration")) / len(
                    completed
                )

            # Count retry attempts
            stats["retry_attempts"] = sum(events.mapped("retry_count"))

            # Sync job metrics
            sync_events = events.filtered(lambda e: e.event_type == "sync.updates_available")
            stats["syncs_triggered"] = len(sync_events.filtered(lambda e: e.sync_job_id))
            stats["syncs_completed"] = len(
                sync_events.filtered(lambda e: e.status == "completed" and e.sync_job_id)
            )
        else:
            # Python list for testing
            for status in ["pending", "processing", "completed", "failed"]:
                stats["by_status"][status] = len([e for e in events if e.status == status])

            event_types = [e.event_type for e in events]
            for event_type in set(event_types):
                stats["by_type"][event_type] = len(
                    [e for e in events if e.event_type == event_type]
                )

            completed = [e for e in events if e.status == "completed" and e.processing_duration]
            if completed:
                stats["average_duration"] = sum([e.processing_duration for e in completed]) / len(
                    completed
                )

            # Count retry attempts
            stats["retry_attempts"] = sum([e.retry_count for e in events])

            # Sync job metrics
            sync_events = [e for e in events if e.event_type == "sync.updates_available"]
            stats["syncs_triggered"] = len([e for e in sync_events if e.sync_job_id])
            stats["syncs_completed"] = len(
                [e for e in sync_events if e.status == "completed" and e.sync_job_id]
            )

        if events:
            stats["failure_rate"] = (stats["by_status"].get("failed", 0) / len(events)) * 100
            stats["success_rate"] = (stats["by_status"].get("completed", 0) / len(events)) * 100

        # Get signature failure count from config
        config = self.env["tesote.webhook.config"].search([], limit=1)
        if config:
            stats["signature_failures"] = config.failed_signature_count

        # Queue depth (pending webhooks)
        stats["queue_depth"] = stats["by_status"].get("pending", 0)

        return stats

    @api.model
    def get_monitoring_metrics(self):
        """
        Get comprehensive monitoring metrics for webhooks.
        Tracks metrics as specified in Phase 4 Task 4.3.
        """
        metrics = {
            "hourly": self.get_statistics(hours=1),
            "daily": self.get_statistics(hours=24),
            "processing_time_by_type": {},
            "retry_success_rate": 0,
        }

        # Calculate average processing time by event type
        events_24h = self.search(
            [
                ("received_at", ">=", fields.Datetime.now() - timedelta(days=1)),
                ("status", "=", "completed"),
                ("processing_duration", ">", 0),
            ]
        )

        # Handle both Odoo recordsets and Python lists for testing
        if hasattr(events_24h, "mapped"):
            # Odoo recordset
            for event_type in set(events_24h.mapped("event_type")):
                type_events = events_24h.filtered(lambda e: e.event_type == event_type)
                if type_events:
                    avg_duration = sum(type_events.mapped("processing_duration")) / len(type_events)
                    metrics["processing_time_by_type"][event_type] = avg_duration
        else:
            # Python list for testing
            event_types = set([e.event_type for e in events_24h])
            for event_type in event_types:
                type_events = [e for e in events_24h if e.event_type == event_type]
                if type_events:
                    avg_duration = sum([e.processing_duration for e in type_events]) / len(
                        type_events
                    )
                    metrics["processing_time_by_type"][event_type] = avg_duration

        # Calculate retry success rate
        retried_events = self.search(
            [
                ("retry_count", ">", 0),
                ("received_at", ">=", fields.Datetime.now() - timedelta(days=7)),
            ]
        )

        if retried_events:
            if hasattr(retried_events, "filtered"):
                # Odoo recordset
                successful_retries = retried_events.filtered(lambda e: e.status == "completed")
            else:
                # Python list for testing
                successful_retries = [e for e in retried_events if e.status == "completed"]

            metrics["retry_success_rate"] = (len(successful_retries) / len(retried_events)) * 100

        return metrics

    def process_webhook(self):
        """Process the webhook event now. Returns whether it succeeded."""
        self.ensure_one()
        self.check_access("write")  # the processing runs as superuser
        from ..components.webhook_processor import WebhookProcessor

        return WebhookProcessor(self.env).process_event(self.id)

    def action_retry(self):
        """Retry processing a failed webhook event."""
        self.ensure_one()
        if self.status != "failed":
            raise UserError(_("Only failed events can be retried"))

        return self.process_webhook()

    def action_view_payload(self):
        """View the webhook payload in a popup."""
        self.ensure_one()

        # Format the payload for display
        try:
            payload_dict = json.loads(self.payload)
            formatted_payload = json.dumps(payload_dict, indent=2)  # noqa: F841
        except Exception:
            formatted_payload = self.payload  # noqa: F841

        return {
            "type": "ir.actions.act_window",
            "name": _("Webhook Payload"),
            "res_model": "tesote.webhook.event",
            "res_id": self.id,
            "view_mode": "form",
            "target": "new",
            "context": {"show_payload": True},
        }

    def action_mark_completed(self):
        """Manually mark an event as completed."""
        self.ensure_one()
        self.status = "completed"
        self.processed_at = fields.Datetime.now()

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Event Marked as Completed"),
                "message": _("The webhook event has been manually marked as completed"),
                "type": "success",
                "sticky": False,
            },
        }

    @api.model
    def cleanup_old_events(self, days=90):
        """Clean up old webhook events older than specified days"""
        cutoff_date = fields.Datetime.now() - timedelta(days=days)
        old_events = self.search(
            [("received_at", "<", cutoff_date), ("status", "in", ["completed", "failed"])]
        )

        if old_events:
            _logger.info("Cleaning up %d old webhook events", len(old_events))
            old_events.unlink()

        return len(old_events)
