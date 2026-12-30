"""
Tests for webhook functionality.
"""

import hashlib
import hmac
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

from werkzeug.exceptions import HTTPException


class TestWebhookConfig(unittest.TestCase):
    """Test webhook configuration model."""

    def setUp(self):
        """Set up test fixtures."""
        self.env = MagicMock()
        self.backend = MagicMock()
        self.backend.id = 1
        self.backend.name = "Test Backend"

    def test_generate_secret_key(self):
        """Test secret key generation."""
        from models.tesote_webhook_config import TesoteWebhookConfig

        config = TesoteWebhookConfig()
        config.env = self.env

        secret = config.generate_secret_key()

        # Should generate a URL-safe base64 string
        self.assertIsInstance(secret, str)
        self.assertGreater(len(secret), 20)
        # Should be URL-safe (no +, /, or = characters)
        self.assertNotIn("+", secret)
        self.assertNotIn("/", secret)

    def test_verify_signature_valid(self):
        """Test valid webhook signature verification."""
        from models.tesote_webhook_config import TesoteWebhookConfig

        config = TesoteWebhookConfig()
        config.env = self.env
        config.ensure_one = MagicMock()
        config.secret_key = "test_secret_key"
        config.failed_signature_count = 0
        config.backend_id = self.backend

        # Create test payload and signature
        payload = '{"event": "test"}'
        timestamp = "1234567890"
        signed_payload = f"{timestamp}.{payload}"
        expected_signature = hmac.new(
            b"test_secret_key", signed_payload.encode("utf-8"), hashlib.sha256
        ).hexdigest()

        # Verify signature
        result = config.verify_signature(payload, timestamp, expected_signature)

        self.assertTrue(result)
        self.assertEqual(config.failed_signature_count, 0)

    def test_verify_signature_invalid(self):
        """Test invalid webhook signature verification."""
        from models.tesote_webhook_config import TesoteWebhookConfig

        config = TesoteWebhookConfig()
        config.env = self.env
        config.ensure_one = MagicMock()
        config.secret_key = "test_secret_key"
        config.failed_signature_count = 0
        config.backend_id = self.backend

        # Create test payload with wrong signature
        payload = '{"event": "test"}'
        timestamp = "1234567890"
        wrong_signature = "invalid_signature"

        # Verify signature
        result = config.verify_signature(payload, timestamp, wrong_signature)

        self.assertFalse(result)
        self.assertEqual(config.failed_signature_count, 1)

    def test_get_active_events(self):
        """Test getting list of active webhook events."""
        from models.tesote_webhook_config import TesoteWebhookConfig

        config = TesoteWebhookConfig()
        config.env = self.env
        config.ensure_one = MagicMock()

        # Set some events as active
        config.subscribe_sync_updates = True
        config.subscribe_account_created = True
        config.subscribe_account_updated = False
        config.subscribe_transaction_created = False
        config.subscribe_transaction_updated = True

        events = config.get_active_events()

        self.assertIn("sync.updates_available", events)
        self.assertIn("accounts.created", events)
        self.assertNotIn("accounts.updated", events)
        self.assertNotIn("transactions.created", events)
        self.assertIn("transactions.updated", events)


class TestWebhookEvent(unittest.TestCase):
    """Test webhook event model."""

    def setUp(self):
        """Set up test fixtures."""
        self.env = MagicMock()
        self.backend = MagicMock()
        self.backend.id = 1

    def test_check_idempotency_no_duplicate(self):
        """Test idempotency check with no duplicate."""
        from models.tesote_webhook_event import TesoteWebhookEvent

        event = TesoteWebhookEvent()
        event.env = self.env
        # Mock search to return empty result (no duplicate)
        event.search = MagicMock(return_value=[])

        result = event.check_idempotency("event_123")

        self.assertFalse(result)
        event.search.assert_called_once_with([("event_id", "=", "event_123")], limit=1)

    def test_check_idempotency_with_duplicate(self):
        """Test idempotency check with duplicate event."""
        from models.tesote_webhook_event import TesoteWebhookEvent

        event = TesoteWebhookEvent()
        event.env = self.env
        existing_event = MagicMock()
        event.search = MagicMock(return_value=existing_event)

        result = event.check_idempotency("event_123")

        self.assertTrue(result)

    def test_get_payload_data_valid_json(self):
        """Test parsing valid JSON payload."""
        from models.tesote_webhook_event import TesoteWebhookEvent

        event = TesoteWebhookEvent()
        event.env = self.env
        event.ensure_one = MagicMock()
        event.payload = '{"test": "data", "value": 123}'

        result = event.get_payload_data()

        self.assertEqual(result, {"test": "data", "value": 123})

    def test_get_payload_data_invalid_json(self):
        """Test parsing invalid JSON payload."""
        from models.tesote_webhook_event import TesoteWebhookEvent

        event = TesoteWebhookEvent()
        event.env = self.env
        event.ensure_one = MagicMock()
        event.payload = "invalid json"

        result = event.get_payload_data()

        self.assertEqual(result, {})

    def test_log_processing_complete(self):
        """Test logging successful processing."""
        from models.tesote_webhook_event import TesoteWebhookEvent

        event = TesoteWebhookEvent()
        event.env = self.env
        event.ensure_one = MagicMock()
        event.event_id = "test_event"
        event.processing_started_at = datetime(2024, 1, 1, 10, 0, 0)

        # Mock fields.Datetime.now()
        with patch(
            "models.tesote_webhook_event.fields.Datetime.now",
            return_value=datetime(2024, 1, 1, 10, 0, 1),
        ):
            event.log_processing_complete()

        self.assertEqual(event.status, "completed")
        self.assertEqual(event.processing_duration, 1000.0)  # 1 second = 1000ms

    def test_next_retry_follows_the_failures_until_the_limit(self):
        """Test when a failed event is tried again."""
        from models.tesote_webhook_event import TesoteWebhookEvent

        now = datetime(2024, 1, 1, 10, 0, 0)
        event = TesoteWebhookEvent()
        event.webhook_config_id = MagicMock(retry_max_attempts=4)

        waits = []
        with patch("models.tesote_webhook_event.fields.Datetime.now", return_value=now):
            for event.retry_count in range(1, 6):
                retry_at = event._get_next_retry_at()
                waits.append(retry_at and retry_at - now)

        hours = [timedelta(hours=1), timedelta(hours=6), timedelta(hours=6)]
        self.assertEqual(waits, [timedelta(minutes=5), *hours, False])


class TestWebhookController(unittest.TestCase):
    """Test webhook controller."""

    def setUp(self):
        """Set up test fixtures."""
        clock = patch("controllers.webhook_controller.time.time", return_value=1234567899.0)
        clock.start()
        self.addCleanup(clock.stop)

        self.request = MagicMock()
        self.env = MagicMock()
        self.request.env = self.env

        # Mock webhook config
        self.webhook_config = MagicMock()
        self.webhook_config.enabled = True
        self.webhook_config.verify_signature = MagicMock(return_value=True)
        self.webhook_config.get_active_events = MagicMock(return_value=["sync.updates_available"])
        self.webhook_config.update_webhook_stats = MagicMock()

        self.env.__getitem__.return_value.sudo.return_value.search.return_value = (
            self.webhook_config
        )

    @patch("controllers.webhook_controller.request")
    def test_webhook_endpoint_success(self, mock_request):
        """Test successful webhook processing."""
        from controllers.webhook_controller import TesoteWebhookController

        # Mock the singleton backend
        mock_backend = MagicMock()
        mock_backend.id = 1

        mock_request.env = self.env
        mock_request.httprequest = MagicMock()

        # Mock request headers
        mock_request.httprequest.headers = {
            "X-Tesote-Webhook-Id": "webhook_123",
            "X-Tesote-Webhook-Event": "sync.updates_available",
            "X-Tesote-Webhook-Signature": "valid_signature",
            "X-Tesote-Webhook-Timestamp": "1234567890",
        }
        mock_request.httprequest.data = (
            b'{"id": "webhook_123", "event": "sync.updates_available", "data": {"id": "acc_123"}}'
        )
        mock_request.httprequest.remote_addr = "192.168.1.1"

        # Mock webhook event model
        mock_event = MagicMock()
        mock_event.log_webhook_receipt = MagicMock()
        mock_event_model = MagicMock()
        mock_event_model.check_idempotency = MagicMock(return_value=False)
        mock_event_model.create = MagicMock(return_value=mock_event)

        # Setup env mocking to handle different model requests
        def env_getitem(key):
            mock_obj = MagicMock()
            if key == "tesote.backend":
                mock_obj.sudo.return_value.search.return_value = mock_backend
            elif key == "tesote.webhook.config":
                mock_obj.sudo.return_value.search.return_value = self.webhook_config
            elif key == "tesote.webhook.event":
                mock_obj.sudo.return_value = mock_event_model
            return mock_obj

        mock_request.env.__getitem__.side_effect = env_getitem

        controller = TesoteWebhookController()
        result = controller.webhook_endpoint()

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["event_id"], "webhook_123")

        # Should have created webhook event
        mock_event_model.create.assert_called_once()

        created = mock_event_model.create.call_args[0][0]
        self.assertEqual(created["timestamp"], datetime(2009, 2, 13, 23, 31, 30))

        # Should be processed after the answer
        mock_event_model._schedule_processing.assert_called_once()

        # Should have updated webhook stats
        self.webhook_config.update_webhook_stats.assert_called_once()

    @patch("controllers.webhook_controller.request")
    def test_webhook_endpoint_invalid_signature(self, mock_request):
        """Test webhook with invalid signature."""
        from controllers.webhook_controller import TesoteWebhookController

        # Mock the singleton backend
        mock_backend = MagicMock()
        mock_backend.id = 1

        mock_request.env = self.env
        mock_request.httprequest = MagicMock()

        # Mock request headers
        mock_request.httprequest.headers = {
            "X-Tesote-Webhook-Id": "webhook_123",
            "X-Tesote-Webhook-Event": "sync.updates_available",
            "X-Tesote-Webhook-Signature": "invalid_signature",
            "X-Tesote-Webhook-Timestamp": "1234567890",
        }
        mock_request.httprequest.data = b'{"data": {"id": "acc_123"}}'

        # Mock invalid signature verification
        self.webhook_config.verify_signature = MagicMock(return_value=False)

        # Setup env mocking
        def env_getitem(key):
            mock_obj = MagicMock()
            if key == "tesote.backend":
                mock_obj.sudo.return_value.search.return_value = mock_backend
            elif key == "tesote.webhook.config":
                mock_obj.sudo.return_value.search.return_value = self.webhook_config
            return mock_obj

        mock_request.env.__getitem__.side_effect = env_getitem

        with (
            patch("controllers.webhook_controller.Response") as response,
            self.assertRaises(HTTPException),
        ):
            TesoteWebhookController().webhook_endpoint()

        response.assert_called_once_with("Invalid signature", status=401)

    @patch("controllers.webhook_controller.request")
    def test_webhook_endpoint_idempotency(self, mock_request):
        """Test webhook idempotency handling."""
        from controllers.webhook_controller import TesoteWebhookController

        # Mock the singleton backend
        mock_backend = MagicMock()
        mock_backend.id = 1

        mock_request.env = self.env
        mock_request.httprequest = MagicMock()

        # Mock request headers
        mock_request.httprequest.headers = {
            "X-Tesote-Webhook-Id": "webhook_duplicate",
            "X-Tesote-Webhook-Event": "sync.updates_available",
            "X-Tesote-Webhook-Signature": "valid_signature",
            "X-Tesote-Webhook-Timestamp": "1234567890",
        }
        mock_request.httprequest.data = (
            b'{"id": "webhook_duplicate", "event": "sync.updates_available", "data": {}}'
        )

        # Mock duplicate event (idempotency check returns True)
        mock_event_model = MagicMock()
        mock_event_model.check_idempotency = MagicMock(return_value=True)

        # Setup env mocking
        def env_getitem(key):
            mock_obj = MagicMock()
            if key == "tesote.backend":
                mock_obj.sudo.return_value.search.return_value = mock_backend
            elif key == "tesote.webhook.config":
                mock_obj.sudo.return_value.search.return_value = self.webhook_config
            elif key == "tesote.webhook.event":
                mock_obj.sudo.return_value = mock_event_model
            return mock_obj

        mock_request.env.__getitem__.side_effect = env_getitem

        controller = TesoteWebhookController()
        result = controller.webhook_endpoint()

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["message"], "Already received")


if __name__ == "__main__":
    unittest.main()
