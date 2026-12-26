#!/usr/bin/env python3
"""Unit tests for the OpenAI-compatible endpoint toggle and client keys (M10 #47).

Covers the CP module (`openai_endpoint.py`): key minting/hashing, immediate
revocation, fail-closed authorization, audit detail hygiene (no token or digest),
and the portal HTTP surface plus settings-panel markup. No Postgres/Docker.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import unittest
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import audit
import db
import litellm
import openai_endpoint as oe
import stub

ADMIN = {"X-Forwarded-Groups": "admin", "X-Forwarded-User": "matt"}
MEMBER = {"X-Forwarded-Groups": "users", "X-Forwarded-User": "sam"}


class FakeEndpointStore:
    """In-memory stand-in for the endpoint_keys table + toggle setting."""

    def __init__(self, enabled: bool = False) -> None:
        self.enabled = enabled
        self.rows: dict[str, dict] = {}
        self.touched: list[str] = []
        self.setting_writes: list[object] = []
        self.fail_snapshot = False
        self.fail_auth_check = False
        self.fail_set = False

    # db API used by openai_endpoint.py --------------------------------
    def snapshot(self, setting_key: str) -> dict:
        if self.fail_snapshot:
            raise RuntimeError("postgres unavailable")
        keys = [
            {k: row[k] for k in ("id", "label", "prefix", "created_at",
                                 "last_used_at", "request_count")}
            for row in self.rows.values()
            if not row["revoked"]
        ]
        return {"enabled": self.enabled, "keys": keys}

    def auth_check(self, setting_key: str, key_hash: str) -> dict:
        if self.fail_auth_check:
            raise RuntimeError("postgres unavailable")
        if not self.enabled:
            return {"enabled": False, "key_id": None, "revoked_at": None}
        for row in self.rows.values():
            if row["hash"] == key_hash:
                revoked = "2026-12-25T00:00:01Z" if row["revoked"] else None
                return {"enabled": True, "key_id": row["id"], "revoked_at": revoked}
        return {"enabled": True, "key_id": None, "revoked_at": None}

    def insert(self, key_id: str, label: str, digest: str, prefix: str) -> None:
        self.rows[key_id] = {
            "id": key_id,
            "label": label,
            "prefix": prefix,
            "hash": digest,
            "revoked": False,
            "created_at": "2026-12-25T00:10:20Z",
            "last_used_at": None,
            "request_count": 0,
        }

    def revoke(self, key_id: str):
        row = self.rows.get(key_id)
        if not row or row["revoked"]:
            return None
        row["revoked"] = True
        return row["label"]

    def touch(self, key_id: str) -> None:
        self.touched.append(key_id)
        row = self.rows.get(key_id)
        if row is not None:
            row["last_used_at"] = "2026-12-25T01:02:03Z"
            row["request_count"] += 1

    def set_meta(self, key: str, value) -> bool:
        if getattr(self, "fail_set", False):
            return False
        self.setting_writes.append(value)
        if isinstance(value, bool):
            self.enabled = value
            return True
        return False


class EndpointModuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = FakeEndpointStore()
        audit_patch = mock.patch.object(audit, "record")
        audit_patch.start()
        self.addCleanup(audit_patch.stop)
        mapping = {
            "endpoint_snapshot": "snapshot",
            "endpoint_auth_check": "auth_check",
            "endpoint_key_insert": "insert",
            "endpoint_key_revoke": "revoke",
            "endpoint_key_touch": "touch",
        }
        for target, fn_name in mapping.items():
            patcher = mock.patch.object(db, target, side_effect=getattr(self.store, fn_name))
            patcher.start()
            self.addCleanup(patcher.stop)
        meta_patch = mock.patch.object(db, "cp_set_meta", side_effect=self.store.set_meta)
        meta_patch.start()
        self.addCleanup(meta_patch.stop)

    def test_view_reports_toggle_models_and_no_secrets(self) -> None:
        minted = oe.create_key("Hermes on phone", "matt")
        view = oe.view()
        self.assertFalse(view["enabled"])
        self.assertEqual(view["base_path"], oe.BASE_PATH)
        self.assertEqual(view["models"], [litellm.ENTITY_PLAIN, litellm.ENTITY_FILTERED])
        serialized = json.dumps(view)
        self.assertIn("Hermes on phone", serialized)
        # Plaintext token and stored digest must never leave the CP view.
        self.assertNotIn(minted["token"], serialized)
        for row in self.store.rows.values():
            self.assertNotIn(row["hash"], serialized)

    def test_view_reports_a_store_failure_instead_of_silently_disabled(self) -> None:
        self.store.fail_snapshot = True
        view = oe.view()
        self.assertFalse(view["enabled"])
        self.assertEqual(view["keys"], [])
        self.assertTrue(view.get("error"), "the portal needs a reason to show")

    def test_set_enabled_stores_a_real_json_boolean_and_audits(self) -> None:
        with mock.patch.object(audit, "record") as record:
            result = oe.set_enabled(True, actor="matt")
        self.assertEqual(result["state"], "ok")
        self.assertTrue(result["view"]["enabled"])
        self.assertIsInstance(self.store.setting_writes[-1], bool)
        self.assertEqual(record.call_args.args[2], "endpoint.enable")
        detail = record.call_args.args[3]
        self.assertNotIn("token", json.dumps(detail))
        with mock.patch.object(audit, "record") as record:
            oe.set_enabled(False, actor="matt")
        self.assertEqual(record.call_args.args[2], "endpoint.disable")

    def test_set_enabled_rejects_non_booleans(self) -> None:
        for bad in (None, 0, 1, "true", [], {}):
            with self.subTest(bad=bad), mock.patch.object(audit, "record"):
                with self.assertRaises(ValueError):
                    oe.set_enabled(bad, actor="matt")

    def test_set_enabled_store_failure_returns_error_without_audit(self) -> None:
        self.store.fail_set = True
        with mock.patch.object(audit, "record") as record:
            result = oe.set_enabled(True, actor="matt")
        self.assertEqual(result["state"], "error")
        self.assertNotIn("view", result)
        record.assert_not_called()

    def test_create_key_persists_only_a_digest_and_returns_token_once(self) -> None:
        with mock.patch.object(audit, "record") as record:
            result = oe.create_key("  Hermes on phone  ", actor="matt")
        self.assertEqual(result["state"], "ok")
        token = result["token"]
        self.assertTrue(token.startswith(oe.KEY_PREFIX))
        row = self.store.rows[result["key"]["id"]]
        expected_digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        self.assertEqual(row["hash"], expected_digest)
        self.assertNotEqual(row["hash"], token, "plaintext must never be stored")
        self.assertTrue(row["prefix"].startswith(oe.KEY_PREFIX))
        self.assertLess(len(row["prefix"]), len(token), "display prefix leaks the key")
        detail = record.call_args.args[-1]
        self.assertEqual(detail.get("label"), "Hermes on phone")
        self.assertNotIn(token, json.dumps(detail))
        self.assertNotIn(expected_digest, json.dumps(detail))

    def test_create_key_rejects_bad_labels(self) -> None:
        cases = ["", "   ", "x" * (oe.MAX_LABEL + 1), "line\nbreak", "tab\tlabel"]
        with mock.patch.object(audit, "record") as record:
            for label in cases:
                with self.subTest(label=repr(label)):
                    with self.assertRaises(ValueError):
                        oe.create_key(label, actor="matt")
            record.assert_not_called()
        self.assertEqual(self.store.rows, {})

    def test_create_key_store_failure_returns_error_without_audit(self) -> None:
        def fail_insert(*args) -> None:
            raise RuntimeError("postgres unavailable")

        with mock.patch.object(db, "endpoint_key_insert", side_effect=fail_insert), \
                mock.patch.object(audit, "record") as record:
            result = oe.create_key("Hermes on phone", actor="matt")
        self.assertNotEqual(result.get("state"), "ok")
        self.assertEqual(result["reason"], "could not store the key")
        record.assert_not_called()

    def test_revoke_is_immediate_and_unknown_ids_are_not_found(self) -> None:
        self.store.enabled = True
        minted = oe.create_key("Hermes on phone", actor="matt")
        key_id = minted["key"]["id"]
        with mock.patch.object(audit, "record") as record:
            missing = oe.revoke_key("ek-does-not-exist", actor="matt")
            self.assertEqual(missing["state"], "not_found")
            record.assert_not_called()

            revoked = oe.revoke_key(key_id, actor="matt")
            self.assertEqual(revoked["state"], "ok")
            detail = record.call_args.args[-1]
            self.assertEqual(detail.get("label"), "Hermes on phone")
            again = oe.revoke_key(key_id, actor="matt")
            self.assertEqual(again["state"], "not_found")

        # The next request with the revoked key is denied (no verify cache).
        auth = oe.authorize(f"Bearer {minted['token']}")
        self.assertEqual(auth["state"], oe.ERROR_INVALID)

    def test_authorize_malformed_bearer_is_invalid_without_touching_db(self) -> None:
        for header in ("", "   ", "Basic abc", "Bearer", "bearer    "):
            with self.subTest(header=repr(header)):
                result = oe.authorize(header)
                self.assertEqual(result["state"], oe.ERROR_INVALID)

    def test_authorize_fails_closed_when_store_is_down(self) -> None:
        self.store.enabled = True
        minted = oe.create_key("Hermes on phone", actor="matt")
        self.store.fail_auth_check = True
        result = oe.authorize(f"Bearer {minted['token']}")
        self.assertEqual(result["state"], oe.ERROR_UNAVAILABLE)

    def test_authorize_disabled_endpoint_beats_key_lookup(self) -> None:
        minted = oe.create_key("Hermes on phone", actor="matt")
        # toggle is off by default
        result = oe.authorize(f"Bearer {minted['token']}")
        self.assertEqual(result["state"], oe.ERROR_DISABLED)

    def test_authorize_unknown_and_revoked_keys_are_invalid(self) -> None:
        self.store.enabled = True
        with mock.patch.object(audit, "record"):
            minted = oe.create_key("Hermes on phone", actor="matt")
        unknown = oe.authorize(f"Bearer {oe.KEY_PREFIX}nope-nope")
        self.assertEqual(unknown["state"], oe.ERROR_INVALID)
        with mock.patch.object(audit, "record"):
            oe.revoke_key(minted["key"]["id"], actor="matt")
        revoked = oe.authorize(f"Bearer {minted['token']}")
        self.assertEqual(revoked["state"], oe.ERROR_INVALID)

    def test_authorize_valid_key_returns_master_key_and_touches_usage(self) -> None:
        self.store.enabled = True
        with mock.patch.object(audit, "record"):
            minted = oe.create_key("Hermes on phone", actor="matt")
        key_id = minted["key"]["id"]
        master = "unit-test-master-key"
        with mock.patch.object(litellm, "master_key", return_value=master):
            result = oe.authorize(f"Bearer {minted['token']}")
        self.assertEqual(result["state"], "ok")
        self.assertEqual(result["upstream_key"], master)
        self.assertIn(key_id, self.store.touched)
        view = oe.view()
        row = next(k for k in view["keys"] if k["id"] == key_id)
        self.assertEqual(row["request_count"], 1)

    def test_usage_accounting_failure_never_denies_a_valid_request(self) -> None:
        self.store.enabled = True
        with mock.patch.object(audit, "record"):
            minted = oe.create_key("Hermes on phone", actor="matt")
        with mock.patch.object(db, "endpoint_key_touch",
                               side_effect=RuntimeError("disk full")), \
                mock.patch.object(litellm, "master_key", return_value="unit-test-master-key"):
            result = oe.authorize(f"Bearer {minted['token']}")
        self.assertEqual(result["state"], "ok")


class EndpointHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Ephemeral listener on a non-default port: whichever test module imports
        # stub first freezes its 8080 default, and that can collide with a dev box.
        cls.httpd = ThreadingHTTPServer((stub.HOST, 0), stub.Handler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)

    def setUp(self) -> None:
        self.store = FakeEndpointStore()
        audit_patch = mock.patch.object(audit, "record")
        audit_patch.start()
        self.addCleanup(audit_patch.stop)
        for name, fn in (
            ("endpoint_snapshot", "snapshot"),
            ("endpoint_auth_check", "auth_check"),
            ("endpoint_key_insert", "insert"),
            ("endpoint_key_revoke", "revoke"),
            ("endpoint_key_touch", "touch"),
        ):
            patcher = mock.patch.object(db, name, side_effect=getattr(self.store, fn))
            patcher.start()
            self.addCleanup(patcher.stop)
        meta_patch = mock.patch.object(db, "cp_set_meta", side_effect=self.store.set_meta)
        meta_patch.start()
        self.addCleanup(meta_patch.stop)

    def _request(self, path: str, *, method: str = "GET", body: dict | None = None,
                 headers: dict | None = None) -> tuple[int, bytes, dict]:
        hdrs = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        req = Request(
            f"http://{stub.HOST}:{self.port}{path}",
            data=data,
            headers=hdrs,
            method=method,
        )
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers)

    def test_portal_endpoint_view_is_admin_only(self) -> None:
        status, body, _ = self._request("/_lemonseed/api/endpoint", headers=MEMBER)
        self.assertEqual(status, HTTPStatus.FORBIDDEN.value)
        payload = json.loads(body.decode())
        self.assertIn(stub.NEEDS_ADMIN_MARKER, json.dumps(payload))

    def test_portal_endpoint_view_shape_has_url_and_no_secrets(self) -> None:
        status, body, _ = self._request("/_lemonseed/api/endpoint", headers=ADMIN)
        self.assertEqual(status, HTTPStatus.OK.value)
        data = json.loads(body.decode())
        self.assertFalse(data["enabled"])
        self.assertTrue(str(data["url"]).endswith(oe.BASE_PATH))
        self.assertEqual(data["models"], [litellm.ENTITY_PLAIN, litellm.ENTITY_FILTERED])
        self.assertEqual(data["keys"], [])

    def test_toggle_route_admin_only_and_rejects_non_bool(self) -> None:
        status, _, _ = self._request(
            "/_lemonseed/api/endpoint/toggle",
            method="POST", body={"enabled": True}, headers=MEMBER,
        )
        self.assertEqual(status, HTTPStatus.FORBIDDEN.value)
        status, body, _ = self._request(
            "/_lemonseed/api/endpoint/toggle",
            method="POST", body={"enabled": "yes"}, headers=ADMIN,
        )
        self.assertEqual(status, HTTPStatus.BAD_REQUEST.value)
        self.assertIn("detail", json.loads(body.decode()))
        with mock.patch.object(audit, "record"):
            status, body, _ = self._request(
                "/_lemonseed/api/endpoint/toggle",
                method="POST", body={"enabled": True}, headers=ADMIN,
            )
        self.assertEqual(status, HTTPStatus.OK.value)
        data = json.loads(body.decode())
        self.assertTrue(data["enabled"])
        self.assertEqual(self.store.setting_writes[-1], True)

    def test_create_key_returns_token_once_and_view_masks_it(self) -> None:
        with mock.patch.object(audit, "record"):
            status, body, _ = self._request(
                "/_lemonseed/api/endpoint/keys",
                method="POST", body={"label": "Hermes on phone"}, headers=ADMIN,
            )
        self.assertEqual(status, HTTPStatus.CREATED.value)
        data = json.loads(body.decode())
        token = data["token"]
        self.assertTrue(token.startswith(oe.KEY_PREFIX))
        # The same response's refreshed view must not echo the plaintext.
        serialized_view = json.dumps(data)
        self.assertEqual(serialized_view.count(token), 1, "token shown in more than one field")
        status, body, _ = self._request("/_lemonseed/api/endpoint", headers=ADMIN)
        listed = json.loads(body.decode())
        self.assertNotIn(token, json.dumps(listed))
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        self.assertNotIn(digest, json.dumps(listed))
        key_id = data["key"]["id"]
        with mock.patch.object(audit, "record"):
            status, body, _ = self._request(
                f"/_lemonseed/api/endpoint/keys/{key_id}/revoke",
                method="POST", body={}, headers=ADMIN,
            )
        self.assertEqual(status, HTTPStatus.OK.value)
        payload = json.loads(body.decode())
        self.assertEqual(payload["keys"], [])

    def test_revoke_unknown_key_is_not_found(self) -> None:
        status, _, _ = self._request(
            "/_lemonseed/api/endpoint/keys/nope/revoke",
            method="POST", body={}, headers=ADMIN,
        )
        self.assertEqual(status, HTTPStatus.NOT_FOUND.value)

    def test_auth_route_maps_every_denial_to_openai_shaped_error(self) -> None:
        # missing bearer
        status, body, hdrs = self._request("/_lemonseed/api/endpoint-auth")
        self.assertEqual(status, HTTPStatus.UNAUTHORIZED.value)
        self.assertEqual(hdrs.get(oe.DENIAL_HEADER), oe.ERROR_INVALID)
        self.assertEqual(json.loads(body.decode())["error"]["code"], oe.ERROR_INVALID)

        # disabled endpoint with a bearer-shaped header
        status, body, hdrs = self._request(
            "/_lemonseed/api/endpoint-auth",
            headers={"Authorization": f"Bearer {oe.KEY_PREFIX}anything"},
        )
        self.assertEqual(status, HTTPStatus.FORBIDDEN.value)
        self.assertEqual(hdrs.get(oe.DENIAL_HEADER), oe.ERROR_DISABLED)

        # store down -> fail closed
        self.store.enabled = True
        self.store.fail_auth_check = True
        status, body, hdrs = self._request(
            "/_lemonseed/api/endpoint-auth",
            headers={"Authorization": f"Bearer {oe.KEY_PREFIX}anything"},
        )
        self.assertEqual(status, HTTPStatus.SERVICE_UNAVAILABLE.value)
        self.assertEqual(hdrs.get(oe.DENIAL_HEADER), oe.ERROR_UNAVAILABLE)

    def test_auth_route_valid_key_returns_upstream_master_header(self) -> None:
        self.store.enabled = True
        with mock.patch.object(audit, "record"):
            minted = oe.create_key("Hermes on phone", actor="matt")
        master = "unit-test-master-key"
        with mock.patch.object(litellm, "master_key", return_value=master):
            status, body, hdrs = self._request(
                "/_lemonseed/api/endpoint-auth",
                headers={"Authorization": f"Bearer {minted['token']}"},
            )
        self.assertEqual(status, HTTPStatus.OK.value)
        self.assertEqual(hdrs.get(oe.UPSTREAM_KEY_HEADER), master)
        self.assertEqual(body, b"")

    def test_auth_route_is_not_admin_gated_but_needs_the_bearer_key(self) -> None:
        status, _, _ = self._request("/_lemonseed/api/endpoint-auth", headers=MEMBER)
        # member group header is irrelevant to this route; no bearer = invalid.
        self.assertEqual(status, HTTPStatus.UNAUTHORIZED.value)


class EndpointPanelMarkupTests(unittest.TestCase):
    def setUp(self) -> None:
        docker = mock.patch.object(stub.modules, "owui_container_status", return_value=None)
        docker.start()
        self.addCleanup(docker.stop)

    def _html(self, view: dict) -> str:
        import test_control_plane

        snap = dict(test_control_plane._SNAP)
        with mock.patch.object(oe, "view", return_value=view):
            return stub.page_settings_content(snap).decode("utf-8")

    def test_api_panel_exposes_the_toggle_and_keys(self) -> None:
        view = {
            "enabled": True,
            "base_path": oe.BASE_PATH,
            "models": [litellm.ENTITY_PLAIN, litellm.ENTITY_FILTERED],
            "keys": [
                {"id": "ek-abc", "label": "Hermes on phone",
                 "prefix": f"{oe.KEY_PREFIX}abcd…",
                 "created_at": "2026-12-25T00:10:20Z",
                 "last_used_at": None, "request_count": 0},
            ],
            "error": None,
        }
        html = self._html(view)
        for marker in (
            'id="pane-api"',
            "<h2>OpenAI-compatible endpoint</h2>",
            "<h2>Lemonseed API</h2>",
            'id="endpoint-intro">Turn on an OpenAI-compatible API so other apps',
            'id="endpoint-state">enabled<',
            'id="endpoint-url"',
            f"{litellm.ENTITY_PLAIN}",
            f"{litellm.ENTITY_FILTERED}",
            'id="endpoint-toggle">Disable endpoint<',
            'id="endpoint-copy-url">Copy<',
            'class="api-divide"',
            'id="endpoint-key-intro">Keys enable applications to connect to the OpenAI compatible endpoint.',
            '<th scope="col" class="col-wrap">Last used</th>',
            '<td class="col-wrap">never</td>',
            'id="endpoint-create-key">Create key<',
            'data-endpoint-revoke="ek-abc"',
            "Hermes on phone",
        ):
            self.assertIn(marker, html, f"missing {marker!r}")
        # The two boxes are a new rail pane; General keeps its own panels.
        self.assertEqual(len(stub.SETTINGS_TABS), 6)
        panes = re.findall(r'<div class="pane" id="pane-([a-z]+)"', html)
        self.assertIn("general", panes)
        self.assertIn("api", panes)
        # Intro first, endpoint row below it; the toggle sits beside ENABLED in
        # that same right-hand cell.
        self.assertLess(
            html.index("Turn on an OpenAI-compatible API"),
            html.index('id="endpoint-state"'),
        )
        controls = html.split('<div class="owui-actions endpoint-row-controls">', 1)[1].split("</div>", 1)[0]
        self.assertIn('id="endpoint-state"', controls)
        self.assertIn('id="endpoint-toggle"', controls)
        # Models are one per row and each is copyable; keys intro sits below the
        # divider, with a key-list Copy button available on every model.
        self.assertEqual(html.count('class="endpoint-model-line"'), 2)
        for entity in (litellm.ENTITY_PLAIN, litellm.ENTITY_FILTERED):
            self.assertIn(f'data-endpoint-copy="{entity}"', html)
        self.assertLess(html.index('class="api-divide"'), html.index('id="endpoint-key-intro"'))

    def test_panel_disabled_state_copy(self) -> None:
        view = {"enabled": False, "base_path": oe.BASE_PATH,
                "models": [litellm.ENTITY_PLAIN], "keys": [], "error": None}
        html = self._html(view)
        self.assertIn('id="endpoint-state">disabled<', html)
        self.assertIn('id="endpoint-toggle">Enable endpoint<', html)
        self.assertIn("No keys yet.", html)

    def test_endpoint_js_uses_the_portal_dialog_and_never_native_prompts(self) -> None:
        js = stub.ENDPOINT_JS
        self.assertNotIn("window.prompt", js)
        self.assertNotIn("alert(", js)
        self.assertNotIn("confirm(", js)
        self.assertIn("dialogPrompt(", js)
        self.assertIn("dialogConfirm(", js)
        # A minted key must be shown in a read-only field, never logged; the
        # dialog offers the hardware-password-style copy control and falls back
        # to execCommand because *.local is plain HTTP (no secure clipboard).
        self.assertIn("readOnly = true", js)
        self.assertIn("Copy to clipboard", js)
        self.assertIn("execCommand('copy')", js)
        self.assertIn("data-endpoint-copy", js)
        self.assertIn("endpointCopied(copyUrlBtn", js)


if __name__ == "__main__":
    unittest.main()
