"""Business-logic tests for the RSS digest Lambda."""

import importlib.util
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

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
os.environ.setdefault("SNS_TOPIC_ARN", "arn:aws:sns:us-east-1:123456789012:test-topic")
os.environ.setdefault("API_GATEWAY_URL", "https://example.com/feedback")


def load_module():
    spec = importlib.util.spec_from_file_location(
        "fetch_rss_app", ROOT / "src" / "fetch_rss" / "app.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DailyDigestTests(unittest.TestCase):
    def test_handler_sends_one_digest_for_multiple_articles(self):
        # Given two new articles that should both be included in the digest
        app = load_module()
        articles = [
            {
                "title": "First article",
                "link": "https://example.com/first",
                "summary": "First summary",
                "published": "2026-12-27T00:00:00+00:00",
                "published_timestamp": 1,
                "source_feed": "https://example.com/feed",
                "id": "first",
            },
            {
                "title": "Second article",
                "link": "https://example.com/second",
                "summary": "Second summary",
                "published": "2026-12-27T01:00:00+00:00",
                "published_timestamp": 2,
                "source_feed": "https://example.com/feed",
                "id": "second",
            },
        ]
        ai_result = {
            "should_send": True,
            "reasoning": "Relevant",
            "suggested_filters": [
                {"type": "service", "value": "Lambda", "description": "Skip Lambda"}
            ],
        }

        with (
            patch.object(app, "get_run_state", return_value=True),
            patch.object(app, "get_pending_articles", return_value=[]),
            patch.object(app, "mark_run_completed"),
            patch.object(app, "fetch_rss_articles", return_value=(articles, False)),
            patch.object(app, "get_all_preferences", return_value=[]),
            patch.object(app, "get_processed_decision", return_value=None),
            patch.object(app, "call_ergo_for_filtering", return_value=ai_result),
            patch.object(app, "mark_article_processed"),
            patch.object(app, "send_digest", return_value=True) as send_digest,
        ):
            # When the scheduled handler processes the articles
            result = app.lambda_handler({}, None)

            # Then it publishes exactly one digest containing both articles
            self.assertEqual(result["statusCode"], 200)
            send_digest.assert_called_once()
            self.assertEqual(len(send_digest.call_args.args[0]), 2)

    def test_manual_lookback_override_is_used_for_feed_fetch(self):
        # Given a manual invocation with a 120-hour lookback override
        app = load_module()

        with (
            patch.object(app, "get_run_state", return_value=True),
            patch.object(app, "get_pending_articles", return_value=[]),
            patch.object(app, "mark_run_completed"),
            patch.object(
                app, "fetch_rss_articles", return_value=([], False)
            ) as fetch_articles,
            patch.object(app, "get_all_preferences", return_value=[]),
        ):
            # When the handler processes the manual event
            result = app.lambda_handler({"hours_back": 120}, None)

        # Then the override is passed to the feed fetch
        self.assertEqual(result["statusCode"], 200)
        fetch_articles.assert_called_once_with(hours_back=120)

    def test_extract_response_text_skips_reasoning_blocks(self):
        # Given an Ergo response with a reasoning block before the answer
        app = load_module()
        response = {
            "stopReason": "end_turn",
            "output": {
                "message": {
                    "content": [
                        {"reasoningContent": {"reasoningText": {"text": "Thinking"}}},
                        {"text": '{"should_send": true}'},
                    ]
                }
            },
        }

        # When the answer text is extracted
        text = app._extract_response_text(response)

        # Then only the answer block is returned
        self.assertEqual(text, '{"should_send": true}')

    def test_send_digest_publishes_one_email_with_all_articles(self):
        # Given two selected articles
        app = load_module()
        digest_items = [
            {
                "article_id": "a" * 64,
                "article": {
                    "title": "First article",
                    "summary": "First summary",
                    "link": "https://example.com/first",
                    "published": "2026-12-27T00:00:00+00:00",
                },
                "filters": [],
            },
            {
                "article_id": "b" * 64,
                "article": {
                    "title": "Second article",
                    "summary": "Second summary",
                    "link": "https://example.com/second",
                    "published": "2026-12-27T01:00:00+00:00",
                },
                "filters": [],
            },
        ]

        with patch.object(app.sns, "publish") as publish:
            # When the digest is sent
            result = app.send_digest(digest_items)

        # Then SNS receives one email containing both articles
        self.assertTrue(result)
        publish.assert_called_once()
        message = publish.call_args.kwargs["Message"]
        self.assertIn("First article", message)
        self.assertIn("Second article", message)
        self.assertIn("2 articles", publish.call_args.kwargs["Subject"])

    def test_send_digest_does_not_publish_empty_digest(self):
        # Given no selected articles
        app = load_module()

        with patch.object(app.sns, "publish") as publish:
            # When the digest is sent
            result = app.send_digest([])

        # Then no SNS email is published
        self.assertTrue(result)
        publish.assert_not_called()

    def test_pending_articles_are_retried_outside_feed_window(self):
        # Given a retryable article that is no longer in the RSS feed
        app = load_module()
        pending = {
            "article_id": "d" * 64,
            "article": {
                "title": "Previously failed article",
                "link": "https://example.com/retry",
                "summary": "Retry summary",
                "published": "2026-12-26T00:00:00+00:00",
                "published_timestamp": 1,
                "source_feed": "retry",
                "id": "d" * 64,
            },
        }
        ai_result = {
            "should_send": True,
            "reasoning": "Still relevant",
            "suggested_filters": [
                {
                    "type": "service",
                    "value": "Lambda",
                    "description": "Skip Lambda",
                }
            ],
        }

        with (
            patch.object(app, "get_run_state", return_value=True),
            patch.object(app, "get_pending_articles", return_value=[pending]),
            patch.object(app, "mark_run_completed"),
            patch.object(app, "fetch_rss_articles", return_value=([], False)),
            patch.object(app, "get_all_preferences", return_value=[]),
            patch.object(app, "get_processed_decision", return_value=None),
            patch.object(app, "call_ergo_for_filtering", return_value=ai_result),
            patch.object(app, "mark_article_processed"),
            patch.object(app, "send_digest", return_value=True) as send_digest,
        ):
            # When the scheduled handler runs after the feed window moved on
            result = app.lambda_handler({}, None)

        # Then the retryable article is included in the next digest
        self.assertEqual(result["statusCode"], 200)
        self.assertEqual(
            send_digest.call_args.args[0][0]["article_id"], "d" * 64
        )

    def test_failed_digest_delivery_is_retryable(self):
        # Given one selected article and an SNS delivery failure
        app = load_module()
        article = {
            "title": "First article",
            "link": "https://example.com/first",
            "summary": "First summary",
            "published": "2026-12-27T00:00:00+00:00",
            "published_timestamp": 1,
            "source_feed": "https://example.com/feed",
            "id": "first",
        }
        ai_result = {
            "should_send": True,
            "reasoning": "Relevant",
            "suggested_filters": [],
        }
        error = ClientError(
            {"Error": {"Code": "InternalError", "Message": "SNS unavailable"}},
            "Publish",
        )

        with (
            patch.object(app, "get_run_state", return_value=True),
            patch.object(app, "get_pending_articles", return_value=[]),
            patch.object(app, "mark_run_completed") as mark_run_completed,
            patch.object(app, "fetch_rss_articles", return_value=([article], False)),
            patch.object(app, "get_all_preferences", return_value=[]),
            patch.object(app, "get_processed_decision", return_value=None),
            patch.object(app, "call_ergo_for_filtering", return_value=ai_result),
            patch.object(app, "mark_article_processed") as mark_article,
            patch.object(app, "save_pending_article_ids") as save_pending,
            patch.object(app, "send_digest", side_effect=error),
        ):
            # When the scheduled handler cannot publish the digest
            result = app.lambda_handler({}, None)

        # Then the article is marked retryable and the run does not complete
        self.assertEqual(result["statusCode"], 500)
        self.assertEqual(
            mark_article.call_args.args[2],
            "send_failed",
        )
        mark_run_completed.assert_not_called()
        save_pending.assert_called_once()
        self.assertTrue(save_pending.call_args.args[1])

    def test_ergo_request_omits_unsupported_temperature(self):
        # Given a valid article and a mocked Ergo response
        app = load_module()
        article = {
            "title": "Lambda update",
            "summary": "A new Lambda capability",
            "link": "https://example.com/lambda",
        }
        response = {
            "stopReason": "end_turn",
            "output": {
                "message": {
                    "content": [
                        {
                            "text": json.dumps(
                                {
                                    "should_send": True,
                                    "reasoning": "Relevant",
                                    "suggested_filters": [
                                        {
                                            "type": "service",
                                            "value": "Lambda",
                                            "description": "Skip Lambda",
                                        }
                                    ],
                                }
                            )
                        }
                    ]
                }
            },
        }

        with patch.object(
            app.bedrock_runtime, "converse", return_value=response
        ) as converse:
            # When the filtering request is built
            app.call_ergo_for_filtering(article, [])

        # Then it uses the model's supported inference configuration
        inference_config = converse.call_args.kwargs["inferenceConfig"]
        self.assertEqual(inference_config["maxTokens"], 8192)
        self.assertNotIn("temperature", inference_config)

    def test_ai_result_rejects_positive_feedback_option(self):
        # Given a model response that asks for more content
        app = load_module()
        response_text = json.dumps(
            {
                "should_send": True,
                "reasoning": "Relevant",
                "suggested_filters": [
                    {
                        "type": "service",
                        "value": "Amazon EC2",
                        "description": "Show more updates about Amazon EC2",
                    }
                ],
            }
        )

        # When the response is validated
        # Then it is rejected so a positive option cannot reach the digest
        with self.assertRaises(ValueError):
            app._parse_ai_result(response_text)

    def test_ai_result_accepts_negative_feedback_option(self):
        # Given a model response that reduces similar regional updates
        app = load_module()
        response_text = json.dumps(
            {
                "should_send": True,
                "reasoning": "Relevant",
                "suggested_filters": [
                    {
                        "type": "region",
                        "value": "Europe (Stockholm, London, Paris)",
                        "description": (
                            "Show fewer updates affecting these European regions"
                        ),
                    }
                ],
            }
        )

        # When the response is validated
        result = app._parse_ai_result(response_text)

        # Then the negative option is preserved
        self.assertEqual(
            result["suggested_filters"][0]["description"],
            "Show fewer updates affecting these European regions",
        )

    def test_ai_result_rejects_unsupported_filter_type(self):
        # Given an otherwise valid model response with an unknown filter type
        app = load_module()
        response_text = json.dumps(
            {
                "should_send": True,
                "reasoning": "Relevant",
                "suggested_filters": [
                    {
                        "type": "script",
                        "value": "alert(1)",
                        "description": "Injected filter",
                    }
                ],
            }
        )

        # When the untrusted response is validated
        # Then it is rejected
        with self.assertRaises(ValueError):
            app._parse_ai_result(response_text)

    def test_ai_result_requires_feedback_option_for_sent_article(self):
        # Given a model response that sends an article without feedback options
        app = load_module()
        response_text = json.dumps(
            {
                "should_send": True,
                "reasoning": "Relevant",
                "suggested_filters": [],
            }
        )

        # When the response is validated
        # Then it is rejected so the caller can use the generic fallback
        with self.assertRaises(ValueError):
            app._parse_ai_result(response_text)


if __name__ == "__main__":
    unittest.main()
