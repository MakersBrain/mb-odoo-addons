import hashlib
import hmac
import os
import re
import stat
from pathlib import Path

from werkzeug.exceptions import BadRequest, ServiceUnavailable, Unauthorized

from odoo.http import request

TOKEN_ENV = "MB_CONTROL_BRIDGE_TOKEN"
TOKEN_FILE_ENV = "MB_CONTROL_BRIDGE_TOKEN_FILE"
API_URL_ENV = "MB_CONTROL_API_URL"
WORKSHOP_TOKEN_ROOT_ENV = "MB_ODOO_CLIENT_TOKEN_ROOT"
WORKSHOP_TOKEN_ROOT = "/run/mb-odoo-client-secrets"
WORKSHOP_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
# The control plane's address on the private network of every server, where the
# two containers talk directly. Any other plain-text address is refused.
PRIVATE_API_URL = "http://control-api:8080"
LOCAL_API_PREFIX = "http://control.localhost:"
MAX_SECRET_BYTES = 64 * 1024
MAX_BODY_BYTES = 26 * 1024 * 1024


def read_single_line_secret(path):
    """Read a control-plane compatible secret without following symlinks."""
    secret_path = Path(path)
    metadata = secret_path.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MAX_SECRET_BYTES:
        raise ValueError("secret reference is not a bounded regular file")
    value = secret_path.read_text(encoding="utf-8")
    if value.endswith("\n"):
        value = value[:-1]
        if value.endswith("\r"):
            value = value[:-1]
    if not value or any(character in value for character in ("\x00", "\r", "\n")):
        raise ValueError("secret must contain exactly one non-empty text line")
    return value


def bootstrap_credential(environ=None):
    environ = os.environ if environ is None else environ
    plaintext = environ.get(TOKEN_ENV, "")
    secret_file = environ.get(TOKEN_FILE_ENV, "")
    if plaintext and secret_file:
        raise ValueError(f"{TOKEN_ENV} and {TOKEN_FILE_ENV} are mutually exclusive")
    if secret_file:
        return read_single_line_secret(secret_file)
    return plaintext


def control_api_url(environ=None):
    """Return the control-plane address when identity tokens may be sent to it."""
    environ = os.environ if environ is None else environ
    url = environ.get(API_URL_ENV, "").strip().rstrip("/")
    if url == PRIVATE_API_URL or url.startswith(("https://", LOCAL_API_PREFIX)):
        return url
    return ""


def workshop_credential(workshop_id, environ=None):
    """Read the credential the control plane expects from one workshop.

    The bootstrap credential is shared by the whole server and only opens a
    database that has no verifier yet. The control plane never accepts it.
    """
    environ = os.environ if environ is None else environ
    if not isinstance(workshop_id, str) or not WORKSHOP_ID_RE.fullmatch(workshop_id):
        raise ValueError("a workshop credential needs a workshop ID")
    root = environ.get(WORKSHOP_TOKEN_ROOT_ENV) or WORKSHOP_TOKEN_ROOT
    return read_single_line_secret(Path(root) / workshop_id)


def credential_matches(supplied, expected_hash, bootstrap_token, allow_initial_bootstrap):
    if expected_hash:
        supplied_hash = hashlib.sha256(supplied.encode()).hexdigest()
        return hmac.compare_digest(supplied_hash, expected_hash)
    if allow_initial_bootstrap and bootstrap_token:
        return hmac.compare_digest(supplied.encode(), bootstrap_token.encode())
    return False


def authenticate_control_request(allow_initial_bootstrap=False):
    """Authenticate one internal control-plane request.

    Normal requests are checked against the selected tenant database's
    high-entropy credential verifier. The shared environment value is accepted
    only for the first bootstrap, before that verifier exists. Plaintext tenant
    credentials are never stored in an Odoo model, receipt or log.
    """
    header = request.httprequest.headers.get("Authorization", "")
    scheme, separator, supplied = header.partition(" ")
    if separator != " " or scheme.lower() != "bearer" or not supplied:
        raise Unauthorized("a bearer service credential is required")
    company = request.env.company.sudo()
    expected_hash = company.mb_control_bridge_token_hash or ""
    try:
        bootstrap_token = bootstrap_credential()
    except (OSError, UnicodeError, ValueError) as exc:
        raise ServiceUnavailable("control-plane bootstrap credential is unavailable") from exc
    if not expected_hash and allow_initial_bootstrap and not bootstrap_token:
        raise ServiceUnavailable("control-plane bootstrap credential is not configured")
    if not expected_hash and not allow_initial_bootstrap:
        raise ServiceUnavailable("tenant bridge credential is not provisioned")
    valid = credential_matches(supplied, expected_hash, bootstrap_token, allow_initial_bootstrap)
    if not valid:
        raise Unauthorized("invalid service credential")


def json_body():
    length = request.httprequest.content_length
    if length is not None and length > MAX_BODY_BYTES:
        raise BadRequest("request body exceeds the control-plane limit")
    try:
        body = request.get_json_data()
    except Exception as exc:
        raise BadRequest("request body must be valid JSON") from exc
    if not isinstance(body, dict):
        raise BadRequest("request body must be a JSON object")
    return body


def payload_digest(payload):
    import json

    canonical = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode()
    return hashlib.sha256(canonical).hexdigest()
