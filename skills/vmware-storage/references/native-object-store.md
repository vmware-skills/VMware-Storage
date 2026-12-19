# Native vSAN Object Store reads (unreleased candidate)

Use the instance's HTTPS S3 endpoint, independently of vCenter/ESXi. Management-plane instance discovery, licensing and cluster health are outside these two reads. Remote 9.1.2 acceptance is pending.

## Configure an explicit target

Add to the existing config file (`VMWARE_STORAGE_CONFIG` or `~/.vmware-storage/config.yaml`):

```yaml
object_store_targets:
  tenant-store:
    host: storage-instance.example.com
    port: 443
    verify_ssl: true
    environment: production
    access_key_env: TENANT_STORE_ACCESS_KEY
    secret_key_env: TENANT_STORE_SECRET_KEY
```

Put the two values in the named process environment variables or the existing owner-only `.env`. Keys are resolved for each call; endpoint, reference names and Policy environment/role alias form one process snapshot, so restart after config edits. Names must be distinct from vSphere targets. Inline keys, anonymous access, SDK default/profile/metadata credentials and temporary-session tokens are unsupported. TLS verification defaults true; use a trusted CA. Target host is a bare DNS name/IP; HTTPS and path-style requests use fixed SigV4 region `default`, service `s3`.

## Read contract

- `list_object_store_buckets(target, limit=50, continuation_token=None, prefix=None)` / `vmware-storage object-store list-buckets --target tenant-store`: requires `s3:ListAllMyBuckets`; returns only caller-owned buckets in that instance. `limit` maps to `max-buckets` (1..10000). Continue with the exact opaque `next_token` and the same filters. Never decode or synthesize a token. Missing response `ContinuationToken` marks the last page; empty, repeated, nested or duplicate tokens fail. `total` stays null. `scope`, `owner_id`, `returned` and `truncated` describe the returned page; concurrent live pages have no snapshot guarantee.
- `get_object_store_bucket_access(target, bucket, expected_owner=None)` / `vmware-storage object-store bucket-access BUCKET --target tenant-store`: requires `s3:ListBucket`; optional owner header enforces that owner. HTTP 200 establishes access with current credentials. HTTP 403/404 leaves existence unknown: a HEAD body cannot distinguish absent bucket, invalid name, denied permission or owner mismatch.

Both calls use existing Policy/role/audit wrappers. `get_access_info` probes vSphere privileges; its verdict for these S3 tools is `undetermined`, because S3 IAM is separate. This release adds no IAM or bucket mutations. Errors discard remote bodies, credentials and signatures. Redirects and authentication failures are not retried. Invalid XML/DTD/entities or incomplete identity/pagination fail with unknown coverage.

## Remote confirmation

On the approved instance, record product/endpoint/TLS/permission identities and match source/installation to the PR head. Verify SigV4/region/path style, successful and denied IAM identities, explicit key rotation/missing-key failure, caller-owned scope, multi-page opaque continuation and last page, HEAD owner mismatch/missing bucket semantics, and matching CLI/MCP Policy denials plus audit outcomes. Keep permission failures separate from missing data and timeout. Verify licensing and reachability independently; local mocked responses do not supply those facts.

## Reviewed public contracts

- [S3 authentication](https://techdocs.broadcom.com/us/en/vmware-cis/vcf/vcf-service-administration-and-development/9-1/administering-the-vsan-object-store-service/using-the-vsan-object-store-s3-and-iam-apis.html)
- [ListBuckets](https://techdocs.broadcom.com/us/en/vmware-cis/vcf/vcf-service-administration-and-development/9-1/administering-the-vsan-object-store-service/using-the-vsan-object-store-s3-and-iam-apis/s3-api-introduction/list-buckets.html)
- [HeadBucket](https://techdocs.broadcom.com/us/en/vmware-cis/vcf/vcf-service-administration-and-development/9-1/administering-the-vsan-object-store-service/using-the-vsan-object-store-s3-and-iam-apis/s3-api-introduction/head-bucket.html)
