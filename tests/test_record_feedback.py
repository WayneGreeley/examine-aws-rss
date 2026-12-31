"""Security tests for the feedback Lambda."""

import importlib.util
import os
from pathlib import Path
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from botocore.exceptions import ClientError


ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_CONFIG_FILE", os.devnull)
os.environ.setdefault("AWS_SHARED_CREDENTIALS_FILE", os.devnull)
os.environ.pop("AWS_PROFILE", None)
os.environ.pop("AWS_DEFAULT_PROFILE", None)
os.environ.setdefault("PREFERENCES_TABLE", "test-preferences")
os.environ.setdefault("ARTICLES_TABLE", "test-articles")
os.environ.setdefault("SIGNING_KEY_SECRET_ID", "test-signing-key")


def load_module():
    spec = importlib.util.spec_from_file_location(
        "record_feedback_app", ROOT / "src" / "record_feedback" / "app.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FeedbackSignatureTests(unittest.TestCase):
    def test_signature_rejects_modified_filter_value(self):
        # Given a valid signature for one filter value
        app = load_module()
        signing_key = "test-signing-key-material"
        app._secret_cache = {
            "expires_at": time.monotonic() + 300,
            "keys": [signing_key],
        }
        article_id = "a" * 64
        timestamp = int(time.time())
        key_id = app._key_id(signing_key)
        signature = app.generate_signature(
            article_id,
            timestamp,
            "service",
            "Amazon EC2",
            signing_key,
            key_id,
        )

        # When the filter value is changed without re-signing
        valid, _ = app.verify_signature(
            article_id,
            timestamp,
            "service",
            "Amazon S3",
            signature,
            key_id,
        )

        # Then verification rejects the tampered value
        self.assertFalse(valid)

    def test_html_response_escapes_dynamic_filter_text(self):
        # Given feedback text containing HTML and script content
        app = load_module()

        # When an HTML response is created
        response = app.create_response(
            200,
            "Saved",
            {"filter_description": '<script>alert("xss")</script>'},
        )

        # Then dynamic content is escaped and security headers are present
        self.assertNotIn("<script>alert", response["body"])
        self.assertIn("&lt;script&gt;", response["body"])
        self.assertIn("Content-Security-Policy", response["headers"])
        self.assertIn(
            "form-action 'none'",
            response["headers"]["Content-Security-Policy"],
        )
        self.assertEqual(response["headers"]["Cache-Control"], "no-store")

    def test_malformed_inputs_are_rejected_without_exceptions(self):
        # Given valid key material and malformed timestamp/signature values
        app = load_module()
        signing_key = "test-signing-key-material"
        app._secret_cache = {
            "expires_at": time.monotonic() + 300,
            "keys": [signing_key],
        }
        key_id = app._key_id(signing_key)

        # When non-numeric timestamps and non-ASCII signatures are verified
        bad_timestamp = app.verify_signature(
            "a" * 64, "not-a-number", "service", "Lambda", "signature", key_id
        )
        non_ascii_signature = app.verify_signature(
            "a" * 64, int(time.time()), "service", "Lambda", "é", key_id
        )

        # Then both are rejected cleanly
        self.assertEqual(bad_timestamp, (False, "Malformed signature parameters"))
        self.assertEqual(
            non_ascii_signature, (False, "Malformed signature parameters")
        )

    def test_get_confirmation_does_not_write_feedback(self):
        # Given a valid signed feedback URL
        app = load_module()
        signing_key = "test-signing-key-material"
        app._secret_cache = {
            "expires_at": time.monotonic() + 300,
            "keys": [signing_key],
        }
        article_id = "d" * 64
        timestamp = str(int(time.time()))
        key_id = app._key_id(signing_key)
        signature = app.generate_signature(
            article_id,
            timestamp,
            "service",
            "AWS Quick",
            signing_key,
            key_id,
        )
        params = {
            "article_id": article_id,
            "filter_type": "service",
            "filter_value": "AWS Quick",
            "timestamp": timestamp,
            "kid": key_id,
            "signature": signature,
        }

        with (
            patch.object(app, "record_preference") as record_preference,
            patch.object(app, "get_article_title") as get_article_title,
        ):
            # When the link is opened with GET
            response = app.lambda_handler(
                {"httpMethod": "GET", "queryStringParameters": params}, None
            )

        # Then the confirmation form is shown without a database write
        self.assertEqual(response["statusCode"], 200)
        self.assertIn("Confirm Your Feedback", response["body"])
        self.assertIn('<form method="post">', response["body"])
        self.assertIn(
            "form-action 'self'",
            response["headers"]["Content-Security-Policy"],
        )
        record_preference.assert_not_called()
        get_article_title.assert_not_called()

    def test_post_confirmation_records_feedback(self):
        # Given a signed feedback action submitted from the confirmation form
        app = load_module()
        signing_key = "test-signing-key-material"
        app._secret_cache = {
            "expires_at": time.monotonic() + 300,
            "keys": [signing_key],
        }
        article_id = "e" * 64
        timestamp = str(int(time.time()))
        key_id = app._key_id(signing_key)
        signature = app.generate_signature(
            article_id,
            timestamp,
            "service",
            "AWS Quick",
            signing_key,
            key_id,
        )
        form = urlencode(
            {
                "article_id": article_id,
                "filter_type": "service",
                "filter_value": "AWS Quick",
                "timestamp": timestamp,
                "kid": key_id,
                "signature": signature,
            }
        )

        with (
            patch.object(
                app, "get_article_title", return_value="Test Article"
            ),
            patch.object(
                app, "record_preference", return_value="recorded"
            ) as record_preference,
        ):
            # When the form is submitted with POST
            response = app.lambda_handler(
                {
                    "httpMethod": "POST",
                    "body": form,
                    "isBase64Encoded": False,
                },
                None,
            )

        # Then the preference is recorded once
        self.assertEqual(response["statusCode"], 200)
        self.assertIn("Your feedback has been recorded", response["body"])
        record_preference.assert_called_once_with(
            article_id, "service", "AWS Quick", "Test Article"
        )

    def test_duplicate_feedback_uses_conditional_write(self):
        # Given a DynamoDB item that already exists for the same action
        app = load_module()
        table = Mock()
        table.put_item.side_effect = ClientError(
            {
                "Error": {
                    "Code": "ConditionalCheckFailedException",
                    "Message": "duplicate",
                }
            },
            "PutItem",
        )

        with patch.object(app.dynamodb, "Table", return_value=table):
            # When the same feedback is recorded again
            result = app.record_preference(
                "a" * 64, "service", "Lambda", "A Lambda article"
            )

        # Then the conditional write reports a duplicate instead of overwriting
        self.assertEqual(result, "duplicate")
        self.assertEqual(
            table.put_item.call_args.kwargs["ConditionExpression"],
            "attribute_not_exists(preference_id)",
        )

    def test_previous_signing_key_remains_valid_during_rotation(self):
        # Given an old signature created with a key now marked previous
        app = load_module()
        previous_key = "previous-signing-key-material"
        active_key = "new-active-signing-key-material"
        app._secret_cache = {
            "expires_at": time.monotonic() + 300,
            "keys": [active_key, previous_key],
        }
        article_id = "b" * 64
        timestamp = int(time.time())
        previous_key_id = app._key_id(previous_key)
        signature = app.generate_signature(
            article_id,
            timestamp,
            "topic",
            "containers",
            previous_key,
            previous_key_id,
        )

        # When the old link is verified during the rotation window
        valid, _ = app.verify_signature(
            article_id,
            timestamp,
            "topic",
            "containers",
            signature,
            previous_key_id,
        )

        # Then the previous key validates the link
        self.assertTrue(valid)

    def test_expired_link_is_rejected(self):
        # Given a correctly signed link older than seven days
        app = load_module()
        signing_key = "test-signing-key-material"
        app._secret_cache = {
            "expires_at": time.monotonic() + 300,
            "keys": [signing_key],
        }
        article_id = "c" * 64
        timestamp = int(time.time()) - app.SIGNATURE_EXPIRATION_SECONDS - 60
        key_id = app._key_id(signing_key)
        signature = app.generate_signature(
            article_id,
            timestamp,
            "service",
            "Lambda",
            signing_key,
            key_id,
        )

        # When the expired link is verified
        valid, message = app.verify_signature(
            article_id,
            timestamp,
            "service",
            "Lambda",
            signature,
            key_id,
        )

        # Then it is rejected as expired
        self.assertFalse(valid)
        self.assertEqual(message, "Signature expired")


if __name__ == "__main__":
    unittest.main()
