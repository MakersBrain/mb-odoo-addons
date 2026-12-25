import base64
import hashlib
import json
import os
import tempfile
import uuid
from unittest.mock import MagicMock, patch

from odoo.exceptions import AccessDenied, AccessError, ValidationError
from odoo.service.model import get_public_method
from odoo.tests import TransactionCase, tagged

from odoo.addons.base.models.ir_module import IrModuleModule

from ..controllers.auth import (
    bootstrap_credential,
    control_api_url,
    credential_matches,
    read_single_line_secret,
    workshop_credential,
)
from ..controllers.login import (
    ATTEMPT_SESSION_KEY,
    MBCodeFlowController,
    OAuthControllerBase,
    _base64url,
    _pending_attempts,
    _safe_return_target,
    should_redirect_to_mb_sso,
)


class SessionDict(dict):
    can_save = False


@tagged("post_install", "-at_install")
class TestControlBridge(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Users = cls.env["res.users"].sudo()
        cls.company = cls.env.company.sudo()
        cls.workshop_id = str(uuid.uuid4())
        cls.user_id = str(uuid.uuid4())
        cls.subject = "rauthy-subject-control-1"

    def membership(self, **changes):
        payload = {
            "workshop_id": self.workshop_id,
            "user_id": self.user_id,
            "subject": self.subject,
            "email": "artisan@example.test",
            "name": "Test Artisan",
            "role": "artisan",
            "epoch": 1,
            "active": True,
        }
        payload.update(changes)
        return payload

    def test_control_plane_services_are_private_to_rpc(self):
        services = {
            "mb.control.capability.policy": ("restrict",),
            "mb.control.operation.receipt": ("for_replay", "record"),
            "res.company": (
                "mb_webshop_status",
                "mb_project_webshop_domain",
                "mb_bootstrap_tenant",
                "mb_enable_module_bundle",
                "mb_restrict_module_bundle",
                "mb_expected_module_bundle",
                "mb_apply_entitlement",
            ),
            "res.users": (
                "mb_reconcile_membership",
                "mb_replay_erasure",
                "mb_export_personal_data",
            ),
        }
        for model_name, method_names in services.items():
            for method_name in method_names:
                with self.subTest(model=model_name, method=method_name):
                    with self.assertRaises(AccessError):
                        get_public_method(self.env[model_name], method_name)

    def test_webshop_domain_projection_is_workshop_scoped_and_idempotent(self):
        self.company.write({"mb_control_workshop_id": self.workshop_id})
        with self.assertRaises(ValidationError):
            self.company.mb_project_webshop_domain(
                {
                    "workshop_id": str(uuid.uuid4()),
                    "hostname": "www.atelier-luna.fr",
                }
            )
        with self.assertRaises(ValidationError):
            self.company.mb_project_webshop_domain(
                {
                    "workshop_id": self.workshop_id,
                    "hostname": "www.atelier-luna.fr;return 200",
                }
            )
        if "website" not in self.env or "mb_webshop_enabled" not in self.env["website"]._fields:
            self.skipTest("optional webshop module is not installed")
        website = (
            self.env["website"]
            .sudo()
            .search(
                [
                    ("company_id", "in", [self.company.id, False]),
                ],
                limit=1,
            )
        )
        website.write({"company_id": self.company.id, "mb_webshop_enabled": True})
        first = self.company.mb_project_webshop_domain(
            {
                "workshop_id": self.workshop_id,
                "hostname": "www.atelier-luna.fr",
            }
        )
        replay = self.company.mb_project_webshop_domain(
            {
                "workshop_id": self.workshop_id,
                "hostname": "www.atelier-luna.fr",
            }
        )
        self.assertTrue(first["projected"])
        self.assertFalse(replay["projected"])
        self.assertEqual(website.domain, "https://www.atelier-luna.fr")

    def test_webshop_status_is_scoped_and_reports_application_evidence(self):
        self.company.write({"mb_control_workshop_id": self.workshop_id})
        with self.assertRaises(ValidationError):
            self.company.mb_webshop_status({"workshop_id": str(uuid.uuid4())})
        if "website" not in self.env or "mb_webshop_enabled" not in self.env["website"]._fields:
            self.skipTest("optional webshop module is not installed")
        website = (
            self.env["website"]
            .sudo()
            .search(
                [
                    ("company_id", "in", [self.company.id, False]),
                ],
                limit=1,
            )
        )
        website.write({"company_id": self.company.id, "mb_webshop_enabled": True})

        status = self.company.mb_webshop_status({"workshop_id": self.workshop_id})

        self.assertEqual(status["workshop_id"], self.workshop_id)
        self.assertEqual(status["website_id"], website.id)
        self.assertEqual(
            set(status["readiness"]),
            {
                "catalog",
                "online_payment",
                "fulfilment",
                "sender",
                "domain",
                "returns",
                "product_count",
                "payment_count",
                "fulfilment_count",
                "launch_ready",
            },
        )
        self.assertIsInstance(status["issues"], list)

    def test_membership_reconciliation_is_monotonic_and_idempotent(self):
        first = self.Users.mb_reconcile_membership(self.membership(epoch=2))
        replay = self.Users.mb_reconcile_membership(self.membership(epoch=2))
        stale = self.Users.mb_reconcile_membership(self.membership(epoch=1))
        user = self.Users.search([("mb_control_user_id", "=", self.user_id)])

        self.assertTrue(first["applied"])
        self.assertFalse(replay["applied"])
        self.assertTrue(stale["stale"])
        self.assertEqual(user.mb_rauthy_subject, self.subject)
        self.assertEqual(user.mb_control_role, "artisan")
        self.assertIn(self.env.ref("point_of_sale.group_pos_user"), user.group_ids)

    def test_normal_login_redirects_but_break_glass_and_errors_do_not(self):
        self.assertTrue(should_redirect_to_mb_sso("GET", False, {}))
        self.assertFalse(should_redirect_to_mb_sso("GET", False, {"local": "1"}))
        self.assertFalse(should_redirect_to_mb_sso("GET", False, {"oauth_error": "2"}))
        self.assertFalse(should_redirect_to_mb_sso("POST", False, {}))
        self.assertFalse(should_redirect_to_mb_sso("GET", True, {}))

    def test_login_policy_keeps_only_mb_sso_and_disables_password_reset(self):
        if "auth.oauth.provider" not in self.env:
            self.skipTest("optional auth_oauth module is not installed")
        providers = self.env["auth.oauth.provider"].sudo()
        other = providers.create(
            {
                "name": "Other",
                "client_id": "other-client",
                "enabled": True,
                "auth_endpoint": "https://other.example.test/authorize",
                "body": "Log in with Other",
                "scope": "openid",
                "validation_endpoint": "https://other.example.test/userinfo",
            }
        )
        mb_provider = providers.create(
            {
                "name": "MakersBrain",
                "client_id": "mb-test-client",
                "enabled": True,
                "auth_endpoint": "https://auth.example.test/authorize",
                "body": "Log in with MakersBrain",
                "scope": "openid profile email",
                "validation_endpoint": "https://auth.example.test/userinfo",
            }
        )
        self.company._mb_configure_login_policy(mb_provider)
        parameters = self.env["ir.config_parameter"].sudo()

        self.assertFalse(other.enabled)
        self.assertEqual(
            int(parameters.get_param("mb_control.oidc_provider_id")),
            mb_provider.id,
        )
        self.assertFalse(parameters.get_param("auth_signup.reset_password"))
        self.assertEqual(parameters.get_param("auth_signup.invitation_scope"), "b2b")

    def test_new_workshop_bootstraps_french_accounting(self):
        company = self.env["res.company"].sudo().create({"name": "French workshop"})

        company._mb_bootstrap_french_accounting()

        self.assertEqual(company.country_id, self.env.ref("base.fr"))
        self.assertEqual(company.account_fiscal_country_id, self.env.ref("base.fr"))
        self.assertEqual(company.chart_template, "fr")
        self.assertTrue(
            self.env["account.tax"]
            .sudo()
            .search_count(
                [
                    ("company_id", "=", company.id),
                    ("country_id", "=", self.env.ref("base.fr").id),
                ]
            )
        )

    def test_tenant_bootstrap_stores_only_the_bridge_credential_hash(self):
        workshop = str(uuid.uuid4())
        token = "A" * 64
        self.company.write({"mb_control_workshop_id": workshop})

        self.company.mb_bootstrap_tenant(
            {
                "workshop_id": workshop,
                "oidc_client_id": f"mb-odoo-{workshop}",
                "oidc_issuer": "https://identity.example.test",
                "bridge_token": token,
                "public_hostname": "atelier.makersbrain.fr",
            }
        )

        self.assertEqual(
            self.company.mb_control_bridge_token_hash,
            hashlib.sha256(token.encode()).hexdigest(),
        )
        self.assertNotEqual(self.company.mb_control_bridge_token_hash, token)
        self.assertEqual(
            self.company.mb_control_public_hostname,
            "atelier.makersbrain.fr",
        )
        provider_id = int(
            self.env["ir.config_parameter"].sudo().get_param("mb_control.oidc_provider_id")
        )
        provider = self.env["auth.oauth.provider"].browse(provider_id)
        self.assertTrue(provider.mb_code_flow)
        self.assertEqual(provider.mb_issuer, "https://identity.example.test")
        self.assertEqual(
            provider.mb_token_endpoint,
            "https://identity.example.test/oidc/token",
        )

    def test_tenant_public_hostname_is_strict_and_immutable(self):
        from ..models.res_company import HOSTNAME_RE

        self.assertTrue(HOSTNAME_RE.fullmatch("atelier.makersbrain.fr"))
        for hostname in (
            "ATELIER.makersbrain.fr",
            "atelier",
            "-atelier.makersbrain.fr",
            "atelier..makersbrain.fr",
            "atelier.makersbrain.fr;return 200",
        ):
            self.assertFalse(HOSTNAME_RE.fullmatch(hostname), hostname)

    def test_global_bridge_credential_is_valid_only_before_tenant_bootstrap(self):
        tenant_token = "T" * 64
        global_token = "G" * 64
        tenant_hash = hashlib.sha256(tenant_token.encode()).hexdigest()

        self.assertTrue(credential_matches(global_token, "", global_token, True))
        self.assertFalse(credential_matches(tenant_token, "", global_token, True))
        self.assertTrue(credential_matches(tenant_token, tenant_hash, global_token, True))
        self.assertFalse(credential_matches(global_token, tenant_hash, global_token, True))

    def test_bridge_credential_file_is_strict_and_exclusive(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "bridge-token")
            with open(path, "w", encoding="utf-8") as stream:
                stream.write("fixture-secret\n")
            self.assertEqual(read_single_line_secret(path), "fixture-secret")
            self.assertEqual(
                bootstrap_credential({"MB_CONTROL_BRIDGE_TOKEN_FILE": path}),
                "fixture-secret",
            )
            with self.assertRaises(ValueError):
                bootstrap_credential(
                    {
                        "MB_CONTROL_BRIDGE_TOKEN": "plaintext",
                        "MB_CONTROL_BRIDGE_TOKEN_FILE": path,
                    }
                )
            with open(path, "w", encoding="utf-8") as stream:
                stream.write("first\nsecond\n")
            with self.assertRaises(ValueError):
                read_single_line_secret(path)
            os.unlink(path)
            os.symlink("missing", path)
            with self.assertRaises(ValueError):
                read_single_line_secret(path)

    def test_identity_tokens_go_only_to_the_control_plane(self):
        for url in (
            "http://control-api:8080",
            "http://control-api:8080/",
            "https://control.example.test",
            "http://control.localhost:8175",
        ):
            self.assertEqual(control_api_url({"MB_CONTROL_API_URL": url}), url.rstrip("/"))
        for url in (
            "",
            "http://control.example.test",
            "http://control-api:80800",
            "http://control-api:8080.evil.test",
            "http://control-api:8080@evil.test",
            "http://control-api",
        ):
            self.assertEqual(control_api_url({"MB_CONTROL_API_URL": url}), "", url)

    def test_workshop_credential_is_read_from_its_own_file(self):
        with tempfile.TemporaryDirectory() as root:
            environ = {"MB_ODOO_CLIENT_TOKEN_ROOT": root}
            with open(os.path.join(root, self.workshop_id), "w", encoding="utf-8") as stream:
                stream.write("workshop-credential\n")
            self.assertEqual(workshop_credential(self.workshop_id, environ), "workshop-credential")
            with self.assertRaises(OSError):
                workshop_credential(str(uuid.uuid4()), environ)
            for invalid in (False, "", "..", "../" + self.workshop_id, self.workshop_id.upper()):
                with self.assertRaises(ValueError):
                    workshop_credential(invalid, environ)

    def _identity_check(self, root, api_url="http://control-api:8080", status_ok=True):
        fake_request = MagicMock()
        public_user = fake_request.env.ref.return_value.sudo.return_value
        public_user.company_id.mb_control_workshop_id = self.workshop_id
        response = MagicMock(ok=status_ok, status_code=200 if status_ok else 401, headers={})
        response.__enter__.return_value = response
        response.iter_content.return_value = [json.dumps({"subject": self.subject}).encode()]
        with (
            patch("odoo.addons.mb_control_bridge.controllers.login.request", fake_request),
            patch.dict(
                os.environ,
                {
                    "MB_CONTROL_API_URL": api_url,
                    "MB_ODOO_CLIENT_TOKEN_ROOT": root,
                    # Present on every server, and refused by the control plane.
                    "MB_CONTROL_BRIDGE_TOKEN_FILE": os.path.join(root, "bridge-token"),
                },
            ),
            patch(
                "odoo.addons.mb_control_bridge.controllers.login.requests.post",
                return_value=response,
            ) as post,
        ):
            try:
                subject = MBCodeFlowController()._validate_tokens(
                    {"nonce": "expected-nonce"},
                    {"id_token": "id-token", "access_token": "access-token"},
                )
            except AccessDenied:
                subject = None
        return subject, post

    def test_sign_in_is_verified_with_the_workshop_credential_on_a_server(self):
        with tempfile.TemporaryDirectory() as root:
            for name, value in (
                (self.workshop_id, "workshop-credential"),
                ("bridge-token", "shared-credential"),
            ):
                with open(os.path.join(root, name), "w", encoding="utf-8") as stream:
                    stream.write(value)
            subject, post = self._identity_check(root)
            self.assertEqual(subject, self.subject)
            post.assert_called_once()
            self.assertEqual(
                post.call_args.args[0],
                f"http://control-api:8080/internal/v1/workshops/{self.workshop_id}/oidc/verify",
            )
            self.assertEqual(
                post.call_args.kwargs["headers"], {"Authorization": "Bearer workshop-credential"}
            )
            self.assertEqual(
                post.call_args.kwargs["json"],
                {
                    "id_token": "id-token",
                    "access_token": "access-token",
                    "nonce": "expected-nonce",
                },
            )

            subject, post = self._identity_check(root, status_ok=False)
            self.assertIsNone(subject)
            post.assert_called_once()

            subject, post = self._identity_check(root, api_url="http://control.example.test")
            self.assertIsNone(subject)
            post.assert_not_called()

            os.unlink(os.path.join(root, self.workshop_id))
            subject, post = self._identity_check(root)
            self.assertIsNone(subject)
            post.assert_not_called()

    def test_oidc_helpers_enforce_pkce_encoding_and_local_redirects(self):
        self.assertEqual(_base64url(b"\xff"), "_w")
        self.assertEqual(_safe_return_target("/odoo/action-1"), "/odoo/action-1")
        # The backslash forms parse entirely into `path`, so neither urlparse
        # nor `local=True` rejects them, but browsers normalise them to `//`.
        for target in ("https://evil.test", "//evil.test", "relative", "/\\evil.test", "/\\"):
            self.assertEqual(_safe_return_target(target), "/odoo")

    def test_oidc_attempt_is_consumed_before_any_upstream_request(self):
        attempt = {
            "state": "expected-state",
            "created_at": 100,
        }
        other = {
            "state": "other-state",
            "created_at": 100,
        }
        fake_request = MagicMock()
        fake_request.session = SessionDict({ATTEMPT_SESSION_KEY: [other, attempt]})
        with (
            patch("odoo.addons.mb_control_bridge.controllers.login.request", fake_request),
            patch("odoo.addons.mb_control_bridge.controllers.login.time.time", return_value=101),
        ):
            controller = MBCodeFlowController()
            self.assertEqual(controller._consume_attempt("expected-state"), attempt)
            # Only the redeemed one is spent: a second provider, or the login
            # page open in another tab, can still finish its own attempt.
            self.assertEqual(fake_request.session[ATTEMPT_SESSION_KEY], [other])
            with self.assertRaises(AccessDenied):
                controller._consume_attempt("expected-state")
            self.assertEqual(fake_request.session[ATTEMPT_SESSION_KEY], [other])
            self.assertEqual(controller._consume_attempt("other-state"), other)
            self.assertEqual(fake_request.session[ATTEMPT_SESSION_KEY], [])

    def test_oidc_pending_attempt_read_prunes_invalid_timestamps(self):
        valid = {"state": "live", "created_at": 100}
        fake_request = MagicMock()
        fake_request.session = SessionDict(
            {
                ATTEMPT_SESSION_KEY: [
                    valid,
                    {"state": "expired", "created_at": -200},
                    {"state": "malformed", "created_at": "100"},
                    {"state": "future", "created_at": 107},
                    "not-an-attempt",
                ]
            }
        )
        with (
            patch("odoo.addons.mb_control_bridge.controllers.login.request", fake_request),
            patch("odoo.addons.mb_control_bridge.controllers.login.time.time", return_value=101),
        ):
            self.assertEqual(_pending_attempts(), [valid])
        self.assertEqual(fake_request.session[ATTEMPT_SESSION_KEY], [valid])

    def test_unmatched_oidc_state_falls_through_without_spending_other_attempts(self):
        other = {"state": "other-tab", "created_at": 100}
        fake_request = MagicMock()
        fake_request.session = SessionDict({ATTEMPT_SESSION_KEY: [other]})
        fake_request.env.__getitem__.return_value.sudo.return_value.get_param.return_value = "0"
        parent_response = object()
        with (
            patch("odoo.addons.mb_control_bridge.controllers.login.request", fake_request),
            patch("odoo.addons.mb_control_bridge.controllers.login.ensure_db"),
            patch("odoo.addons.mb_control_bridge.controllers.login.time.time", return_value=101),
            patch.object(
                OAuthControllerBase, "signin", return_value=parent_response
            ) as parent_signin,
        ):
            result = MBCodeFlowController.signin.original_endpoint(
                MBCodeFlowController(),
                state=json.dumps({"d": "other-db", "p": 7}),
                access_token="parent-token",
            )
        self.assertIs(result, parent_response)
        parent_signin.assert_called_once_with(
            state=json.dumps({"d": "other-db", "p": 7}), access_token="parent-token"
        )
        self.assertEqual(fake_request.session[ATTEMPT_SESSION_KEY], [other])

    def test_expired_oidc_state_is_pruned_and_rejected_without_parent_fallback(self):
        fake_request = MagicMock()
        fake_request.session = SessionDict(
            {ATTEMPT_SESSION_KEY: [{"state": "stale", "created_at": -200}]}
        )
        fake_request.env.__getitem__.return_value.sudo.return_value.get_param.return_value = "0"
        with (
            patch("odoo.addons.mb_control_bridge.controllers.login.request", fake_request),
            patch("odoo.addons.mb_control_bridge.controllers.login.ensure_db"),
            patch("odoo.addons.mb_control_bridge.controllers.login.time.time", return_value=101),
            patch.object(OAuthControllerBase, "signin", side_effect=AssertionError),
        ):
            result = MBCodeFlowController.signin.original_endpoint(
                MBCodeFlowController(), state="stale", access_token="parent-token"
            )
        self.assertIs(result, fake_request.redirect.return_value)
        fake_request.redirect.assert_called_once_with("/web/login?oauth_error=2", 303)
        self.assertEqual(fake_request.session[ATTEMPT_SESSION_KEY], [])

    def test_oidc_login_does_not_walk_past_a_pending_second_factor(self):
        fake_request = MagicMock()
        fake_request.session = MagicMock()
        user = fake_request.env["res.users"].with_user.return_value.search.return_value
        user.__len__.return_value = 1
        user._mfa_url.return_value = "/web/login/totp"
        with (
            patch("odoo.addons.mb_control_bridge.controllers.login.request", fake_request),
            patch(
                "odoo.addons.mb_control_bridge.controllers.login._get_login_redirect_url",
                return_value="/web/login/totp?redirect=%2Fodoo",
            ),
        ):
            controller = MBCodeFlowController()
            controller._login_existing_user(MagicMock(), "subject", "/odoo")
            fake_request.session.finalize.assert_not_called()
            user._mfa_url.return_value = False
            controller._login_existing_user(MagicMock(), "subject", "/odoo")
            fake_request.session.finalize.assert_called_once()

    def test_implicit_callback_for_configured_provider_fails_closed(self):
        fake_request = MagicMock()
        fake_request.session = SessionDict({})
        fake_request.env.__getitem__.return_value.sudo.return_value.get_param.return_value = "42"
        redirect = MagicMock()
        fake_request.redirect.return_value = redirect
        with (
            patch("odoo.addons.mb_control_bridge.controllers.login.request", fake_request),
            patch("odoo.addons.mb_control_bridge.controllers.login.ensure_db"),
            patch.object(OAuthControllerBase, "signin", side_effect=AssertionError),
        ):
            result = MBCodeFlowController.signin.original_endpoint(
                MBCodeFlowController(), state=json.dumps({"p": 42}), access_token="must-not-be-used"
            )
        self.assertIs(result, redirect)

    def test_same_epoch_cannot_change_authority(self):
        self.Users.mb_reconcile_membership(self.membership())
        with self.assertRaises(ValidationError):
            self.Users.mb_reconcile_membership(self.membership(role="owner"))

    def test_owner_can_create_inventory_products(self):
        self.Users.mb_reconcile_membership(self.membership(role="owner"))
        user = self.Users.search([("mb_control_user_id", "=", self.user_id)])

        self.assertTrue(user.has_group("product.group_product_manager"))
        self.assertIsNone(self.env["product.template"].with_user(user).check_access("create"))

    def test_new_epoch_replaces_only_managed_groups_and_can_revoke(self):
        self.Users.mb_reconcile_membership(self.membership())
        user = self.Users.search([("mb_control_user_id", "=", self.user_id)])
        unrelated = self.env.ref("base.group_allow_export")
        user.group_ids = [(4, unrelated.id)]

        self.Users.mb_reconcile_membership(self.membership(epoch=2, active=False))
        user = self.Users.with_context(active_test=False).browse(user.id)
        self.assertFalse(user.active)
        self.assertIn(unrelated, user.group_ids)
        self.assertNotIn(self.env.ref("point_of_sale.group_pos_user"), user.group_ids)

    def test_identity_collision_is_rejected(self):
        self.Users.mb_reconcile_membership(self.membership())
        with self.assertRaises(ValidationError):
            self.Users.mb_reconcile_membership(self.membership(user_id=str(uuid.uuid4()), epoch=2))

    def test_erasure_replay_anonymizes_identity_and_is_idempotent(self):
        self.company.mb_control_workshop_id = self.workshop_id
        self.Users.mb_reconcile_membership(self.membership())
        user = self.Users.search([("mb_control_user_id", "=", self.user_id)])
        partner = user.partner_id
        subject_key = str(uuid.uuid4())
        payload = {
            "workshop_id": self.workshop_id,
            "user_id": self.user_id,
            "subject_key": subject_key,
        }

        first = self.Users.mb_replay_erasure(payload)
        replay = self.Users.mb_replay_erasure(payload)
        user = self.Users.with_context(active_test=False).browse(user.id)

        self.assertTrue(first["applied"])
        self.assertTrue(replay["already_erased"])
        self.assertFalse(user.active)
        self.assertFalse(user.mb_control_user_id)
        self.assertFalse(user.mb_rauthy_subject)
        self.assertEqual(user.login, f"erased+{subject_key}@invalid")
        self.assertFalse(partner.email)
        self.assertFalse(partner.phone)

    def test_privacy_export_is_tenant_bound_and_includes_related_attachments(self):
        self.company.mb_control_workshop_id = self.workshop_id
        self.Users.mb_reconcile_membership(self.membership())
        user = self.Users.search([("mb_control_user_id", "=", self.user_id)])
        attachments = self.env["ir.attachment"].sudo()
        attachments.create(
            {
                "name": "subject-proof.txt",
                "res_model": "res.partner",
                "res_id": user.partner_id.id,
                "type": "binary",
                "datas": base64.b64encode(b"subject content"),
                "mimetype": "text/plain",
            }
        )
        unrelated = self.env["res.partner"].sudo().create({"name": "Unrelated"})
        attachments.create(
            {
                "name": "unrelated.txt",
                "res_model": "res.partner",
                "res_id": unrelated.id,
                "type": "binary",
                "datas": base64.b64encode(b"must not leak"),
                "mimetype": "text/plain",
            }
        )

        result = self.Users.mb_export_personal_data(
            {
                "workshop_id": self.workshop_id,
                "user_id": self.user_id,
            }
        )

        self.assertTrue(result["found"])
        self.assertEqual(result["user_id"], self.user_id)
        names = {item["name"] for item in result["attachments"]}
        self.assertIn("subject-proof.txt", names)
        self.assertNotIn("unrelated.txt", names)
        with self.assertRaises(ValidationError):
            self.Users.mb_export_personal_data(
                {
                    "workshop_id": str(uuid.uuid4()),
                    "user_id": self.user_id,
                }
            )

    def test_entitlements_are_monotonic(self):
        payload = {
            "workshop_id": self.workshop_id,
            "version": 1,
            "plan": "studio",
            "status": "active",
            "limits": {"azure_pages_month": 100},
            "signature": "fixture-signature",
        }
        self.assertTrue(self.company.mb_apply_entitlement(payload)["applied"])
        self.assertFalse(self.company.mb_apply_entitlement(payload)["applied"])
        with self.assertRaises(ValidationError):
            self.company.mb_apply_entitlement(dict(payload, plan="other"))

    def test_operation_key_cannot_be_reused_for_another_payload(self):
        receipts = self.env["mb.control.operation.receipt"].sudo()
        receipts.record("membership:test", "membership.reconcile", "abc", {"ok": True})
        self.assertTrue(receipts.for_replay("membership:test", "membership.reconcile", "abc"))
        with self.assertRaises(ValidationError):
            receipts.for_replay("membership:test", "membership.reconcile", "def")

    def test_failed_atomic_operation_rolls_back_and_can_be_retried(self):
        receipts = self.env["mb.control.operation.receipt"].sudo()
        operation_key = f"atomic:{uuid.uuid4()}"
        marker_name = f"Atomic marker {uuid.uuid4()}"

        def fail_after_write():
            self.env["res.partner"].sudo().create({"name": marker_name})
            raise ValidationError("late failure")

        with self.assertRaisesRegex(ValidationError, "late failure"):
            receipts._execute_once(
                operation_key,
                "test.atomic",
                "digest",
                fail_after_write,
            )
        self.assertFalse(self.env["res.partner"].sudo().search([("name", "=", marker_name)]))
        self.assertFalse(receipts.for_replay(operation_key, "test.atomic", "digest"))

        action = MagicMock(
            side_effect=lambda: {
                "partner_id": self.env["res.partner"].sudo().create({"name": marker_name}).id
            }
        )
        result = receipts._execute_once(operation_key, "test.atomic", "digest", action)
        replay = receipts._execute_once(operation_key, "test.atomic", "digest", action)

        self.assertEqual(replay, result)
        self.assertEqual(action.call_count, 1)
        self.assertEqual(
            self.env["res.partner"].sudo().search_count([("name", "=", marker_name)]), 1
        )
        self.assertTrue(receipts.for_replay(operation_key, "test.atomic", "digest"))

    def test_module_catalog_rejects_arbitrary_odoo_modules(self):
        self.company.mb_control_workshop_id = self.workshop_id
        self.assertEqual(
            self.company.mb_expected_module_bundle("shop-catalogue-import"),
            ("mb_shop_import",),
        )

        with self.assertRaises(ValidationError):
            self.company.mb_enable_module_bundle(
                {
                    "workshop_id": self.workshop_id,
                    "module_key": "system",
                    "modules": ["base"],
                }
            )

    def test_module_enable_is_scheduled_without_immediate_registry_rebuild(self):
        self.company.mb_control_workshop_id = self.workshop_id
        module = (
            self.env["ir.module.module"]
            .sudo()
            .search(
                [
                    ("name", "=", "mb_ceramics_firing"),
                ],
                limit=1,
            )
        )
        # Simulate the lifecycle state this endpoint handles. The addon may
        # already be installed when the full repository suite runs.
        module.write({"state": "uninstalled"})
        self.assertEqual(module.state, "uninstalled")

        with (
            patch.object(
                IrModuleModule,
                "button_install",
                autospec=True,
            ) as button_install,
            patch.object(
                IrModuleModule,
                "button_immediate_install",
                autospec=True,
            ) as immediate_install,
        ):
            result = self.company.mb_enable_module_bundle(
                {
                    "workshop_id": self.workshop_id,
                    "module_key": "firings",
                    "modules": ["mb_ceramics_firing"],
                }
            )

        button_install.assert_called_once()
        immediate_install.assert_not_called()
        self.assertTrue(result["applied"])
        self.assertEqual(result["status"], "scheduled")

    def test_module_restriction_blocks_writes_and_retains_historical_reads(self):
        self.company.mb_control_workshop_id = self.workshop_id
        owned_models = (
            self.env["ir.model.data"]
            .sudo()
            .search([("module", "=", "mb_ceramics_firing"), ("model", "=", "ir.model")])
        )
        if not owned_models:
            self.skipTest("the post-install firing models are not loaded")
        payload = {
            "workshop_id": self.workshop_id,
            "module_key": "firings",
            "modules": ["mb_ceramics_firing"],
            "reason": "entitlement_inactive",
        }
        first = self.company.mb_restrict_module_bundle(payload)
        replay = self.company.mb_restrict_module_bundle(payload)
        policy = (
            self.env["mb.control.capability.policy"]
            .sudo()
            .search([("workshop_id", "=", self.workshop_id), ("module_key", "=", "firings")])
        )

        self.assertTrue(first["applied"])
        self.assertFalse(replay["applied"])
        self.assertTrue(first["write_blocked"])
        self.assertTrue(first["historical_read_retained"])
        self.assertTrue(policy.rule_ids)
        self.assertTrue(all(policy.rule_ids.mapped("global")))
        self.assertFalse(any(policy.rule_ids.mapped("perm_read")))
        self.assertTrue(all(policy.rule_ids.mapped("perm_write")))
        self.assertTrue(all(policy.rule_ids.mapped("perm_create")))
        self.assertTrue(all(policy.rule_ids.mapped("perm_unlink")))
        rule_ids = policy.rule_ids.ids

        enabled = self.company.mb_enable_module_bundle(
            {
                "workshop_id": self.workshop_id,
                "module_key": "firings",
                "modules": ["mb_ceramics_firing"],
            }
        )
        self.assertTrue(enabled["restriction_removed"])
        self.assertFalse(policy.exists())
        self.assertFalse(self.env["ir.rule"].sudo().browse(rule_ids).exists())
