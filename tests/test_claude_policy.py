"""Offline tests for strict Claude standing-policy preparation.

Every case uses a synthetic temporary path. No test launches a child process,
contacts a network endpoint, reads a credential or profile, or changes any
repository guard.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain.claude_policy import (
    MAX_POLICY_BYTES,
    POLICY_VERSION,
    ClaudePolicyError,
    PolicyIdentity,
    PolicyRecord,
    PreparedBinding,
    RequestedBinding,
    StandingPolicy,
    canonical_https_endpoint,
    canonical_local_endpoint,
    load_standing_policy,
    prepare_binding,
)


def policy_dict(records: list[dict[str, object]] | None = None) -> dict[str, object]:
    if records is None:
        records = [
            {
                "model": "claude-sonnet-4-5",
                "provider": "anthropic",
                "endpoint": "https://api.example.com/v1",
            }
        ]
    return {"version": 1, "records": records}


def toml_text() -> str:
    return (
        "version = 1\n"
        "[[records]]\n"
        'model = "claude-sonnet-4-5"\n'
        'provider = "anthropic"\n'
        'endpoint = "https://api.example.com/v1"\n'
        'project = "/tmp/synthetic-project"\n'
    )


class PolicyCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.project = self.base / "project"
        self.project.mkdir()

    def write_json(self, data: object, name: str = "policy.json") -> Path:
        path = self.base / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def write_text(self, text: str, name: str = "policy.toml") -> Path:
        path = self.base / name
        path.write_text(text, encoding="utf-8")
        return path

    def assert_refused(self, callable_: object, *args: object, **kwargs: object) -> str:
        with self.assertRaises(ClaudePolicyError) as caught:
            callable_(*args, **kwargs)
        return str(caught.exception)


class ValidPolicyTests(PolicyCase):
    def test_json_policy_parses_with_exact_digest_and_identity(self) -> None:
        path = self.write_json(policy_dict())
        raw = path.read_bytes()
        policy = load_standing_policy(path)

        self.assertEqual(policy.version, POLICY_VERSION)
        self.assertEqual(policy.path, str(path.absolute()))
        self.assertEqual(policy.digest, hashlib.sha256(raw).hexdigest())
        self.assertEqual(policy.records, (
            PolicyRecord(
                model="claude-sonnet-4-5",
                provider="anthropic",
                endpoint="https://api.example.com/v1",
            ),
        ))
        self.assertEqual(policy.identity.path, policy.path)
        self.assertEqual(policy.identity.size, len(raw))
        self.assertIsInstance(policy.identity, PolicyIdentity)
        policy.revalidate()

    def test_toml_policy_parses_optional_project_scope(self) -> None:
        path = self.write_text(toml_text())
        policy = load_standing_policy(path)

        self.assertEqual(len(policy.records), 1)
        record = policy.records[0]
        self.assertEqual(record.model, "claude-sonnet-4-5")
        self.assertEqual(record.provider, "anthropic")
        self.assertEqual(record.endpoint, "https://api.example.com/v1")
        self.assertEqual(record.project, "/tmp/synthetic-project")

    def test_project_path_with_spaces_matches_scoped_and_unscoped(self) -> None:
        project = self.base / "project with spaces" / "nested dir"
        project.mkdir(parents=True)
        scoped_path = self.write_json(policy_dict([{
            "model": "claude-sonnet-4-5",
            "provider": "anthropic",
            "endpoint": "https://api.example.com/v1",
            "project": str(project),
        }]), "spaced-scoped.json")
        policy = load_standing_policy(scoped_path)
        request = RequestedBinding(
            model="claude-sonnet-4-5",
            provider="anthropic",
            endpoint="https://api.example.com/v1",
            project=str(project),
        )
        prepare_binding(policy, request).revalidate()

        for other in (
            str(self.base / "projectwith spaces"),
            str(self.base / "project  with spaces"),
        ):
            with self.subTest(other=other):
                self.assert_refused(
                    prepare_binding,
                    policy,
                    RequestedBinding(
                        model="claude-sonnet-4-5",
                        provider="anthropic",
                        endpoint="https://api.example.com/v1",
                        project=other,
                    ),
                )
        self.assert_refused(
            RequestedBinding,
            model="claude-sonnet-4-5",
            provider="anthropic",
            endpoint="https://api.example.com/v1",
            project=str(project) + "/",
        )

        unscoped_path = self.write_json(policy_dict(), "spaced-unscoped.json")
        unscoped = load_standing_policy(unscoped_path)
        prepare_binding(unscoped, request).revalidate()

    def test_manifest_has_pins_and_binding_without_ready_flags(self) -> None:
        path = self.write_json(policy_dict())
        policy = load_standing_policy(path)
        requested = RequestedBinding(
            model="claude-sonnet-4-5",
            provider="anthropic",
            endpoint="https://api.example.com/v1",
        )
        prepared = prepare_binding(policy, requested)

        policy_manifest = policy.manifest()
        self.assertEqual(policy_manifest["digest"], policy.digest)
        self.assertEqual(policy_manifest["version"], 1)
        self.assertEqual(policy_manifest["identity"], policy.identity.manifest())
        self.assertEqual(policy_manifest["records"], [
            {
                "model": "claude-sonnet-4-5",
                "provider": "anthropic",
                "endpoint": "https://api.example.com/v1",
                "project": None,
                "transport": "https",
            }
        ])
        binding_manifest = prepared.manifest()
        self.assertEqual(binding_manifest["policy_digest"], policy.digest)
        self.assertEqual(binding_manifest["requested"]["model"], "claude-sonnet-4-5")
        for key in ("ready", "authorized", "dispatch_ready", "dispatch_authorized"):
            self.assertNotIn(key, policy_manifest)
            self.assertNotIn(key, binding_manifest)
        for attribute in (
            "ready",
            "authorized",
            "dispatch_ready",
            "dispatch_authorized",
            "can_dispatch",
        ):
            self.assertFalse(hasattr(prepared, attribute))
            self.assertFalse(hasattr(policy, attribute))
        self.assertIsInstance(prepared, PreparedBinding)

    def test_canonical_endpoint_forms(self) -> None:
        self.assertEqual(
            canonical_https_endpoint("https://API.Example.COM:443/v1"),
            "https://api.example.com/v1",
        )
        self.assertEqual(
            canonical_https_endpoint("https://127.0.0.1:8443/v1"),
            "https://127.0.0.1:8443/v1",
        )
        self.assertEqual(
            canonical_https_endpoint("https://[2001:DB8::1]:443/v1"),
            "https://[2001:db8::1]/v1",
        )
        self.assertEqual(
            canonical_https_endpoint("https://api.example.com"),
            "https://api.example.com",
        )

    def test_exact_record_binding_and_exact_mapping(self) -> None:
        path = self.write_json(policy_dict([
            {
                "model": "claude-sonnet-4-5",
                "provider": "anthropic",
                "endpoint": "https://api.example.com/v1",
            },
            {
                "model": "claude-opus-4-5",
                "provider": "bedrock",
                "endpoint": "https://bedrock.example.com/v1",
            },
        ]))
        policy = load_standing_policy(path)

        prepared = prepare_binding(policy, RequestedBinding(
            model="claude-sonnet-4-5",
            provider="anthropic",
            endpoint="https://API.EXAMPLE.COM:443/v1",
        ))
        self.assertEqual(prepared.policy_digest, policy.digest)
        self.assertEqual(prepared.requested.endpoint, "https://api.example.com/v1")
        prepared.revalidate()

        # Mixing fields from two records must not form a Cartesian product.
        mismatches = [
            ("claude-sonnet-4-5", "bedrock", "https://api.example.com/v1"),
            ("claude-sonnet-4-5", "anthropic", "https://bedrock.example.com/v1"),
            ("claude-opus-4-5", "anthropic", "https://api.example.com/v1"),
            ("claude-opus-4-5", "bedrock", "https://api.example.com/v1"),
            ("claude-sonnet-4-5", "anthropic", "https://bedrock.example.com/v1"),
            ("other", "anthropic", "https://api.example.com/v1"),
        ]
        for model, provider, endpoint in mismatches:
            with self.subTest(model=model, provider=provider, endpoint=endpoint):
                self.assert_refused(
                    prepare_binding,
                    policy,
                    RequestedBinding(model=model, provider=provider, endpoint=endpoint),
                )

    def test_project_scope_is_exact_and_optional(self) -> None:
        scoped = policy_dict([{
            "model": "claude-sonnet-4-5",
            "provider": "anthropic",
            "endpoint": "https://api.example.com/v1",
            "project": str(self.project),
        }])
        scoped_path = self.write_json(scoped, "scoped.json")
        policy = load_standing_policy(scoped_path)
        ok = RequestedBinding(
            model="claude-sonnet-4-5",
            provider="anthropic",
            endpoint="https://api.example.com/v1",
            project=str(self.project),
        )
        prepare_binding(policy, ok).revalidate()
        for project in (None, str(self.base / "other")):
            with self.subTest(project=project):
                self.assert_refused(
                    prepare_binding,
                    policy,
                    RequestedBinding(
                        model="claude-sonnet-4-5",
                        provider="anthropic",
                        endpoint="https://api.example.com/v1",
                        project=project,
                    ),
                )
        self.assert_refused(
            RequestedBinding,
            model="claude-sonnet-4-5",
            provider="anthropic",
            endpoint="https://api.example.com/v1",
            project=str(self.project) + "/",
        )

        unscoped_path = self.write_json(policy_dict(), "unscoped.json")
        unscoped = load_standing_policy(unscoped_path)
        for project in (None, str(self.project)):
            with self.subTest(unscoped_project=project):
                request = RequestedBinding(
                    model="claude-sonnet-4-5",
                    provider="anthropic",
                    endpoint="https://api.example.com/v1",
                    project=project,
                )
                prepare_binding(unscoped, request).revalidate()


class InvalidInputTests(PolicyCase):
    def test_missing_directory_symlink_and_suffix_are_refused(self) -> None:
        missing = self.base / "missing.json"
        self.assert_refused(load_standing_policy, missing)

        directory = self.base / "directory.json"
        directory.mkdir()
        self.assert_refused(load_standing_policy, directory)

        target = self.write_json(policy_dict())
        link = self.base / "link.json"
        link.symlink_to(target)
        self.assert_refused(load_standing_policy, link)

        parent_link = self.base / "linked"
        parent_link.symlink_to(self.base)
        self.assert_refused(load_standing_policy, parent_link / "policy.json")

        wrong_suffix = self.write_text(toml_text(), "policy.yaml")
        self.assert_refused(load_standing_policy, wrong_suffix)
        self.assert_refused(load_standing_policy, str(target))

    def test_malformed_and_non_utf8_files_are_refused(self) -> None:
        cases = [
            ("empty.json", b""),
            ("bad.json", b'{"version": 1,'),
            ("bad.toml", b"version = [\n"),
            ("nonutf8.json", b"\xff\xfe"),
            ("bom.json", b"\xef\xbb\xbf{}"),
            ("duplicate.json", b'{"version": 1, "version": 1, "records": []}'),
            ("nan.json", b'{"version": 1, "records": [], "x": NaN}'),
        ]
        for name, content in cases:
            with self.subTest(name=name):
                path = self.base / name
                path.write_bytes(content)
                self.assert_refused(load_standing_policy, path)

        oversized = self.base / "oversized.json"
        oversized.write_bytes(b" " * (MAX_POLICY_BYTES + 1))
        self.assert_refused(load_standing_policy, oversized)

    def test_nul_path_is_refused_with_controlled_error(self) -> None:
        path = self.write_json(policy_dict())
        nul_path = Path(str(path) + "\x00")
        message = self.assert_refused(load_standing_policy, nul_path)
        self.assertNotIn("\x00", message)

        parent_nul = Path(f"{self.base}\x00{path.name}")
        self.assert_refused(load_standing_policy, parent_nul)

        self.assert_refused(
            PolicyIdentity,
            path="/tmp/policy\x00.json",
            device=1,
            inode=1,
            size=1,
            mode=0o600,
            mtime_ns=1,
            ctime_ns=1,
        )

    def test_project_control_format_and_noncanonical_paths_are_refused(self) -> None:
        bad_projects = [
            "/tmp/project with spaces\t",
            "/tmp/project\nwith spaces",
            "/tmp/project\x00with spaces",
            "/tmp/project\x7f with spaces",
            "/tmp/project\u200bwith spaces",
            "/tmp/project\u202ewith spaces",
            "/tmp/project\ud800 with spaces",
            "/tmp/project\u00a0with spaces",
            "/tmp/project with spaces\\escape",
            "/tmp/project with spaces*",
            "/tmp/project with spaces/../escape",
            "/tmp/./project with spaces",
            "/tmp//project with spaces",
            "/tmp/project with spaces/",
            "relative/project with spaces",
        ]
        for index, project in enumerate(bad_projects):
            with self.subTest(project=project):
                self.assert_refused(
                    PolicyRecord,
                    model="claude-sonnet-4-5",
                    provider="anthropic",
                    endpoint="https://api.example.com/v1",
                    project=project,
                )
                self.assert_refused(
                    RequestedBinding,
                    model="claude-sonnet-4-5",
                    provider="anthropic",
                    endpoint="https://api.example.com/v1",
                    project=project,
                )
                path = self.write_json(
                    {"version": 1, "records": [{
                        "model": "claude-sonnet-4-5",
                        "provider": "anthropic",
                        "endpoint": "https://api.example.com/v1",
                        "project": project,
                    }]},
                    f"bad-project-{index}.json",
                )
                self.assert_refused(load_standing_policy, path)

    def test_missing_required_open_flags_are_refused_before_read(self) -> None:
        path = self.write_json(policy_dict())
        sentinel = object()
        for name in ("O_NOFOLLOW", "O_DIRECTORY"):
            with self.subTest(name=name):
                original = getattr(os, name, sentinel)
                if original is not sentinel:
                    delattr(os, name)
                try:
                    with patch(
                        "projectbrain.claude_policy.os.open",
                        side_effect=AssertionError("opened"),
                    ):
                        message = self.assert_refused(load_standing_policy, path)
                finally:
                    if original is not sentinel:
                        setattr(os, name, original)
                self.assertEqual(
                    message,
                    "standing policy cannot be opened safely on this platform",
                )

    def test_unsupported_dir_fd_and_follow_capabilities_refuse_before_open(
        self,
    ) -> None:
        path = self.write_json(policy_dict())
        dir_fd = set(os.supports_dir_fd)
        follow = set(os.supports_follow_symlinks)
        cases = (
            ("open-dir-fd", dir_fd - {os.open}, follow),
            ("stat-dir-fd", dir_fd - {os.stat}, follow),
            ("stat-follow-symlinks", dir_fd, follow - {os.stat}),
            ("missing-support-sets", None, None),
        )
        for name, supported_dir_fd, supported_follow in cases:
            with self.subTest(name=name):
                with (
                    patch.object(os, "supports_dir_fd", supported_dir_fd),
                    patch.object(
                        os, "supports_follow_symlinks", supported_follow
                    ),
                    patch(
                        "projectbrain.claude_policy.os.open",
                        side_effect=AssertionError("opened"),
                    ),
                ):
                    message = self.assert_refused(load_standing_policy, path)
                self.assertEqual(
                    message,
                    "standing policy cannot be opened safely on this platform",
                )

    def test_not_implemented_open_and_stat_errors_are_translated(self) -> None:
        detail = "synthetic-platform-detail"
        expected = "standing policy cannot be opened safely on this platform"
        path = self.write_json(policy_dict())
        real_open = os.open

        with patch(
            "projectbrain.claude_policy.os.open",
            side_effect=NotImplementedError(detail),
        ) as open_mock:
            message = self.assert_refused(load_standing_policy, path)
        open_mock.assert_called_once()
        self.assertEqual(message, expected)
        self.assertNotIn(detail, message)

        nested = self.base / "nested with spaces"
        nested.mkdir()
        nested_path = self.write_json(
            policy_dict(), "nested with spaces/policy.json"
        )

        def fail_child(name: object, *args: object, **kwargs: object) -> int:
            if name == nested.name:
                raise NotImplementedError(detail)
            return real_open(name, *args, **kwargs)

        with patch(
            "projectbrain.claude_policy.os.open", side_effect=fail_child
        ):
            message = self.assert_refused(load_standing_policy, nested_path)
        self.assertEqual(message, expected)
        self.assertNotIn(detail, message)

        def fail_file(name: object, *args: object, **kwargs: object) -> int:
            if name == path.name:
                raise NotImplementedError(detail)
            return real_open(name, *args, **kwargs)

        with patch(
            "projectbrain.claude_policy.os.open", side_effect=fail_file
        ):
            message = self.assert_refused(load_standing_policy, path)
        self.assertEqual(message, expected)
        self.assertNotIn(detail, message)

        with patch(
            "projectbrain.claude_policy.os.stat",
            side_effect=NotImplementedError(detail),
        ) as stat_mock:
            message = self.assert_refused(load_standing_policy, path)
        stat_mock.assert_called_once()
        self.assertEqual(message, expected)
        self.assertNotIn(detail, message)

    def test_unknown_missing_and_duplicate_schema_fields_are_refused(self) -> None:
        base = policy_dict()
        bad_payloads: list[object] = [
            [],
            {"version": 1},
            {"records": policy_dict()["records"]},
            {"version": 2, "records": policy_dict()["records"]},
            {"version": True, "records": policy_dict()["records"]},
            {"version": "1", "records": policy_dict()["records"]},
            {"version": 1.0, "records": policy_dict()["records"]},
            {"version": 1, "records": "no"},
            {"version": 1, "records": {}},
            {"version": 1, "records": []},
            {**base, "extra": "value"},
            {"version": 1, "records": ["no"]},
            {"version": 1, "records": [{"model": "m", "provider": "p"}]},
            {"version": 1, "records": [{
                "model": "m", "provider": "p",
                "endpoint": "https://api.example.com", "extra": "x",
            }]},
            {"version": 1, "records": [{
                "model": "m", "provider": "p",
                "endpoint": "https://api.example.com", "project": None,
            }]},
            {"version": 1, "records": [{
                "model": "m", "provider": "p",
                "endpoint": "https://api.example.com",
            }, {
                "model": "m", "provider": "p",
                "endpoint": "https://api.example.com",
            }]},
        ]
        for index, payload in enumerate(bad_payloads):
            with self.subTest(index=index):
                path = self.write_json(payload, f"bad-{index}.json")
                self.assert_refused(load_standing_policy, path)

    def test_unsafe_values_are_refused_without_leaking_content(self) -> None:
        secret = "sk-live-supersecret-token"
        bad_records = [
            {"model": "default", "provider": "anthropic",
             "endpoint": "https://api.example.com"},
            {"model": "auto", "provider": "anthropic",
             "endpoint": "https://api.example.com"},
            {"model": "claude*", "provider": "anthropic",
             "endpoint": "https://api.example.com"},
            {"model": "anthropic/claude", "provider": "anthropic",
             "endpoint": "https://api.example.com"},
            {"model": "claude sonnet", "provider": "anthropic",
             "endpoint": "https://api.example.com"},
            {"model": "claude\x00", "provider": "anthropic",
             "endpoint": "https://api.example.com"},
            {"model": "claude-sonnet", "provider": "default",
             "endpoint": "https://api.example.com"},
            {"model": "claude-sonnet", "provider": "any",
             "endpoint": "https://api.example.com"},
            {"model": "claude-sonnet", "provider": "bad/provider",
             "endpoint": "https://api.example.com"},
            {"model": "claude-sonnet", "provider": "anthropic",
             "endpoint": f"https://user:{secret}@api.example.com"},
            {"model": "claude-sonnet", "provider": "anthropic",
             "endpoint": f"https://api.example.com/v1?token={secret}"},
            {"model": "claude-sonnet", "provider": "anthropic",
             "endpoint": "http://api.example.com/v1"},
            {"model": "claude-sonnet", "provider": "anthropic",
             "endpoint": "https://*.example.com/v1"},
            {"model": "claude-sonnet", "provider": "anthropic",
             "endpoint": "https://api.example.com/v1#fragment"},
            {"model": "claude-sonnet", "provider": "anthropic",
             "endpoint": "https://api.example.com/v1/"},
            {"model": "claude-sonnet", "provider": "anthropic",
             "endpoint": "https://api.example.com/v1/../v2"},
            {"model": "claude-sonnet", "provider": "anthropic",
             "endpoint": "https://api.example.com//v1"},
            {"model": "claude-sonnet", "provider": "anthropic",
             "endpoint": "https://api.example.com/%2e%2e/v1"},
            {"model": "claude-sonnet", "provider": "anthropic",
             "endpoint": "https://api.example.com:0443/v1"},
            {"model": "claude-sonnet", "provider": "anthropic",
             "endpoint": "https://api.example.com:99999/v1"},
            {"model": "claude-sonnet", "provider": "anthropic",
             "endpoint": "https://api.example.com\\@evil.example/v1"},
            {"model": "claude-sonnet", "provider": "anthropic",
             "endpoint": "https://api.example.com/v1", "project": "relative"},
            {"model": "claude-sonnet", "provider": "anthropic",
             "endpoint": "https://api.example.com/v1", "project": "/tmp/../escape"},
            {"model": "claude-sonnet", "provider": "anthropic",
             "endpoint": "https://api.example.com/v1", "project": "/tmp/proj*"},
            {"model": "claude-sonnet", "provider": "anthropic",
             "endpoint": "https://api.example.com/v1", "project": "/"},
            {"model": "claude-sonnet", "provider": "anthropic",
             "endpoint": "https://api.example.com/v1", "project": 5},
        ]
        for index, record in enumerate(bad_records):
            with self.subTest(index=index):
                path = self.write_json(
                    {"version": 1, "records": [record]},
                    f"unsafe-{index}.json",
                )
                message = self.assert_refused(load_standing_policy, path)
                self.assertNotIn(secret, message)
                self.assertNotIn("api.example.com", message)

        unknown = self.write_json(
            {**policy_dict(), secret: secret},
            "unknown-secret.json",
        )
        message = self.assert_refused(load_standing_policy, unknown)
        self.assertNotIn(secret, message)

    def test_requested_binding_refuses_unsafe_values(self) -> None:
        kwargs_cases = [
            {"model": "default", "provider": "anthropic",
             "endpoint": "https://api.example.com"},
            {"model": "claude", "provider": "any",
             "endpoint": "https://api.example.com"},
            {"model": "claude", "provider": "anthropic",
             "endpoint": "http://api.example.com"},
            {"model": "claude", "provider": "anthropic",
             "endpoint": "https://user@api.example.com"},
            {"model": "claude", "provider": "anthropic",
             "endpoint": "https://api.example.com?x=1"},
            {"model": "claude", "provider": "anthropic",
             "endpoint": "https://api.example.com", "project": "relative"},
        ]
        for kwargs in kwargs_cases:
            with self.subTest(kwargs=kwargs):
                self.assert_refused(RequestedBinding, **kwargs)
        self.assert_refused(RequestedBinding, model=5, provider="p",
                            endpoint="https://api.example.com")
        self.assert_refused(canonical_https_endpoint, None)
        self.assert_refused(canonical_https_endpoint, "")


class RevalidationTests(PolicyCase):
    def test_changed_replaced_removed_and_tampered_policy_is_refused(self) -> None:
        path = self.write_json(policy_dict())
        policy = load_standing_policy(path)
        request = RequestedBinding(
            model="claude-sonnet-4-5",
            provider="anthropic",
            endpoint="https://api.example.com/v1",
        )
        prepared = prepare_binding(policy, request)

        changed = policy_dict([{
            "model": "claude-opus-4-5",
            "provider": "anthropic",
            "endpoint": "https://api.example.com/v1",
        }])
        path.write_text(json.dumps(changed), encoding="utf-8")
        self.assert_refused(policy.revalidate)
        self.assert_refused(prepared.revalidate)
        self.assert_refused(prepare_binding, policy, request)

    def test_same_content_replacement_breaks_identity_pin(self) -> None:
        path = self.write_json(policy_dict())
        policy = load_standing_policy(path)
        replacement = self.base / "replacement.json"
        replacement.write_text(json.dumps(policy_dict()), encoding="utf-8")
        os.replace(replacement, path)

        self.assert_refused(policy.revalidate)

    def test_in_place_tamper_and_metadata_change_are_refused(self) -> None:
        path = self.write_json(policy_dict())
        policy = load_standing_policy(path)
        before = path.read_bytes()
        tampered = before.replace(
            b"claude-sonnet-4-5", b"claude-sonnet-4-X", 1
        )
        self.assertNotEqual(tampered, before)
        self.assertEqual(len(tampered), len(before))
        path.write_bytes(tampered)
        stat_before = path.stat()
        os.utime(path, ns=(stat_before.st_atime_ns, policy.identity.mtime_ns))
        self.assert_refused(policy.revalidate)

        other = self.write_json(policy_dict(), "other.json")
        other_policy = load_standing_policy(other)
        os.chmod(other, 0o600)
        self.assert_refused(other_policy.revalidate)

    def test_forged_records_with_real_pins_are_refused(self) -> None:
        path = self.write_json(policy_dict())
        policy = load_standing_policy(path)
        genuine = policy.records[0]
        forged_record = PolicyRecord(
            model="claude-opus-4-5",
            provider="anthropic",
            endpoint="https://api.example.com/v1",
        )
        forged_request = RequestedBinding(
            model="claude-opus-4-5",
            provider="anthropic",
            endpoint="https://api.example.com/v1",
        )
        for records in ((forged_record,), (genuine, forged_record)):
            with self.subTest(records=records):
                forged = StandingPolicy(
                    path=policy.path,
                    digest=policy.digest,
                    identity=policy.identity,
                    records=records,
                )
                self.assert_refused(forged.revalidate)
                self.assert_refused(prepare_binding, forged, forged_request)
                self.assert_refused(
                    PreparedBinding(
                        policy=forged,
                        requested=forged_request,
                    ).revalidate
                )

    def test_parent_symlink_swap_is_refused_on_revalidation(self) -> None:
        nested = self.base / "nested"
        nested.mkdir()
        path = nested / "policy.json"
        path.write_text(json.dumps(policy_dict()), encoding="utf-8")
        policy = load_standing_policy(path)

        elsewhere = self.base / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "policy.json").write_bytes(path.read_bytes())
        nested.rename(self.base / "moved")
        nested.symlink_to(elsewhere, target_is_directory=True)
        self.assert_refused(policy.revalidate)

    def test_removed_and_symlinked_policy_are_refused_on_revalidation(self) -> None:
        path = self.write_json(policy_dict())
        policy = load_standing_policy(path)
        path.unlink()
        self.assert_refused(policy.revalidate)

        path = self.write_json(policy_dict(), "second.json")
        policy = load_standing_policy(path)
        target = self.write_text(toml_text(), "target.toml")
        path.unlink()
        path.symlink_to(target)
        self.assert_refused(policy.revalidate)


class SideEffectTests(PolicyCase):
    def test_load_prepare_and_refusal_leave_files_and_cwd_unchanged(self) -> None:
        path = self.write_json(policy_dict())
        other = self.write_text(toml_text(), "other.toml")
        before_bytes = path.read_bytes()
        before_listing = sorted(str(item.relative_to(self.base))
                                for item in self.base.rglob("*"))
        before_other = other.read_bytes()
        before_cwd = Path.cwd()
        before_env = dict(os.environ)

        def forbidden(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("standing policy must not launch or open sockets")

        with patch("subprocess.Popen", side_effect=forbidden), \
                patch("socket.socket", side_effect=forbidden):
            policy = load_standing_policy(path)
            prepared = prepare_binding(policy, RequestedBinding(
                model="claude-sonnet-4-5",
                provider="anthropic",
                endpoint="https://api.example.com/v1",
            ))
            prepared.revalidate()
            self.assert_refused(
                prepare_binding,
                policy,
                RequestedBinding(
                    model="claude-opus-4-5",
                    provider="anthropic",
                    endpoint="https://api.example.com/v1",
                ),
            )
            malformed = self.write_json(
                {"version": 1, "records": [], "secret": "x"},
                "malformed.json",
            )
            self.assert_refused(load_standing_policy, malformed)
            malformed.unlink()

        self.assertEqual(path.read_bytes(), before_bytes)
        self.assertEqual(other.read_bytes(), before_other)
        self.assertEqual(
            sorted(str(item.relative_to(self.base))
                   for item in self.base.rglob("*")),
            before_listing,
        )
        self.assertEqual(Path.cwd(), before_cwd)
        self.assertEqual(dict(os.environ), before_env)

    def test_no_secret_or_policy_values_in_errors(self) -> None:
        secret = "very-secret-value-123"
        path = self.write_json(
            {"version": 1, "records": [{
                "model": "claude-sonnet-4-5",
                "provider": "anthropic",
                "endpoint": f"https://api.example.com/v1?token={secret}",
            }]},
            "secret.json",
        )
        message = self.assert_refused(load_standing_policy, path)
        self.assertNotIn(secret, message)
        self.assertNotIn("claude-sonnet-4-5", message)
        self.assertNotIn("api.example.com", message)

        with self.assertRaises(ClaudePolicyError) as caught:
            prepare_binding(
                load_standing_policy(self.write_json(policy_dict())),
                RequestedBinding(
                    model="claude-opus-4-5",
                    provider="anthropic",
                    endpoint="https://api.example.com/v1",
                ),
            )
        self.assertNotIn("claude-opus-4-5", str(caught.exception))
        self.assertNotIn("api.example.com", str(caught.exception))

    def test_invalid_constructor_objects_and_types_are_refused(self) -> None:
        self.assert_refused(
            PolicyRecord,
            model="claude",
            provider="anthropic",
            endpoint="http://api.example.com",
        )
        self.assert_refused(
            StandingPolicy,
            path="/tmp/policy.json",
            digest="0" * 64,
            identity=PolicyIdentity(
                path="/tmp/policy.json",
                device=1,
                inode=1,
                size=1,
                mode=0o600,
                mtime_ns=1,
                ctime_ns=1,
            ),
            records=(),
        )
        path = self.write_json(policy_dict())
        policy = load_standing_policy(path)
        self.assert_refused(prepare_binding, policy, object())
        self.assert_refused(prepare_binding, object(), object())


class LocalHttpTransportTests(PolicyCase):
    def test_local_http_record_matches_only_its_exact_transport(self) -> None:
        path = self.write_json(policy_dict([{
            "model": "example-local-model",
            "provider": "local",
            "endpoint": "http://10.23.45.67:12345/v1",
            "transport": "local-http",
        }]), "local.json")
        policy = load_standing_policy(path)
        requested = RequestedBinding(
            model="example-local-model",
            provider="local",
            endpoint="http://10.23.45.67:12345/v1",
            transport="local-http",
        )
        prepared = prepare_binding(policy, requested)
        prepared.revalidate()
        self.assertEqual(
            prepared.manifest()["requested"]["transport"], "local-http"
        )
        self.assertEqual(
            policy.manifest()["records"][0]["transport"], "local-http"
        )
        https_request = RequestedBinding(
            model="example-local-model",
            provider="local",
            endpoint="https://10.23.45.67:12345/v1",
            transport="https",
        )
        self.assert_refused(prepare_binding, policy, https_request)
        with self.assertRaises(ClaudePolicyError):
            RequestedBinding(
                model="example-local-model",
                provider="local",
                endpoint="http://10.23.45.67:12345/v1",
                transport="https",
            )
        default_transport = RequestedBinding(
            model="example-local-model",
            provider="local",
            endpoint="https://10.23.45.67:12345/v1",
        )
        self.assert_refused(prepare_binding, policy, default_transport)

    def test_local_http_endpoint_forms_are_bounded(self) -> None:
        self.assertEqual(
            canonical_local_endpoint("http://127.0.0.1:18801/v1"),
            "http://127.0.0.1:18801/v1",
        )
        self.assertEqual(
            canonical_local_endpoint("http://[::1]:12345/v1"),
            "http://[::1]:12345/v1",
        )
        for bad in (
            "http://8.8.8.8:12345/v1",
            "http://example.com:12345/v1",
            "https://10.23.45.67:12345/v1",
            "http://10.23.45.67/v1",
            "http://10.23.45.67:0/v1",
            "http://10.23.45.67:12345/v1?x=1",
            "http://10.23.45.67:12345/v1#f",
            "http://user@10.23.45.67:12345/v1",
            "http://10.23.45.67:12345/../v1",
        ):
            with self.subTest(bad=bad), self.assertRaises(ClaudePolicyError):
                canonical_local_endpoint(bad)
        with self.assertRaises(ClaudePolicyError):
            PolicyRecord(
                model="example-local-model",
                provider="local",
                endpoint="http://10.23.45.67:12345/v1",
            )
        with self.assertRaises(ClaudePolicyError):
            PolicyRecord(
                model="example-local-model",
                provider="local",
                endpoint="http://10.23.45.67:12345/v1",
                transport="plain",
            )
        with self.assertRaises(ClaudePolicyError):
            PolicyRecord(
                model="example-local-model",
                provider="local",
                endpoint="https://10.23.45.67:12345/v1",
                transport="local-http",
            )

    def test_transport_field_type_is_checked(self) -> None:
        policy = load_standing_policy(self.write_json(policy_dict()))
        self.assert_refused(
            load_standing_policy,
            self.write_json(
                policy_dict([{
                    "model": "example-local-model",
                    "provider": "local",
                    "endpoint": "http://10.23.45.67:12345/v1",
                    "transport": 1,
                }]),
                "bad-transport.json",
            ),
        )
        self.assertTrue(policy.records)


if __name__ == "__main__":
    unittest.main()
