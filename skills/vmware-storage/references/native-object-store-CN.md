# 原生 vSAN Object Store 读取（未发布候选）

使用实例独立的 HTTPS S3 端点。实例管理面发现、许可和集群健康不在这两项读取范围；9.1.2 远程验收待完成。

## 独立配置

在既有配置文件（`VMWARE_STORAGE_CONFIG` 或 `~/.vmware-storage/config.yaml`）增加：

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

密钥值放入指定进程环境变量或既有仅属主可读的 `.env`。每次调用重新读取密钥值；端点、引用名、Policy 环境和角色别名共享进程快照，修改配置后重启。别名须与 vSphere 目标不同。内联密钥、匿名、SDK 默认/profile/metadata 凭据及临时会话 token 不支持。TLS 默认校验，使用可信 CA；host 是裸域名/IP。仅 HTTPS、path-style，SigV4 region 固定 `default`、service 为 `s3`。

## 读取契约

- `list_object_store_buckets(target, limit=50, continuation_token=None, prefix=None)` / `vmware-storage object-store list-buckets --target tenant-store`：需要 `s3:ListAllMyBuckets`。只列当前实例、当前调用者拥有的桶。`limit` 映射 `max-buckets`（1..10000）；保持过滤条件并原样传递 opaque `next_token`。不解码或合成 token；响应无 `ContinuationToken` 是末页，空值、重复、嵌套或重号字段报错。`total` 为 null；`scope`、`owner_id`、`returned`、`truncated` 描述本页；实时多页没有快照保证。
- `get_object_store_bucket_access(target, bucket, expected_owner=None)` / `vmware-storage object-store bucket-access BUCKET --target tenant-store`：需要 `s3:ListBucket`；可选 owner 请求头核对属主。200 表示当前密钥可访问。403/404 时桶存在性未知，HEAD 正文无法区分桶缺失、名称无效、权限拒绝或属主不匹配。

两项沿用 Policy/角色/审计包装。`get_access_info` 检查 vSphere 权限，新 S3 工具结果为 `undetermined`，S3 IAM 独立；本批没有 IAM 或桶写操作。错误丢弃远端正文、密钥和签名；不跟随重定向、不重试认证失败。XML/DTD/实体或身份/分页字段无效时报错并保留覆盖未知。

## 远程确认

在获准实例记录产品、端点、TLS、权限身份，绑定 PR 准确源码和安装。核 SigV4/region/path style、允许与拒绝的 IAM 身份、显式密钥轮换/缺失、caller-owned 范围、多页 opaque continuation/末页、HEAD 属主不符/缺失桶、CLI/MCP Policy 拒绝及对应审计。权限失败、数据缺项、超时分别记录。许可与可达性独立核验。

公开契约及链接见[英文正本](native-object-store.md#reviewed-public-contracts)。
