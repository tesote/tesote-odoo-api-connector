import json
import time
from datetime import datetime, timezone

from odoo import http
from odoo.http import request
from werkzeug.exceptions import HTTPException, abort
from werkzeug.wrappers import Response

# Handle both package and direct imports for testing
try:
    from ..services import AuthenticationService
    from ..utils.colored_logger import get_logger
except ImportError:
    from services import AuthenticationService
    from utils.colored_logger import get_logger

_logger = get_logger(__name__, category="webhook")


def _refuse(status, message):
    """
    Answer with an HTTP error.

    What a JSON route returns or raises is always answered with a 200, and Tesote counts that as
    delivered: only an HTTP error is sent again and shown to the people who can fix it.
    """
    abort(Response(message, status=status))


class TesoteWebhookController(http.Controller):
    """Controller to handle incoming webhooks from tesote.com."""

    @http.route("/tesote/webhook", type="json", auth="public", methods=["POST"], csrf=False)
    def webhook_endpoint(self, **kwargs):
        """
        Main webhook endpoint for receiving tesote.com webhooks.

        Response time requirement: < 5 seconds
        Returns: HTTP 200 on success, appropriate error code on failure
        """
        start_time = datetime.now()

        try:
            # Get the singleton backend
            backend = request.env["tesote.backend"].sudo().search([], limit=1)
            if not backend:
                _logger.error("No Tesote backend configured")
                _refuse(503, "No backend configured")

            # Get webhook configuration for the singleton backend
            webhook_config = (
                request.env["tesote.webhook.config"]
                .sudo()
                .search([("backend_id", "=", backend.id), ("enabled", "=", True)], limit=1)
            )

            if not webhook_config:
                _logger.warning("Webhook received but webhook configuration is not enabled")
                _refuse(503, "Webhook not configured")

            # Extract webhook headers
            headers = request.httprequest.headers
            event_id = headers.get("X-Tesote-Webhook-Id")
            event_type = headers.get("X-Tesote-Webhook-Event")
            signature = headers.get("X-Tesote-Webhook-Signature")
            timestamp = headers.get("X-Tesote-Webhook-Timestamp")

            if not all([event_id, event_type, signature, timestamp]):
                _logger.error("Missing required webhook headers")
                _refuse(400, "Missing required headers")

            # Get request body
            raw_body = request.httprequest.data

            # Verify signature (Task 4.1)
            if not webhook_config.verify_signature(raw_body, timestamp, signature):
                _logger.error(f"Invalid webhook signature for backend {backend.id}")
                request.env.cr.commit()  # keeps the count of failed signatures: an error rolls back
                _refuse(401, "Invalid signature")

            # Tesote signs the time of each attempt, so also a repeated one is recent
            if abs(time.time() - int(timestamp)) > AuthenticationService.TIMESTAMP_TOLERANCE:
                _logger.error(
                    f"Webhook {event_id} refused: its time is not the time of this server"
                )
                _refuse(
                    401, "The clock of this server is more than 5 minutes off the webhook's time"
                )

            # Parse payload
            try:
                if isinstance(raw_body, bytes):
                    payload_str = raw_body.decode("utf-8")
                else:
                    payload_str = raw_body
                payload = json.loads(payload_str)
            except (json.JSONDecodeError, UnicodeDecodeError) as e:
                _logger.error(f"Failed to parse webhook payload: {e}")
                _refuse(400, "Invalid payload")

            # The signature covers the body, which repeats both headers
            if (payload.get("id"), payload.get("event")) != (event_id, event_type):
                _logger.error(f"Webhook {event_id} refused: its headers do not match its body")
                _refuse(400, "The headers do not match the body")

            # Check idempotency (Task 4.2). An event that failed has its own retries
            WebhookEvent = request.env["tesote.webhook.event"].sudo()
            if WebhookEvent.check_idempotency(event_id):
                _logger.info(f"Duplicate webhook {event_id} - already received")
                return {"status": "success", "message": "Already received"}

            # Check if event type is subscribed
            active_events = webhook_config.get_active_events()
            if event_type not in active_events:
                _logger.info(f"Received unsubscribed event type: {event_type}")
                return {"status": "success", "message": "Event not subscribed"}

            # Create webhook event record (stored immediately for async processing)
            webhook_event = WebhookEvent.create(
                {
                    "event_id": event_id,
                    "event_type": event_type,
                    "payload": payload_str,
                    "headers": json.dumps(dict(headers)),
                    "signature": signature,
                    # A Unix timestamp
                    "timestamp": datetime.fromtimestamp(int(timestamp), timezone.utc).replace(
                        tzinfo=None
                    ),
                    "backend_id": backend.id,
                    "webhook_config_id": webhook_config.id,
                    "status": "pending",
                    "ip_address": request.httprequest.remote_addr,
                }
            )

            # Log receipt
            webhook_event.log_webhook_receipt(request)

            # Update webhook stats
            webhook_config.update_webhook_stats()

            # The scheduled action processes it, after this request committed it
            WebhookEvent._schedule_processing()

            # Calculate response time
            response_time = (datetime.now() - start_time).total_seconds()
            _logger.info(f"Webhook {event_id} accepted in {response_time:.3f}s")

            # Return success immediately (< 5 seconds requirement)
            return {"status": "success", "event_id": event_id}

        except HTTPException:
            raise
        except Exception as e:
            _logger.error(f"Unexpected error receiving webhook: {e}", exc_info=True)
            request.env.cr.rollback()  # nothing was stored
            _refuse(500, "Internal server error")

    @http.route("/tesote/webhook/test", type="http", auth="user", methods=["GET"])
    def test_webhook(self, **kwargs):
        """Test endpoint to verify webhook setup."""
        return json.dumps(
            {
                "status": "ok",
                "message": "Tesote webhook endpoint is configured",
                "timestamp": datetime.now().isoformat(),
            }
        )
