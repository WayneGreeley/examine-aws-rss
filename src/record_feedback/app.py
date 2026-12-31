"""
AWS News Learning Agent - Feedback Recording Lambda.

Validates signed feedback URLs and atomically records user preferences.
"""

import base64
import hashlib
import hmac
import json
import os
import time
from datetime import datetime, timezone
from html import escape
from urllib.parse import parse_qs

import boto3
from botocore.exceptions import BotoCoreError, ClientError

dynamodb = boto3.resource("dynamodb")
secretsmanager = boto3.client("secretsmanager")

PREFERENCES_TABLE = os.environ["PREFERENCES_TABLE"]
ARTICLES_TABLE = os.environ["ARTICLES_TABLE"]
SIGNING_KEY_SECRET_ID = os.environ["SIGNING_KEY_SECRET_ID"]

SIGNATURE_EXPIRATION_SECONDS = 7 * 24 * 60 * 60
CLOCK_SKEW_SECONDS = 300
SECRET_CACHE_SECONDS = 300
MAX_ARTICLE_ID_LENGTH = 128
MAX_FILTER_TYPE_LENGTH = 32
MAX_FILTER_VALUE_LENGTH = 160
MAX_TIMESTAMP_LENGTH = 20
MAX_SIGNATURE_LENGTH = 128
MAX_KEY_ID_LENGTH = 32
MAX_FORM_BODY_LENGTH = 20000
ALLOWED_FILTER_TYPES = {
    "service",
    "region",
    "category",
    "topic",
    "update_type",
    "generic",
}
FEEDBACK_FIELDS = (
    "article_id",
    "filter_type",
    "filter_value",
    "timestamp",
    "kid",
    "signature",
)

_secret_cache = {"expires_at": 0.0, "keys": []}


def get_signing_keys():
    """Return active and previous signing keys with a short cache lifetime."""
    now = time.monotonic()
    if _secret_cache["keys"] and now < _secret_cache["expires_at"]:
        return _secret_cache["keys"]

    response = secretsmanager.get_secret_value(SecretId=SIGNING_KEY_SECRET_ID)
    secret = json.loads(response["SecretString"])
    keys = []
    for field in ("signing-key", "previous-signing-key"):
        value = secret.get(field)
        if isinstance(value, str) and value:
            keys.append(value)

    if not keys:
        raise ValueError("The signing-key secret does not contain a signing key")

    _secret_cache["keys"] = keys
    _secret_cache["expires_at"] = now + SECRET_CACHE_SECONDS
    return keys


def _key_id(signing_key):
    return hashlib.sha256(signing_key.encode("utf-8")).hexdigest()[:16]


def _signature_message(article_id, timestamp, filter_type, filter_value, key_id):
    """Build an unambiguous canonical message covering every mutable field."""
    return json.dumps(
        [article_id, int(timestamp), filter_type, filter_value, key_id],
        ensure_ascii=True,
        separators=(",", ":"),
    )


def generate_signature(
    article_id, timestamp, filter_type, filter_value, signing_key, key_id
):
    """Generate an HMAC-SHA256 signature for one feedback action."""
    message = _signature_message(
        article_id, timestamp, filter_type, filter_value, key_id
    )
    digest = hmac.new(
        signing_key.encode("utf-8"), message.encode("utf-8"), hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii")


def verify_signature(
    article_id,
    timestamp,
    filter_type,
    filter_value,
    provided_signature,
    key_id,
):
    """Verify the signature, timestamp, and key version without exceptions."""
    if not all(
        isinstance(value, str)
        for value in (
            article_id,
            filter_type,
            filter_value,
            provided_signature,
            key_id,
        )
    ):
        return False, "Malformed signature parameters"

    if (
        len(article_id) > MAX_ARTICLE_ID_LENGTH
        or len(filter_type) > MAX_FILTER_TYPE_LENGTH
        or len(filter_value) > MAX_FILTER_VALUE_LENGTH
        or len(provided_signature) > MAX_SIGNATURE_LENGTH
        or len(key_id) > MAX_KEY_ID_LENGTH
        or not article_id
        or filter_type not in ALLOWED_FILTER_TYPES
        or not filter_value
        or not key_id
    ):
        return False, "Invalid signature parameters"

    try:
        request_time = int(timestamp)
        provided_signature.encode("ascii")
    except (TypeError, ValueError, UnicodeEncodeError):
        return False, "Malformed signature parameters"

    current_time = int(datetime.now(timezone.utc).timestamp())
    if request_time > current_time + CLOCK_SKEW_SECONDS:
        return False, "Invalid timestamp"
    if current_time - request_time > SIGNATURE_EXPIRATION_SECONDS:
        return False, "Signature expired"

    matching_keys = [
        key for key in get_signing_keys() if hmac.compare_digest(_key_id(key), key_id)
    ]
    if len(matching_keys) != 1:
        return False, "Unknown signing key"

    expected_signature = generate_signature(
        article_id,
        request_time,
        filter_type,
        filter_value,
        matching_keys[0],
        key_id,
    )
    if not hmac.compare_digest(expected_signature, provided_signature):
        return False, "Invalid signature"

    return True, "Valid"


def record_preference(article_id, filter_type, filter_value, article_title):
    """Atomically record one feedback action; return recorded or duplicate."""
    table = dynamodb.Table(PREFERENCES_TABLE)
    action_key = json.dumps(
        [article_id, filter_type, filter_value],
        ensure_ascii=True,
        separators=(",", ":"),
    )
    preference_id = hashlib.sha256(action_key.encode("utf-8")).hexdigest()

    filter_descriptions = {
        "service": f"Updates about the {filter_value} service",
        "region": f"Announcements for the {filter_value} region",
        "category": f"Articles in the {filter_value} category",
        "topic": f"Content related to {filter_value}",
        "update_type": f"{filter_value} announcements",
        "generic": filter_value,
    }
    description = filter_descriptions.get(
        filter_type, f"{filter_type}: {filter_value}"
    )
    now = int(datetime.now(timezone.utc).timestamp())

    try:
        table.put_item(
            Item={
                "preference_id": preference_id,
                "filter_type": filter_type,
                "filter_value": filter_value,
                "filter_description": description,
                "article_id": article_id,
                "article_title": article_title,
                "created_at": now,
                "created_at_iso": datetime.now(timezone.utc).isoformat(),
            },
            ConditionExpression="attribute_not_exists(preference_id)",
        )
        print("Recorded a new feedback preference")
        return "recorded"
    except ClientError as error:
        error_code = error.response.get("Error", {}).get("Code")
        if error_code == "ConditionalCheckFailedException":
            return "duplicate"
        raise


def get_article_title(article_id):
    """Retrieve an article title, returning a safe default if absent."""
    table = dynamodb.Table(ARTICLES_TABLE)
    response = table.get_item(Key={"article_id": article_id})
    if "Item" not in response:
        return "Unknown Article"
    return str(response["Item"].get("title", "Unknown Article"))[:300]


def _security_headers(form_action):
    return {
        "Content-Type": "text/html; charset=utf-8",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
        "Content-Security-Policy": (
            "default-src 'none'; style-src 'unsafe-inline'; "
            f"frame-ancestors 'none'; base-uri 'none'; form-action '{form_action}'"
        ),
        "Cache-Control": "no-store",
        "Pragma": "no-cache",
    }


def _render_page(title, heading, symbol, color, content, form_action):
    """Render a shared, non-cacheable HTML page."""
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{title}</title>
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
            display: flex;
            justify-content: center;
            align-items: center;
            min-height: 100vh;
            margin: 0;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
        }}
        .container {{
            background: white;
            padding: 40px;
            border-radius: 12px;
            box-shadow: 0 10px 40px rgba(0,0,0,0.2);
            text-align: center;
            max-width: 500px;
        }}
        h1 {{ color: #232F3E; margin-bottom: 20px; }}
        p {{ color: #666; line-height: 1.6; overflow-wrap: anywhere; }}
        .symbol {{ font-size: 64px; color: {color}; margin-bottom: 20px; }}
        .note {{ font-size: 14px; color: #777; }}
        button {{
            background: #232F3E;
            border: 0;
            border-radius: 6px;
            color: white;
            cursor: pointer;
            font-size: 16px;
            margin-top: 20px;
            padding: 12px 24px;
        }}
    </style>
</head>
<body>
    <main class="container">
        <div class="symbol">{symbol}</div>
        <h1>{heading}</h1>
        {content}
    </main>
</body>
</html>"""
    return {
        "statusCode": 200,
        "headers": _security_headers(form_action),
        "body": html,
    }


def create_response(status_code, message, details=None):
    """Create an escaped, non-cacheable HTML response with security headers."""
    success = status_code == 200
    safe_message = escape(str(message), quote=True)
    filter_description = ""
    if details:
        filter_description = escape(
            str(details.get("filter_description", "")), quote=True
        )

    title = "Feedback Recorded" if success else "Feedback Error"
    heading = "Thank You!" if success else "Unable to Record Feedback"
    symbol = "&#10003;" if success else "&#10007;"
    color = "#4CAF50" if success else "#d32f2f"
    filter_html = (
        f"<p><strong>Filter:</strong> {filter_description}</p>"
        if filter_description
        else ""
    )
    content = f"<p>{safe_message}</p>{filter_html}"
    response = _render_page(
        title, heading, symbol, color, content, form_action="none"
    )
    response["statusCode"] = status_code
    return response


def create_confirmation_response(params):
    """Create a read-only confirmation form for a signed feedback action."""
    description = escape(
        f"{params['filter_type']}: {params['filter_value']}", quote=True
    )
    hidden_inputs = "\n".join(
        f'<input type="hidden" name="{name}" '
        f'value="{escape(params[name], quote=True)}">'
        for name in FEEDBACK_FIELDS
    )
    content = f"""<p>Confirm that you want to receive fewer similar updates.</p>
        <p><strong>Filter:</strong> {description}</p>
        <form method="post">
            {hidden_inputs}
            <button type="submit">Confirm feedback</button>
        </form>
        <p class="note">No preference is recorded until you press the button.</p>"""
    return _render_page(
        "Confirm Feedback",
        "Confirm Your Feedback",
        "&#63;",
        "#667eea",
        content,
        form_action="self",
    )


def _validate_feedback_params(params):
    """Return normalized feedback fields, or None when validation fails."""
    if not isinstance(params, dict):
        return None
    values = {name: params.get(name) for name in FEEDBACK_FIELDS}
    if not all(isinstance(value, str) and value for value in values.values()):
        return None
    if (
        len(values["timestamp"]) > MAX_TIMESTAMP_LENGTH
        or len(values["article_id"]) > MAX_ARTICLE_ID_LENGTH
        or len(values["filter_type"]) > MAX_FILTER_TYPE_LENGTH
        or len(values["filter_value"]) > MAX_FILTER_VALUE_LENGTH
        or len(values["signature"]) > MAX_SIGNATURE_LENGTH
        or len(values["kid"]) > MAX_KEY_ID_LENGTH
    ):
        return None
    return values


def _parse_form_body(event):
    """Parse a bounded URL-encoded feedback form body."""
    body = event.get("body")
    if not isinstance(body, str) or not body:
        return None
    if len(body) > MAX_FORM_BODY_LENGTH:
        return None
    if event.get("isBase64Encoded"):
        try:
            body = base64.b64decode(body, validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None

    try:
        parsed = parse_qs(
            body,
            keep_blank_values=True,
            max_num_fields=len(FEEDBACK_FIELDS),
        )
    except ValueError:
        return None
    return {name: parsed.get(name, [None])[0] for name in FEEDBACK_FIELDS}


def _verify_feedback(params):
    """Validate fields and signature; return (values, error_response)."""
    values = _validate_feedback_params(params)
    if not values:
        return None, create_response(400, "Missing or invalid request parameters.")

    try:
        valid, _ = verify_signature(
            values["article_id"],
            values["timestamp"],
            values["filter_type"],
            values["filter_value"],
            values["signature"],
            values["kid"],
        )
    except (BotoCoreError, ClientError, KeyError, TypeError, ValueError) as error:
        print(f"Signing-key retrieval failed: {error}")
        return None, create_response(
            503, "Feedback is temporarily unavailable. Please try again later."
        )

    if not valid:
        return None, create_response(
            403, "This feedback link is invalid or has expired."
        )
    return values, None


def _handle_confirmation(params):
    """Validate a link and show a form without recording feedback."""
    values, error = _verify_feedback(params)
    if error:
        return error
    return create_confirmation_response(values)


def _handle_record(params):
    """Validate a submitted form and atomically record feedback."""
    values, error = _verify_feedback(params)
    if error:
        return error

    try:
        article_title = get_article_title(values["article_id"])
        result = record_preference(
            values["article_id"],
            values["filter_type"],
            values["filter_value"],
            article_title,
        )
    except (BotoCoreError, ClientError) as error:
        print(f"Feedback storage failed: {error}")
        return create_response(
            500, "Your feedback could not be saved. Please try again later."
        )

    description = f"{values['filter_type']}: {values['filter_value']}"
    if result == "duplicate":
        return create_response(
            200,
            "This feedback link was already used. No duplicate was recorded.",
            {"filter_description": description},
        )

    return create_response(
        200,
        "Your feedback has been recorded.",
        {"filter_description": description},
    )


def lambda_handler(event, context):
    """Show a confirmation form on GET and record feedback on POST."""
    if not isinstance(event, dict):
        return create_response(400, "Missing or invalid request parameters.")

    method = str(event.get("httpMethod", "GET")).upper()
    print(f"Received feedback {method} request")

    if method == "GET":
        return _handle_confirmation(event.get("queryStringParameters") or {})
    if method == "POST":
        return _handle_record(_parse_form_body(event))
    return create_response(405, "Method not allowed.")
