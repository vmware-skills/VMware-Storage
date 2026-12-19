"""Native S3 signing, scope, XML safety and legacy Policy isolation."""

import hashlib
import hmac
import importlib
import json
from datetime import datetime, timezone

import httpx
import pytest
from typer.testing import CliRunner

from vmware_storage import object_store as s

XML = "<ListAllMyBucketsResult><Buckets><Bucket><Name>bucket-one</Name><CreationDate>2026-01-01T00:00:00Z</CreationDate></Bucket></Buckets><Owner><ID>owner-one</ID></Owner></ListAllMyBucketsResult>"  # noqa: E501 — literal XML/signature fixture


@pytest.fixture
def wire(monkeypatch):
    calls = []
    responses = []
    original = httpx.Client

    def handler(request):
        calls.append(request)
        status, body = responses.pop(0) if responses else (200, XML)
        return httpx.Response(status, content=body.encode())

    monkeypatch.setattr(
        s.httpx, "Client", lambda **kw: original(**kw, transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(
        s,
        "object_store_targets",
        lambda: {
            "store": s.ObjectStoreTarget(
                "store.test", "TEST_S3_ACCESS", "TEST_S3_SECRET", environment="lab"
            )
        },
    )
    monkeypatch.setenv("TEST_S3_ACCESS", "EXPLICIT_TEST_ACCESS")
    monkeypatch.setenv("TEST_S3_SECRET", "TEST_SECRET_NEVER_LOG")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "UNWANTED_DEFAULT")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "UNWANTED_DEFAULT_SECRET")
    from types import SimpleNamespace

    monkeypatch.setattr(
        s, "datetime", SimpleNamespace(now=lambda tz: datetime(2026, 12, 17, tzinfo=timezone.utc))
    )
    return calls, responses


def test_sigv4_matches_independent_hmac_and_does_not_use_default_identity(wire):
    calls, _ = wire
    result = s.list_buckets("store")
    request = calls[0]
    empty = hashlib.sha256(b"").hexdigest()
    headers = f"host:store.test\nx-amz-content-sha256:{empty}\nx-amz-date:20261217T000000Z\n"
    signed = "host;x-amz-content-sha256;x-amz-date"
    canonical = "\n".join(["GET", "/", "max-buckets=50", headers, signed, empty])
    scope = "20261217/default/s3/aws4_request"
    string = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            "20261217T000000Z",
            scope,
            hashlib.sha256(canonical.encode()).hexdigest(),
        ]
    )
    key = b"AWS4TEST_SECRET_NEVER_LOG"
    for value in ["20261217", "default", "s3", "aws4_request"]:
        key = hmac.new(key, value.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, string.encode(), hashlib.sha256).hexdigest()
    assert (
        request.headers["authorization"]
        == f"AWS4-HMAC-SHA256 Credential=EXPLICIT_TEST_ACCESS/{scope}, SignedHeaders={signed}, Signature={signature}"  # noqa: E501 — literal XML/signature fixture
    )
    assert request.url.host == "store.test" and request.method == "GET"
    assert result["scope"] == "caller_owned_buckets_on_configured_instance"
    assert result["owner_id"] == "owner-one" and result["total"] is None
    assert "SECRET" not in json.dumps(result)


def test_opaque_continuation_and_prefix_are_encoded_without_changing_origin(wire):
    calls, replies = wire
    token = "opaque+/=& value"
    replies += [
        (
            200,
            XML.replace(
                "</ListAllMyBucketsResult>",
                "<ContinuationToken>opaque+/=&amp; value</ContinuationToken></ListAllMyBucketsResult>",  # noqa: E501 — literal XML/signature fixture
            ),
        ),
        (200, XML),
    ]
    page = s.list_buckets("store", limit=1, prefix="buck")
    assert page["next_token"] == token and page["truncated"]
    final = s.list_buckets("store", limit=1, continuation_token=token, prefix="buck")
    assert calls[1].url.params["continuation-token"] == token
    assert "%20" in str(calls[1].url) and "%2B" in str(calls[1].url)
    assert calls[1].url.host == "store.test" and final["next_token"] is None


@pytest.mark.parametrize("status", [301, 307, 401, 403, 404, 500])
def test_errors_never_follow_redirect_retry_or_leak(wire, status, caplog):
    calls, replies = wire
    replies.append((status, "<Error><Message>SERVER_SECRET_MARKER</Message></Error>"))
    with pytest.raises(s.ObjectStoreError) as error:
        s.list_buckets("store")
    assert error.value.status_code == status and len(calls) == 1
    assert "SERVER_SECRET" not in str(error.value) + caplog.text
    assert "TEST_SECRET" not in str(error.value) + caplog.text


@pytest.mark.parametrize(
    "body",
    [
        "bad xml",
        '<!DOCTYPE x [<!ENTITY xx SYSTEM "file:///etc/passwd">]><ListAllMyBucketsResult>&xx;</ListAllMyBucketsResult>',  # noqa: E501 — literal XML/signature fixture
        "<Error/>",
        "<ListAllMyBucketsResult><Buckets/></ListAllMyBucketsResult>",
        XML.replace("<Name>bucket-one</Name>", ""),
        XML.replace("</ListAllMyBucketsResult>", "<ContinuationToken/></ListAllMyBucketsResult>"),
    ],
)
def test_xml_incomplete_or_entity_payload_is_rejected(wire, body):
    wire[1].append((200, body))
    with pytest.raises(s.ObjectStoreError):
        s.list_buckets("store")


def test_empty_namespaced_page_and_repeated_token(wire):
    wire[1].append(
        (
            200,
            '<ListAllMyBucketsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Buckets/><Owner><ID>owner</ID></Owner></ListAllMyBucketsResult>',  # noqa: E501 — literal XML/signature fixture
        )
    )
    assert s.list_buckets("store")["returned"] == 0
    wire[1].append(
        (
            200,
            XML.replace(
                "</ListAllMyBucketsResult>",
                "<ContinuationToken>same</ContinuationToken></ListAllMyBucketsResult>",
            ),
        )
    )
    with pytest.raises(s.ObjectStoreError, match="repeated"):
        s.list_buckets("store", continuation_token="same")


def test_head_owner_header_and_failed_existence_unknown(wire):
    calls, replies = wire
    result = s.bucket_access("store", "bucket-one", "owner-one")
    assert result["accessible"] is True and calls[0].method == "HEAD"
    assert calls[0].headers["x-amz-expected-bucket-owner"] == "owner-one"
    replies.append((403, "SERVER_SECRET"))
    with pytest.raises(s.ObjectStoreError, match="existence is unknown"):
        s.bucket_access("store", "bucket-one", "wrong-owner")
    assert len(calls) == 2


def test_rotation_and_missing_explicit_key_do_not_fall_back(wire, monkeypatch):
    s.list_buckets("store")
    monkeypatch.setenv("TEST_S3_ACCESS", "ROTATED_TEST_ACCESS")
    monkeypatch.setenv("TEST_S3_SECRET", "ROTATED_TEST_SECRET")
    s.list_buckets("store")
    assert "ROTATED_TEST_ACCESS" in wire[0][1].headers["authorization"]
    monkeypatch.delenv("TEST_S3_SECRET")
    with pytest.raises(OSError):
        s.list_buckets("store")
    assert len(wire[0]) == 2


@pytest.mark.parametrize("bucket", ["../outside", "BUCKET", "a", "192.168.1.1", "a..b"])
def test_invalid_names_do_not_sign_or_send(wire, bucket):
    with pytest.raises(s.ObjectStoreError):
        s.bucket_access("store", bucket)
    assert wire[0] == []


def test_legacy_scope_survives_invalid_store_configuration(tmp_path, monkeypatch):
    from vmware_policy.policy import PolicyDenied, PolicyEngine

    from vmware_storage import policy_environment as pe
    from vmware_storage import policy_roles as pr
    from vmware_storage.config import load_config

    path = tmp_path / "config.yaml"
    path.write_text(
        "targets:\n  - name: prod\n    host: vc.test\n    username: user\n    environment: production\nobject_store_targets: [invalid]\n",  # noqa: E501 — literal XML/signature fixture
        encoding="utf-8",
    )
    monkeypatch.setenv("VMWARE_STORAGE_CONFIG", str(path))
    cfg = load_config(path)
    monkeypatch.setattr(pe, "_cached_config", lambda: cfg)
    monkeypatch.setattr(pr, "_connection_config", lambda: cfg)
    s.object_store_targets.cache_clear()
    try:
        assert (
            pe._environment_for("prod") == "production"
            and pe._environment_for(None) == "production"
        )
        assert pr._target_name("prod") == "prod" and pr._target_name(None) == "prod"
        rules = tmp_path / "rules.yaml"
        rules.write_text(
            "deny:\n - name: block-prod\n   operations: [list_datastores]\n   environments: [production]\n   reason: production-blocked\n",  # noqa: E501 — literal XML/signature fixture
            encoding="utf-8",
        )
        guard = importlib.import_module("vmware_policy.guard")
        engine = PolicyEngine(rules)
        monkeypatch.setattr(guard, "get_policy_engine", lambda: engine)
        with pytest.raises(PolicyDenied):
            guard.guard("storage", "list_datastores", target="prod")
        with pytest.raises(OSError):
            s.object_store_targets()
    finally:
        s.object_store_targets.cache_clear()


def test_policy_denies_both_surfaces_before_transport(wire, tmp_path, monkeypatch):
    from vmware_policy.policy import PolicyDenied, PolicyEngine

    from vmware_storage.cli import app
    from vmware_storage.mcp_server.server import list_object_store_buckets

    path = tmp_path / "rules.yaml"
    path.write_text(
        "deny:\n - name: block-store\n   operations: [list_object_store_buckets]\n   reason: store-blocked\n",  # noqa: E501 — literal XML/signature fixture
        encoding="utf-8",
    )
    guard = importlib.import_module("vmware_policy.guard")
    engine = PolicyEngine(path)
    monkeypatch.setattr(guard, "get_policy_engine", lambda: engine)
    with pytest.raises(PolicyDenied):
        list_object_store_buckets(target="store")
    result = CliRunner().invoke(app, ["object-store", "list-buckets", "--target", "store"])
    assert result.exit_code != 0 and wire[0] == []


def test_debug_logging_does_not_emit_replayable_signature(wire, caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger="botocore.auth")
    s.list_buckets("store")
    signature = wire[0][0].headers["authorization"].split("Signature=")[1]
    assert signature not in caplog.text
    assert "TEST_SECRET_NEVER_LOG" not in caplog.text


@pytest.mark.parametrize(
    "fragment",
    [
        "<ContinuationToken>opaque<unexpected>ignored</unexpected></ContinuationToken>",
        "<ContinuationToken>one</ContinuationToken><ContinuationToken>two</ContinuationToken>",
        "<ContinuationToken>\u0085</ContinuationToken>",
    ],
)
def test_invalid_scalar_continuation_is_rejected(wire, fragment):
    wire[1].append(
        (200, XML.replace("</ListAllMyBucketsResult>", fragment + "</ListAllMyBucketsResult>"))
    )
    with pytest.raises(s.ObjectStoreError):
        s.list_buckets("store")


@pytest.mark.parametrize(
    "row",
    [
        {"host": "https://bad.test/path"},
        {"access_key_env": "lowercase"},
        {"secret_key_env": "TEST_S3_ACCESS"},
        {"access_key": "INLINE_TEST_MARKER"},
        {"verify_ssl": "false"},
        {"port": True},
    ],
)
def test_invalid_config_fails_before_credentials(tmp_path, monkeypatch, row):
    import yaml

    cfg = {
        "host": "store.test",
        "access_key_env": "TEST_S3_ACCESS",
        "secret_key_env": "TEST_S3_SECRET",
    }
    cfg.update(row)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"object_store_targets": {"store": cfg}}))
    monkeypatch.setenv("VMWARE_STORAGE_CONFIG", str(path))
    s.object_store_targets.cache_clear()
    try:
        with pytest.raises(OSError) as error:
            s.object_store_targets()
        assert "INLINE_TEST_MARKER" not in str(error.value)
    finally:
        s.object_store_targets.cache_clear()


def test_store_policy_scope_uses_transport_snapshot(tmp_path, monkeypatch):
    import yaml

    from vmware_storage import policy_environment as pe
    from vmware_storage import policy_roles as pr

    path = tmp_path / "config.yaml"
    row = {
        "host": "store.test",
        "access_key_env": "TEST_S3_ACCESS",
        "secret_key_env": "TEST_S3_SECRET",
        "environment": "production",
    }
    path.write_text(yaml.safe_dump({"object_store_targets": {"store": row}}))
    monkeypatch.setenv("VMWARE_STORAGE_CONFIG", str(path))
    s.object_store_targets.cache_clear()
    try:
        snapshot = s.object_store_targets()
        path.write_text("object_store_targets: {}")
        assert s.object_store_targets() is snapshot
        assert pe._environment_for("store") == "production"
        assert pr._target_name("store") == "store"
    finally:
        s.object_store_targets.cache_clear()


@pytest.mark.parametrize(
    "field,bad",
    [("Name", "bucket-one<bad/>"), ("ID", "owner<bad/>"), ("CreationDate", "2026<bad/>")],
)
def test_identity_leaves_reject_partial_xml(wire, field, bad):
    import re

    wire[1].append((200, re.sub(f"<{field}>.*?</{field}>", f"<{field}>{bad}</{field}>", XML)))
    with pytest.raises(s.ObjectStoreError):
        s.list_buckets("store")


def test_transport_exception_does_not_reflect_endpoint_or_keys(wire, monkeypatch):
    def fail(*args, **kwargs):
        raise httpx.ConnectError("TEST_SECRET_NEVER_LOG @ store.test")

    monkeypatch.setattr(s.httpx, "Client", fail)
    with pytest.raises(s.ObjectStoreError) as error:
        s.list_buckets("store")
    assert "TEST_SECRET" not in str(error.value) and "store.test" not in str(error.value)


def test_success_and_denial_audit_keep_explicit_alias(wire, tmp_path, monkeypatch):
    import sqlite3

    from vmware_policy.audit import reset_engine
    from vmware_policy.policy import PolicyEngine

    from vmware_storage.cli import app
    from vmware_storage.mcp_server.server import list_object_store_buckets

    monkeypatch.setenv("OPS_HOME", str(tmp_path))
    reset_engine()
    guard = importlib.import_module("vmware_policy.guard")
    path = tmp_path / "rules.yaml"
    path.write_text("{}")
    monkeypatch.setattr(guard, "get_policy_engine", lambda: PolicyEngine(path))
    try:
        assert list_object_store_buckets(target="store")["returned"] == 1
        output = CliRunner().invoke(app, ["object-store", "list-buckets", "--target", "store"])
        assert output.exit_code == 0, output.output
        path.write_text(
            "deny:\n - name: block-store\n"
            "   operations: [get_object_store_bucket_access]\n   reason: store-blocked\n"
        )
        output = CliRunner().invoke(
            app, ["object-store", "bucket-access", "bucket-one", "--target", "store"]
        )
        assert output.exit_code != 0 and len(wire[0]) == 2
        with sqlite3.connect(tmp_path / "audit.db") as db:
            rows = db.execute(
                "select tool,params,status,surface from audit_log order by id"
            ).fetchall()
        assert len(rows) == 3
        assert [(r[0], r[2]) for r in rows] == [
            ("list_object_store_buckets", "ok"),
            ("list_object_store_buckets", "ok"),
            ("get_object_store_bucket_access", "denied"),
        ]
        assert all(json.loads(r[1])["target"] == "store" for r in rows)
        assert [r[3] for r in rows] == ["mcp-stdio", "cli", "cli"]
        assert "TEST_SECRET" not in str(rows) and "EXPLICIT_TEST_ACCESS" not in str(rows)
    finally:
        reset_engine()


@pytest.mark.parametrize(
    "path,headers,signature",
    [
        (
            "/test.txt",
            {"Range": "bytes=0-9"},
            "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41",
        ),
        ("/?lifecycle", {}, "fea454ca298b7da1c68078a5d1bdbfbbe0d65c699e0f91ac7a200a0136783543"),
        (
            "/?max-keys=2&prefix=J",
            {},
            "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7",
        ),
    ],
)
def test_aws_published_s3_signature_vectors(monkeypatch, path, headers, signature):
    # Public test credentials/vectors, not an account:
    # https://docs.aws.amazon.com/AmazonS3/latest/developerguide/sig-v4-header-based-auth.html
    from types import SimpleNamespace

    from botocore.awsrequest import AWSRequest
    from botocore.credentials import Credentials

    monkeypatch.setattr(
        s, "datetime", SimpleNamespace(now=lambda tz: datetime(2013, 5, 24, tzinfo=timezone.utc))
    )
    request = AWSRequest(
        method="GET", url="https://examplebucket.s3.amazonaws.com" + path, headers=headers, data=b""
    )
    signer = s._QuietSigner(
        Credentials("AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"),
        "s3",
        "us-east-1",
    )
    signer.add_auth(request)
    assert request.headers["Authorization"].endswith("Signature=" + signature)
