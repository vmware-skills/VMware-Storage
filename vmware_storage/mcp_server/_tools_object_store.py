"""Native object-store reads through existing Policy/audit wrappers."""

from vmware_policy import vmware_tool

from vmware_storage import object_store


def register_tools(mcp, runtime):
    def error(exc, tool):
        return {
            "error": runtime._safe_error(exc, tool),
            "http_status": getattr(exc, "status_code", None),
            "hint": (
                "Check object-store endpoint, signing clock/key references, IAM permission "
                "and owner. Authentication errors are not retried."
            ),
        }

    @mcp.tool(
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        }
    )
    @vmware_tool(risk_level="low")
    def list_object_store_buckets(
        target: str,
        limit: int = 50,
        continuation_token: str | None = None,
        prefix: str | None = None,
    ) -> dict:
        """[READ] List caller-owned buckets in one configured native S3 instance.

        Use for tenant bucket inventory; this does not enumerate regional object
        stores or cluster health. Requires s3:ListAllMyBuckets and explicit SigV4
        key references. Returns items/returned/total(null)/next_token and owner scope.
        Pass next_token unchanged; missing response ContinuationToken means last page.
        Live pages have no snapshot guarantee. Invalid XML/paging or401/403 fails;
        no redirect, identity fallback or auth retry. Remote9.1.2 acceptance pending.

        Args:
            target: Explicit alias under object_store_targets, separate from vCenter.
            limit: Requested native max-buckets,1..10000; default50.
            continuation_token: Opaque next_token from the preceding page.
            prefix: Optional bucket name prefix.
        """
        try:
            return object_store.list_buckets(target, limit, continuation_token, prefix)
        except Exception as exc:
            return error(exc, "list_object_store_buckets")

    @mcp.tool(
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        }
    )
    @vmware_tool(risk_level="low")
    def get_object_store_bucket_access(
        target: str, bucket: str, expected_owner: str | None = None
    ) -> dict:
        """[READ] Check HEAD access to one bucket with current S3 credentials.

        Requires s3:ListBucket.200 reports access;403/404 errors leave existence
        unknown (permission/owner/name/missing cannot be resolved from a HEAD body).
        Uses only configured instance/key references; no bucket policy changes.

        Args:
            target: Explicit alias under object_store_targets.
            bucket: Lowercase3..63-character bucket name from list_object_store_buckets.
            expected_owner: Optional canonical owner ID; mismatch is a403.
        """
        try:
            return object_store.bucket_access(target, bucket, expected_owner)
        except Exception as exc:
            return error(exc, "get_object_store_bucket_access")

    return list_object_store_buckets, get_object_store_bucket_access
