<!-- mcp-name: io.github.vmware-skills/vmware-storage -->

# VMware-Storage

<!-- weekly-highlights:2026-12-07:start -->
## 本周更新 — 2026 年 12 月 7–13 日

以下区分截至本次更新时的主线改动与已发布内容。

- 发布 2.6.3：本地镜像缓存行损坏时明确提示重建，不再抛出缺少指导的 KeyError/TypeError。
- 补充库存、iSCSI、vSAN 和数据存储浏览的模拟行为测试，覆盖空值、不可读数据、分页、任务失败与清理。
- 安装包及桌面扩展启动验证通过；模拟测试不代表新增真实存储后端兼容性验收。

详见[发布说明](RELEASE_NOTES.md)。
<!-- weekly-highlights:2026-12-07:end -->

<a id="readme-overview"></a>

先看清数据存储容量与路径，再决定变更。

[English](https://github.com/vmware-skills/VMware-Storage/blob/main/README.md) · 简体中文

社区维护 · MIT 开源 · 非 VMware/Broadcom 官方产品。

[![24 秒调查示意演示](https://raw.githubusercontent.com/vmware-skills/marketplace/main/assets/demos/vmware-skills-zh.gif)](https://github.com/vmware-skills/marketplace/releases/download/demos-2026-11-13-operations/vmware-skills-zh.mp4)

GIF 使用合成数据；视频包含脱敏的历史截图。[下载家族 AI 配音介绍（约 3 分钟）](https://github.com/vmware-skills/marketplace/releases/download/demos-2026-11-13-operations/vmware-skills-zh.mp4)

<a id="readme-capabilities-and-workflows"></a>

## 能解决什么问题？

- 调查数据存储、文件与部署镜像。
- 读取容量、健康与 FC/设备路径证据。
- 明确管理受支持的 iSCSI 配置。

<a id="readme-quick-start"></a>

## 快速开始

安装已发布 CLI，并查看可用命令：

```sh
uv tool install vmware-storage==2.6.3
vmware-storage --help
```

需要 uv 与 Python >=3.10。远程查询前，在本地配置目标与凭据。[配置指南](https://github.com/vmware-skills/VMware-Storage/blob/main/skills/vmware-storage/references/setup-guide.md)。

完成本地配置后可一键安装：[Claude Desktop 扩展（.mcpb）](https://github.com/vmware-skills/VMware-Storage/releases/download/v2.6.3/vmware-storage-2.6.3.mcpb) · [在 VS Code 中安装](https://insiders.vscode.dev/redirect/mcp/install?name=vmware-storage&config=%7B%22type%22%3A%22stdio%22%2C%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22--from%22%2C%22vmware-storage%3D%3D2.6.3%22%2C%22vmware-storage-mcp%22%5D%7D)。两者运行同一个固定的 2.6.3 版本。桌面扩展默认只提供只读工具，需要写操作时把“Tools to offer”改为 `all`。

Agent 宿主安装见本模块的[配置指南](https://github.com/vmware-skills/VMware-Storage/blob/main/skills/vmware-storage/references/setup-guide.md)，以及 [Cursor、Codex、Gemini CLI、Cline 与本地模型示例](https://github.com/vmware-skills/marketplace/blob/main/docs/agent-hosts-CN.md)。WorkBuddy 用户可在 [SkillHub](https://skillhub.cn) 搜索 `vmware-storage` 安装技能，并按 [WorkBuddy 说明](https://github.com/vmware-skills/marketplace/blob/main/docs/agent-hosts-CN.md#workbuddy) 注册 MCP。

选模型可用[共享模型自测流程](https://github.com/vmware-skills/marketplace/blob/main/model-fit/RUNNER-CN.md)：统一任务、复核质量与安全，再按任务组选择最小已测通过配置；不代表生产质量保证。

<a id="readme-safety-and-audit"></a>

## 使用边界

包含 iSCSI 配置写操作。清单与路径证据不能证明未测量的历史趋势或所有阵列兼容性。

<a id="readme-mcp-configuration"></a> <a id="readme-troubleshooting"></a> <a id="readme-reference"></a>

## 详细文档

- [能力范围](https://github.com/vmware-skills/VMware-Storage/blob/main/skills/vmware-storage/references/capabilities.md)
- [CLI 用法](https://github.com/vmware-skills/VMware-Storage/blob/main/skills/vmware-storage/references/cli-reference.md)
- [Agent 使用约束](https://github.com/vmware-skills/VMware-Storage/blob/main/skills/vmware-storage/references/agent-guardrails.md)
- [详细用法与架构](https://github.com/vmware-skills/VMware-Storage/blob/main/skills/vmware-storage/references/detailed-guide-CN.md)
- [MCP 启动配置](https://github.com/vmware-skills/VMware-Storage/blob/main/.mcp.json)
- [唯一技能指令正本](https://github.com/vmware-skills/VMware-Storage/blob/main/skills/vmware-storage/SKILL.md)

<a id="readme-companion-skills"></a>

属于 [VMware Skills 家族](https://github.com/vmware-skills/marketplace/blob/main/README-CN.md)：15 个 skill、14 个 MCP server 与一个共享 Policy 库。如果对你有用，欢迎 Star 家族门户。

<a id="readme-license"></a>

[问题与反馈](https://github.com/vmware-skills/VMware-Storage/issues) · [MIT](https://github.com/vmware-skills/VMware-Storage/blob/main/LICENSE)

测试：[本地测试与验收边界](TESTING-CN.md)。

原生 S3 候选：独立目标、调用者拥有桶的分页与 HEAD 访问检查，远程验收待完成。 [Guide](skills/vmware-storage/references/native-object-store-CN.md).
