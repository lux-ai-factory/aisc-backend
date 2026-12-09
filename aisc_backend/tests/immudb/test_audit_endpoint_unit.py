"""
UNIT tests for the /audit endpoint (aisc_backend.routers.audit) — NO live services.

ninja TestClient(audit_router) with clerk.write_event mocked. AUTH_ENABLED is False in tests (dev bypass),
so even a MISSING Authorization header passes (Keycloak-less mode: KeycloakAuth.__call__ lets
header-less requests through when verification is disabled) and request.auth becomes True
-> actor = "unknown". Callers that do have a token still forward it; it just isn't verified.

We assert the BODY maps to the clerk call and that identity is NEVER taken from the body.

Run:  uv run manage.py test aisc_backend.tests.immudb.test_audit_endpoint_unit
"""
import unittest.mock as mock

from django.test import SimpleTestCase
from ninja.testing import TestClient

from aisc_backend.routers.audit import router as audit_router, AuditEventIn
from aisc_backend.auth import keycloak as kc_auth

AUTH = {"Authorization": "Bearer dummy"}   # header must be present; not verified when AUTH_ENABLED=False


class AuditEndpointUnitTest(SimpleTestCase):
    def setUp(self):
        # Pin AUTH_ENABLED False so the dummy token bypasses verification REGARDLESS of the ambient
        # env (the full regression run sets AUTH_ENABLED=true) -> deterministic unit test.
        self.ap = mock.patch.object(kc_auth, 'AUTH_ENABLED', False)
        self.ap.start(); self.addCleanup(self.ap.stop)
        self.client = TestClient(audit_router)
        self.p = mock.patch("aisc_backend.routers.audit.clerk")
        self.mock_clerk = self.p.start()
        self.addCleanup(self.p.stop)

    def test_post_audit_delegates_body_to_clerk(self):
        resp = self.client.post("", json={
            "action": "answer", "resource_type": "checklist", "resource_id": "chk-3",
            "source_app": "controls", "metadata": {"submission": 45, "q": "Q3"}, "outcome": "ok",
        }, headers=AUTH)
        self.assertEqual(resp.status_code, 200)
        self.mock_clerk.write_event.assert_called_once()
        kw = self.mock_clerk.write_event.call_args.kwargs
        self.assertEqual(kw["action"], "answer")
        self.assertEqual(kw["resource_type"], "checklist")
        self.assertEqual(kw["resource_id"], "chk-3")
        self.assertEqual(kw["source_app"], "controls")
        self.assertEqual(kw["metadata"], {"submission": 45, "q": "Q3"})
        self.assertEqual(kw["outcome"], "ok")

    def test_actor_is_not_taken_from_body(self):
        self.client.post("", json={"action": "x", "resource_type": "y", "source_app": "controls",
                                   "actor": "hacker"}, headers=AUTH)
        kw = self.mock_clerk.write_event.call_args.kwargs
        self.assertNotEqual(kw["actor"], "hacker")   # never trusts the body's actor

    def test_schema_has_no_actor_field(self):
        self.assertNotIn("actor", AuditEventIn.model_fields)     # input contract excludes actor by design
        self.assertNotIn("source_ip", AuditEventIn.model_fields) # nor source_ip — server-derived

    def test_metadata_and_outcome_default(self):
        resp = self.client.post("", json={"action": "generate", "resource_type": "systemcard",
                                          "source_app": "qualification"}, headers=AUTH)
        self.assertEqual(resp.status_code, 200)
        kw = self.mock_clerk.write_event.call_args.kwargs
        self.assertEqual(kw["metadata"], {})
        self.assertEqual(kw["outcome"], "ok")

    def test_missing_token_allowed_when_auth_disabled(self):
        # No Authorization header at all + AUTH_ENABLED False (Keycloak-less mode)
        # -> KeycloakAuth.__call__ lets it through; actor falls back to "unknown".
        resp = self.client.post("", json={"action": "x", "resource_type": "y", "source_app": "controls"})
        self.assertEqual(resp.status_code, 200)
        kw = self.mock_clerk.write_event.call_args.kwargs
        self.assertEqual(kw["actor"], "unknown")

    def test_missing_token_rejected_when_auth_enabled(self):
        # No Authorization header at all + AUTH_ENABLED True -> still 401
        # (delegated to ninja's HttpBearer).
        with mock.patch.object(kc_auth, 'AUTH_ENABLED', True):
            resp = self.client.post("", json={"action": "x", "resource_type": "y",
                                              "source_app": "controls"})
        self.assertEqual(resp.status_code, 401)

    def test_get_audit_returns_verify_and_events(self):
        # GET /audit is admin-gated; with AUTH_ENABLED pinned False, require_role bypasses -> allowed.
        self.mock_clerk.verify.return_value = True
        self.mock_clerk.list_events.return_value = [{"id": 1, "summary": "x did y"}]
        resp = self.client.get("?limit=5", headers=AUTH)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["verified"], True)
        self.assertEqual(body["events"], [{"id": 1, "summary": "x did y"}])
        self.mock_clerk.list_events.assert_called_once_with(limit=5, offset=0)
        self.mock_clerk.verify.assert_called_once()
