<!-- mcp-name: io.github.vmware-skills/vmware-storage -->

# VMware-Storage

<!-- weekly-highlights:2026-12-07:start -->
## This week — 7–13 December 2026

Based on main and published releases at the time of this update.

- Released 2.6.3: malformed local image-cache rows now produce an explicit rebuild remedy instead of a bare KeyError/TypeError.
- Expanded mocked behavior coverage for inventory, iSCSI, vSAN and datastore browsing, including empty/unreadable data, pagination, task failures and cleanup.
- Installed-package and desktop-extension startup checks passed; mocks do not establish new storage-backend compatibility.

See [release notes](RELEASE_NOTES.md) for details.
<!-- weekly-highlights:2026-12-07:end -->

<a id="readme-overview"></a>

Understand datastore capacity and storage paths before making changes.

English · [简体中文](https://github.com/vmware-skills/VMware-Storage/blob/main/README-CN.md)

Community-maintained · MIT · Not an official VMware/Broadcom product.

[![24-second illustrative investigation demo](https://raw.githubusercontent.com/vmware-skills/marketplace/main/assets/demos/vmware-skills-en.gif)](https://github.com/vmware-skills/marketplace/releases/download/demos-2026-11-13-operations/vmware-skills-en.mp4)

Synthetic-data GIF; video includes redacted historical screenshots. [Download the AI-narrated family introduction (~3 min)](https://github.com/vmware-skills/marketplace/releases/download/demos-2026-11-13-operations/vmware-skills-en.mp4)

<a id="readme-capabilities-and-workflows"></a>

## Why use it?

- Inspect datastores, files and deployment images.
- Read capacity, health and FC/device-path evidence.
- Manage supported iSCSI configuration explicitly.

<a id="readme-quick-start"></a>

## Get started

Install the published CLI and inspect its commands:

```sh
uv tool install vmware-storage==2.6.3
vmware-storage --help
```

Requires uv and Python >=3.10. Configure targets and credentials locally before remote queries. [Setup guide](https://github.com/vmware-skills/VMware-Storage/blob/main/skills/vmware-storage/references/setup-guide.md).

One-click installs, after local setup: [Claude Desktop extension (.mcpb)](https://github.com/vmware-skills/VMware-Storage/releases/download/v2.6.3/vmware-storage-2.6.3.mcpb) · [Install in VS Code](https://insiders.vscode.dev/redirect/mcp/install?name=vmware-storage&config=%7B%22type%22%3A%22stdio%22%2C%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22--from%22%2C%22vmware-storage%3D%3D2.6.3%22%2C%22vmware-storage-mcp%22%5D%7D). Both run the same pinned 2.6.3 server. The desktop extension starts with read-only tools; change *Tools to offer* to `all` for writes.

For agent-host installation, use the [setup guide](https://github.com/vmware-skills/VMware-Storage/blob/main/skills/vmware-storage/references/setup-guide.md) and [Cursor, Codex, Gemini CLI, Cline and local-model examples](https://github.com/vmware-skills/marketplace/blob/main/docs/agent-hosts.md).

Choose a model with the [shared model-fit workflow](https://github.com/vmware-skills/marketplace/blob/main/model-fit/RUNNER.md): compare the same tasks, review quality and safety, then select the smallest tested passing configuration per task group; this is not a production guarantee.

<a id="readme-safety-and-audit"></a>

## Know the boundaries

Includes iSCSI configuration writes. Inventory and path evidence do not establish unmeasured historical trends or universal array compatibility.

<a id="readme-mcp-configuration"></a> <a id="readme-troubleshooting"></a> <a id="readme-reference"></a>

## Go deeper

- [Capabilities](https://github.com/vmware-skills/VMware-Storage/blob/main/skills/vmware-storage/references/capabilities.md)
- [CLI reference](https://github.com/vmware-skills/VMware-Storage/blob/main/skills/vmware-storage/references/cli-reference.md)
- [Agent guardrails](https://github.com/vmware-skills/VMware-Storage/blob/main/skills/vmware-storage/references/agent-guardrails.md)
- [Detailed usage and architecture](https://github.com/vmware-skills/VMware-Storage/blob/main/skills/vmware-storage/references/detailed-guide.md)
- [MCP launch configuration](https://github.com/vmware-skills/VMware-Storage/blob/main/.mcp.json)
- [Canonical skill instructions](https://github.com/vmware-skills/VMware-Storage/blob/main/skills/vmware-storage/SKILL.md)

<a id="readme-companion-skills"></a>

Part of [VMware Skills](https://github.com/vmware-skills/marketplace): 15 skills, 14 MCP servers and one shared Policy library. If it helps your work, star the family portal.

<a id="readme-license"></a>

[Issues and feedback](https://github.com/vmware-skills/VMware-Storage/issues) · [MIT](https://github.com/vmware-skills/VMware-Storage/blob/main/LICENSE)

Testing: [local tests and validation boundaries](TESTING.md).

Native S3 candidate: explicit targets, caller-owned bucket pages and HEAD access. Remote confirmation pending. [Guide](skills/vmware-storage/references/native-object-store.md).
