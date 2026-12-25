"""Exercise the real Odoo 19 session lifecycle behind database-selecting gateways."""

import hashlib
import json
import os
import tempfile
import uuid
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

from odoo.tests import HttpCase, tagged

from ..controllers.login import MBCodeFlowController


@tagged("post_install", "-at_install")
class TestCodeFlowSessionHttp(HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.subject = "http-login-" + uuid.uuid4().hex
        cls.provider = cls.env["auth.oauth.provider"].create(
            {
                "name": "HTTP session regression",
                "enabled": True,
                "body": "Sign in",
                "client_id": "session-regression",
                "scope": "openid profile email",
                "auth_endpoint": "https://identity.example.test/authorize",
                "validation_endpoint": "https://identity.example.test/userinfo",
                "mb_code_flow": True,
                "mb_token_endpoint": "https://identity.example.test/token",
            }
        )
        cls.env["ir.config_parameter"].sudo().set_param(
            "mb_control.oidc_provider_id", cls.provider.id
        )
        cls.user = (
            cls.env["res.users"]
            .with_context(no_reset_password=True)
            .create(
                {
                    "name": "Session regression",
                    "login": cls.subject,
                    "email": "session-regression@example.test",
                    "oauth_provider_id": cls.provider.id,
                    "oauth_uid": cls.subject,
                    "mb_rauthy_subject": cls.subject,
                }
            )
        )

    def test_stateless_database_header_login_persists_pkce_and_authenticated_session(self):
        self.opener.cookies.clear()
        headers = {"X-Odoo-Database": self.env.cr.dbname}
        start = self.url_open("/web/login", headers=headers, allow_redirects=False)
        self.assertEqual(start.status_code, 303)
        self.assertTrue(
            self.opener.cookies.get("session_id"), "login must create a browser session"
        )
        state = parse_qs(urlparse(start.headers["Location"]).query)["state"][0]
        with (
            patch.object(MBCodeFlowController, "_redeem_code", return_value={}) as redeem,
            patch.object(MBCodeFlowController, "_validate_tokens", return_value=self.subject),
        ):
            callback = self.url_open(
                "/auth_oauth/signin",
                headers=headers,
                params={"state": state, "code": "test-code"},
                allow_redirects=False,
            )
            self.assertEqual(callback.status_code, 303)
            self.assertNotIn("oauth_error", callback.headers["Location"])
            redeem.assert_called_once()
            replay = self.url_open(
                "/auth_oauth/signin",
                headers=headers,
                params={"state": state, "code": "test-code"},
                allow_redirects=False,
            )
            self.assertEqual(replay.status_code, 303)
            self.assertIn("oauth_error=2", replay.headers["Location"])
            redeem.assert_called_once()
        logged_in = self.url_open(
            "/web/login?redirect=/odoo", headers=headers, allow_redirects=False
        )
        self.assertEqual(logged_in.status_code, 303)
        self.assertEqual(urlparse(logged_in.headers["Location"]).path, "/odoo")
        mismatch = self.url_open(
            "/web/login", headers={"X-Odoo-Database": "different-database"}, allow_redirects=False
        )
        self.assertEqual(mismatch.status_code, 403)

    def test_sign_in_reaches_the_control_plane_from_the_route_without_a_user(self):
        """Replace only the two outgoing calls, never a step of the controller.

        `/auth_oauth/signin` runs without a user. A mocked request hides what
        that changes, such as an empty `request.env.company`.
        """
        workshop_id = str(uuid.uuid4())
        self.env.ref("base.public_user").sudo().company_id.mb_control_workshop_id = workshop_id
        self.opener.cookies.clear()
        headers = {"X-Odoo-Database": self.env.cr.dbname}
        start = self.url_open("/web/login", headers=headers, allow_redirects=False)
        query = parse_qs(urlparse(start.headers["Location"]).query)
        verify_url = f"http://control-api:8080/internal/v1/workshops/{workshop_id}/oidc/verify"
        answers = {
            "https://identity.example.test/token": {
                "id_token": "id-token",
                "access_token": "access-token",
            },
            verify_url: {"subject": self.subject},
        }

        def answer(url, **kwargs):
            response = MagicMock(ok=True, status_code=200, headers={})
            response.__enter__.return_value = response
            response.iter_content.return_value = [json.dumps(answers[url]).encode()]
            return response

        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, workshop_id), "w", encoding="utf-8") as stream:
                stream.write("workshop-credential")
            with (
                patch.dict(
                    os.environ,
                    {
                        "MB_CONTROL_API_URL": "http://control-api:8080",
                        "MB_ODOO_CLIENT_TOKEN_ROOT": root,
                    },
                ),
                patch(
                    "odoo.addons.mb_control_bridge.controllers.login.requests.post",
                    side_effect=answer,
                ) as post,
            ):
                callback = self.url_open(
                    "/auth_oauth/signin",
                    headers=headers,
                    params={"state": query["state"][0], "code": "test-code"},
                    allow_redirects=False,
                )
        self.assertEqual(callback.status_code, 303)
        self.assertNotIn("oauth_error", callback.headers["Location"])
        self.assertEqual([call.args[0] for call in post.call_args_list], list(answers))
        verification = post.call_args_list[1].kwargs
        self.assertEqual(verification["headers"], {"Authorization": "Bearer workshop-credential"})
        self.assertEqual(verification["json"]["nonce"], query["nonce"][0])
        logged_in = self.url_open(
            "/web/login?redirect=/odoo", headers=headers, allow_redirects=False
        )
        self.assertEqual(urlparse(logged_in.headers["Location"]).path, "/odoo")

    def test_carriers_are_empty_when_shipping_is_not_installed(self):
        if "delivery.carrier" in self.env:
            self.skipTest("the delivery app is installed in this database")
        token = "T" * 64
        company = self.env.ref("base.public_user").sudo().company_id
        company.mb_control_bridge_token_hash = hashlib.sha256(token.encode()).hexdigest()
        response = self.url_open(
            "/mb_control/v1/carriers",
            headers={
                "X-Odoo-Database": self.env.cr.dbname,
                "Authorization": f"Bearer {token}",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_missing_opaque_attempt_returns_login_error_instead_of_native_json_parser(self):
        self.opener.cookies.clear()
        response = self.url_open(
            "/auth_oauth/signin",
            headers={"X-Odoo-Database": self.env.cr.dbname},
            params={"state": "opaque-missing-attempt", "code": "test-code"},
            allow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("oauth_error=2", response.headers["Location"])
