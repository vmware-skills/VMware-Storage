"""Native S3 read adapter: fixed endpoints and explicitly referenced credentials."""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from urllib.parse import quote, urlencode

import httpx
import yaml
from botocore.auth import SIGV4_TIMESTAMP, S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import ParseError, fromstring
from vmware_policy import sanitize

from vmware_storage.config import ConfigError, _decode_secret, resolve_config_path


class _QuietSigner(S3SigV4Auth):
    """Use SDK canonicalization/HMAC without its replayable signature debug logs."""

    def add_auth(self, request):
        request.context["timestamp"] = datetime.now(timezone.utc).strftime(SIGV4_TIMESTAMP)
        self._modify_request_before_signing(request)
        canonical = self.canonical_request(request)
        string_to_sign = self.string_to_sign(request, canonical)
        self._inject_signature_to_request(request, self.signature(string_to_sign, request))


class ObjectStoreError(ValueError):
    """Authored public error; raw remote error bodies are discarded."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class ObjectStoreTarget:
    host: str
    access_key_env: str
    secret_key_env: str
    port: int = 443
    verify_ssl: bool = True
    environment: str = ""

    @property
    def origin(self) -> str:
        host = self.host
        if not isinstance(host, str) or not host or any(c in host for c in "/@?#\\"):
            raise ConfigError("Object-store host must be a bare hostname or IP address.")
        try:
            ip = ipaddress.ip_address(host)
            host = f"[{host}]" if ip.version == 6 else host
        except ValueError:
            if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", host):
                raise ConfigError("Invalid object-store hostname.") from None
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ConfigError("Object-store port must be an integer1..65535.")
        return f"https://{host}:{self.port}"

    def credentials(self) -> Credentials:
        access = os.environ.get(self.access_key_env, "")
        secret = os.environ.get(self.secret_key_env, "")
        if not access or not secret:
            raise ConfigError(
                "Set the configured object-store access-key and secret-key environment references."
            )
        access, secret = _decode_secret(access), _decode_secret(secret)
        if any(ord(c) < 32 or 127 <= ord(c) < 160 for c in access + secret):
            raise ConfigError("Object-store key values must not contain control characters.")
        # No session/default-provider chain: both halves came from explicit references.
        return Credentials(access, secret)


@lru_cache(maxsize=1)
def object_store_targets() -> dict[str, ObjectStoreTarget]:
    """Process snapshot shared by transport and role/environment checks; restart on edits."""
    path = resolve_config_path()
    if not path.exists():
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError:
        raise ConfigError("Invalid object-store YAML; fix configuration syntax.") from None
    if not isinstance(raw, dict) or not isinstance(raw.get("object_store_targets", {}), dict):
        raise ConfigError("object_store_targets must be a mapping of explicit aliases.")
    legacy = raw.get("targets", [])
    legacy_names = (
        set(legacy)
        if isinstance(legacy, dict)
        else {row.get("name") for row in legacy if isinstance(row, dict)}
        if isinstance(legacy, list)
        else set()
    )
    result = {}
    for alias, row in raw.get("object_store_targets", {}).items():
        if not isinstance(alias, str) or not alias or alias in legacy_names:
            raise ConfigError(
                "Object-store aliases must be named separately from vCenter/ESXi targets."
            )
        if not isinstance(row, dict):
            raise ConfigError("Object-store target must be an object with explicit key references.")
        try:
            cfg = ObjectStoreTarget(**row)
        except TypeError:
            raise ConfigError(
                "Object-store target needs host/access_key_env/secret_key_env; "
                "inline keys are unsupported."
            ) from None
        _ = cfg.origin
        if type(cfg.verify_ssl) is not bool or not isinstance(cfg.environment, str):
            raise ConfigError(
                "Object-store TLS verification must be boolean and environment a string."
            )
        if not all(
            isinstance(v, str) and re.fullmatch(r"[A-Z][A-Z0-9_]*", v)
            for v in (cfg.access_key_env, cfg.secret_key_env)
        ):
            raise ConfigError(
                "Object-store key references must be uppercase environment-variable names."
            )
        if cfg.access_key_env == cfg.secret_key_env:
            raise ConfigError("Object-store access and secret references must differ.")
        result[alias] = cfg
    return result


def _request(
    target: str,
    method: str,
    path: str,
    params: dict | None = None,
    expected_owner: str | None = None,
) -> httpx.Response:
    cfg = object_store_targets().get(target)
    if cfg is None:
        raise ConfigError(
            "Unknown object-store target; configure object_store_targets and restart."
        )
    url = cfg.origin + path
    if params:
        url += "?" + urlencode(params, quote_via=quote, safe="-_.~")
    headers = {}
    if expected_owner is not None:
        if (
            not isinstance(expected_owner, str)
            or not expected_owner
            or any(ord(c) <= 32 or ord(c) >= 127 for c in expected_owner)
        ):
            raise ObjectStoreError(
                "expected_owner must be a printable, non-empty canonical owner ID."
            )
        headers["x-amz-expected-bucket-owner"] = expected_owner
    credentials = cfg.credentials()
    try:
        request = httpx.Request(method, url, headers=headers)
        aws = AWSRequest(
            method=method,
            url=str(request.url),
            data=b"",
            headers={
                **dict(request.headers),
                "x-amz-content-sha256": hashlib.sha256(b"").hexdigest(),
            },
        )
        _QuietSigner(credentials, "s3", "default").add_auth(aws)
        request.headers.update(dict(aws.headers.items()))
        with httpx.Client(verify=cfg.verify_ssl, timeout=30, follow_redirects=False) as client:
            response = client.send(request)
    except (httpx.HTTPError, ValueError, UnicodeError):
        raise ObjectStoreError(
            "Object-store request failed; check endpoint, TLS trust and signing configuration."
        ) from None
    if response.status_code != 200:
        raise ObjectStoreError(
            f"Object-store {method} returned HTTP {response.status_code}; "
            "check endpoint, permission, owner and signing clock. "
            "Bucket existence is unknown on an unsuccessful HEAD.",
            response.status_code,
        )
    return response


def _xml(response: httpx.Response):
    try:
        root = fromstring(
            response.content, forbid_dtd=True, forbid_entities=True, forbid_external=True
        )
    except (DefusedXmlException, ParseError, ValueError):
        raise ObjectStoreError(
            "Object-store XML was invalid or contained forbidden entities; page coverage unknown."
        ) from None
    if root.tag not in (
        "ListAllMyBucketsResult",
        "{http://s3.amazonaws.com/doc/2006-03-01/}ListAllMyBucketsResult",
    ):
        raise ObjectStoreError("Unexpected object-store XML root; page coverage unknown.")
    return root


def _child(parent, name):
    namespace = parent.tag.rsplit("}", 1)[0] + "}" if parent.tag.startswith("{") else ""
    matches = parent.findall(namespace + name)
    if len(matches) > 1:
        raise ObjectStoreError("Duplicate object-store XML fields; page coverage unknown.")
    return matches[0] if matches else None


def _text(parent, name):
    child = _child(parent, name)
    if child is not None and len(child):
        raise ObjectStoreError("Unexpected nested XML value; page coverage unknown.")
    return child.text if child is not None else None


def _identifier(value, label: str, cap: int = 300) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > cap
        or sanitize(value, cap) != value
    ):
        raise ObjectStoreError(f"Invalid reported {label}; page coverage unknown.")
    return value


def _bucket_name(bucket: str) -> str:
    if (
        not isinstance(bucket, str)
        or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket)
        or ".." in bucket
    ):
        raise ObjectStoreError("bucket must be a valid lowercase3..63-character bucket name.")
    try:
        ipaddress.ip_address(bucket)
    except ValueError:
        return bucket
    raise ObjectStoreError("An IP address is not a valid bucket name.")


def list_buckets(
    target: str, limit: int = 50, continuation_token: str | None = None, prefix: str | None = None
) -> dict:
    if type(limit) is not int or not 1 <= limit <= 10000:
        raise ObjectStoreError("limit must be an integer1..10000.")
    params = {"max-buckets": limit}
    if prefix is not None:
        if not isinstance(prefix, str):
            raise ObjectStoreError("prefix must be a string.")
        params["prefix"] = prefix
    if continuation_token is not None:
        if (
            not isinstance(continuation_token, str)
            or not continuation_token
            or any(ord(c) < 32 or 127 <= ord(c) < 160 for c in continuation_token)
        ):
            raise ObjectStoreError(
                "continuation_token must be a non-empty opaque string without controls."
            )
        params["continuation-token"] = continuation_token
    root = _xml(_request(target, "GET", "/", params))
    owner, buckets = _child(root, "Owner"), _child(root, "Buckets")
    if owner is None or not _text(owner, "ID") or buckets is None:
        raise ObjectStoreError(
            "Object-store owner or bucket container missing; page coverage unknown."
        )
    items = []
    namespace = root.tag.rsplit("}", 1)[0] + "}" if root.tag.startswith("{") else ""
    if any(child.tag != namespace + "Bucket" for child in buckets):
        raise ObjectStoreError("Unexpected bucket entries; page coverage unknown.")
    for item in buckets:
        name, created = _text(item, "Name"), _text(item, "CreationDate")
        if not name or not created:
            raise ObjectStoreError(
                "Bucket identity or creation date missing; page coverage unknown."
            )
        name = _bucket_name(_identifier(name, "bucket name", 63))
        created = _identifier(created, "creation date", 100)
        items.append(
            {
                "name": name,
                "creation_date": created,
                "region": sanitize(_text(item, "BucketRegion"), 100)
                if _text(item, "BucketRegion")
                else None,
            }
        )
    if len(items) > limit or len({r["name"] for r in items}) != len(items):
        raise ObjectStoreError(
            "Bucket page has repeated identities or exceeds requested size; coverage unknown."
        )
    token_node = _child(root, "ContinuationToken")
    token = _text(root, "ContinuationToken")
    if token_node is not None and (
        not token
        or token == continuation_token
        or any(ord(c) < 32 or 127 <= ord(c) < 160 for c in token)
    ):
        raise ObjectStoreError("Invalid or repeated continuation token; page coverage unknown.")
    return {
        "items": items,
        "returned": len(items),
        "limit": limit,
        "total": None,
        "truncated": token is not None,
        "next_token": token,
        "owner_id": _identifier(_text(owner, "ID"), "owner ID"),
        "target": target,
        "scope": "caller_owned_buckets_on_configured_instance",
        "source": "S3 ListBuckets GET /",
        "consistency": "live_pages_no_snapshot",
    }


def bucket_access(target: str, bucket: str, expected_owner: str | None = None) -> dict:
    bucket = _bucket_name(bucket)
    _request(target, "HEAD", "/" + quote(bucket, safe=""), expected_owner=expected_owner)
    return {
        "bucket": bucket,
        "target": target,
        "http_status": 200,
        "accessible": True,
        "scope": "specified_bucket_and_current_credentials",
        "source": "S3 HeadBucket",
    }
