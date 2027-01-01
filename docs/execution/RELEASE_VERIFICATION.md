# 发布验证记录（RELEASE_VERIFICATION）

> 按 `REPOSITORY_GUIDELINES.md` §10.5 维护：发布后留可复核记录。
> 记录口径：只写可复核事实（GitHub Release API、Actions 运行 URL、资产 digest 实测）；未执行的验证项显式标为「未覆盖」，不冒充已验。

## v0.4.4（2026-11-24 发布）

| 项 | 结果 | 证据 |
|---|---|---|
| Release | published（非 draft） | https://github.com/ReSerendipity/VOSR2-Flash/releases/tag/v0.4.4 |
| tag → 提交 | `v0.4.4` → `46cf5ca3f7c6` | `git rev-parse v0.4.4^{commit}` |
| 版本位一致 | tag `v0.4.4` == `version.json` `0.4.4` == `pyproject.toml` `0.4.4` | `git show v0.4.4:version.json` / `pyproject.toml` |
| 资产清单 | `VOSR2Lite-Setup-v0.4.4.exe`（143,347,432 B）、`VOSR2-Lite-v0.4.4.zip`（3,400,017 B）、`VOSR2-Lite-v0.4.4-sbom.cdx.json`、`VOSR2Lite-Setup-v0.4.4.exe.provenance.json`、`VOSR2Lite-Setup-v0.4.4.exe.sha256`、`SHA256SUMS.txt` | Release API（2026-12-29 回读） |
| 安装器 SHA256 | `.exe.sha256` 内容 `624ef0a0…e0212` 与 GitHub 资产 digest 逐字符一致 | `gh api` 回读资产 + 比对（2026-12-29） |
| 源码包 SHA256 | `SHA256SUMS.txt` 内容 `6fa5946b…93790  VOSR2-Lite-v0.4.4.zip` 与 zip 资产 digest 一致 | 同上 |
| 发布工作流 | `release.yml` success；`GPU Smoke` success；`desktop-installer.yml` **failure**（push tag 的 run：`Build NSIS installer (windows)` → `Compile single-file installer`）→ 同日 `workflow_dispatch` 重跑 success（`Upload to Release` 成功，v0.4.4 的 Setup 资产即来自该次重跑） | 失败 run [45329406863](https://github.com/ReSerendipity/VOSR2-Flash/actions/runs/45329406863)；成功重跑 [45334934489](https://github.com/ReSerendipity/VOSR2-Flash/actions/runs/45334934489)；[45329406797](https://github.com/ReSerendipity/VOSR2-Flash/actions/runs/45329406797)、[45336779670](https://github.com/ReSerendipity/VOSR2-Flash/actions/runs/45336779670) |
| 真机安装 / 自更新冒烟 | **未覆盖**（本次只做资产与清单核对，未执行 /S 安装与更新链路） | — |

## 复核结论（2027-01-01，只读取证）

- **失败原因**：run 45329406863（push tag v0.4.4，commit `46cf5ca3`）在 `Compile single-file installer` 步骤抛 `makensis 未找到（NSIS 安装失败？）`，前序 `Install NSIS and prepare standalone 7za` 步骤 conclusion=success（`gh api .../jobs`）。
- **Setup 资产产出路径**：同日 `workflow_dispatch` 重跑 run 45334934489（head `46cf5ca3`）全部步骤 success（含 `Checksums and provenance`、`Upload to Release`），Release 中 `VOSR2Lite-Setup-v0.4.4.exe` 即来自该次重跑。
- **`.sha256.sig` 缺失原因**：v0.4.4 发布时 `desktop-installer.yml` 尚无签名步骤；FAM-07 的 `ssh-keygen -Y sign`（signer `family-release-2026`）与上传 `.sha256.sig` 是 `e44bb5e3`（2026-12-26 接入九仓公共模板）才加入，同时资产前缀改为 `VOSR2Flash-Setup-v<ver>.exe`。v0.4.4 属改造前历史资产，已发布资产不可变、不补签。

## 待办

- **下一版发布后回填**：用 Release API 回读 `VOSR2Flash-Setup-v<ver>.exe.sha256.sig` 是否存在，并以 `updater.rs` 内嵌的 `family-release-2026` 公钥验签 `.sha256` 清单，把结果追加到本文件（当前整改阶段无新 tag、禁 push，无法验证）。
- **owner 需先补齐（2027-01-01 查得）**：`VOSR2-Flash` 仓库 Actions secrets `total_count=0`，`secrets.FAMILY_RELEASE_SSH_KEY_B64` **未配置**；未配置前下一次 `desktop-installer.yml` 会在 `Checksums and provenance` 步骤按设计失败关闭（「缺少 FAMILY_RELEASE_SSH_KEY_B64，拒绝发布未签名更新」）。同时该私钥的备份不在 `VOSR2-Lite-KeyBackup`（仅存退役 rsign 包），归属与备份待 owner 确认。
- 真机 `/S` 安装、启动、自更新链路冒烟待补，完成后在本文件追加记录。
