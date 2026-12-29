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
| 发布工作流 | `release.yml` success；`GPU Smoke` success；`desktop-installer.yml` **failure**（`Build NSIS installer (windows)` → `Compile single-file installer`） | run [45329406797](https://github.com/ReSerendipity/VOSR2-Flash/actions/runs/45329406797)、[45336779670](https://github.com/ReSerendipity/VOSR2-Flash/actions/runs/45336779670)、[45329406863](https://github.com/ReSerendipity/VOSR2-Flash/actions/runs/45329406863) |
| 真机安装 / 自更新冒烟 | **未覆盖**（本次只做资产与清单核对，未执行 /S 安装与更新链路） | — |

## 待办

- `desktop-installer.yml` 在 v0.4.4 的失败原因待查：Release 中已存在 Setup 资产且 digest 与 `.sha256` 一致，该资产的产出路径（是否来自重跑 / 手动上传）需确认。
- 真机 `/S` 安装、启动、自更新链路冒烟待补，完成后在本文件追加记录。
