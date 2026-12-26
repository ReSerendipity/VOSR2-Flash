#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 ReSerendipity
# SPDX-License-Identifier: Apache-2.0
"""VOSR2-Flash 统一命令行入口。

用法:
    python -m app.integrated_app.cli --help
    python -m app.integrated_app.cli models status --json
    python -m app.integrated_app.cli system status --json
    python -m app.integrated_app.cli restore -i photo.jpg -o outputs/ -u 2
    python -m app.integrated_app.cli restore -i dir/ -o outputs/ --batch
    python -m app.integrated_app.cli history list --page 1 --json
    python -m app.integrated_app.cli --json restore -i photo.jpg   # --json 任意位置

设计（按项目实况收敛，不照搬 skill 的 P0-P4）：
- 单引擎、单业务族：只做 restore / models / system / history 四类。
- 默认直调 Service 层（ModelManager 带权重校验）；--server-url 显式指定时走 HTTP 复用常驻服务。
- Result 信封 + Human/JSON 双输出 + 语义退出码，供 AI agent 自动化调用。
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any

# 脚本直跑无包上下文时兜底：把项目根注入 sys.path。
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from app.integrated_app.cli_output import (  # noqa: E402
    EXIT_USAGE_ERROR,
    Result,
    begin_json_mode,
    emit,
    end_json_mode,
)
from app.integrated_app.family_cli import handle_meta_command  # noqa: E402


def _add_restore_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("-i", "--input", required=True, help="输入图片文件或目录")
    parser.add_argument("-o", "--output-dir", default="outputs", help="输出目录（默认 outputs/）")
    parser.add_argument("--batch", action="store_true", help="输入按目录处理（否则当单文件）")
    parser.add_argument("-c", "--checkpoint", default=None, help="检查点名（默认读配置）")
    parser.add_argument("-u", "--upscale", type=int, default=4, choices=[1, 2, 3, 4])
    parser.add_argument("--steps", type=int, default=1)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--align-method", default="wavelet", choices=["wavelet", "adain", "nofix"])
    parser.add_argument("--tile-size", type=int, default=0, help="DiT 分块（0=自动）")
    parser.add_argument("--vae-tile-size", type=int, default=0, help="VAE 分块（0=自动）")
    parser.add_argument(
        "--server-url", default=None, help="复用常驻服务地址（如 http://127.0.0.1:7871）"
    )
    parser.add_argument("--config", default=None, help="指定 config.yaml 路径")
    parser.add_argument(
        "--async",
        dest="async_mode",
        action="store_true",
        help="只提交任务并返回 task_id，不等待完成（需 --server-url）",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vosr2", description="VOSR2-Flash CLI（图像超分辨率本地工具箱）"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_help = sub.add_parser("help", help="输出完整命令树；--json 输出机器可读契约")
    p_help.add_argument("command_path", nargs="*", help="要查看的子命令路径，如 history list")
    sub.add_parser("doctor", help="环境自检：Python/版本源/数据目录/磁盘/端口/发布工具链")

    p_restore = sub.add_parser("restore", help="修复图片（单图或批量）")
    _add_restore_args(p_restore)

    p_models = sub.add_parser("models", help="模型检查点盘查")
    models_sub = p_models.add_subparsers(dest="action", required=True)
    ms = models_sub.add_parser("status", help="列出各检查点权重完整性")
    ms.add_argument("--config", default=None)

    p_system = sub.add_parser("system", help="环境状态")
    system_sub = p_system.add_subparsers(dest="action", required=True)
    ss = system_sub.add_parser("status", help="GPU / 权重 / 关键配置摘要")
    ss.add_argument("--config", default=None)

    p_history = sub.add_parser("history", help="历史记录查询")
    history_sub = p_history.add_subparsers(dest="action", required=True)
    hl = history_sub.add_parser("list", help="分页列出历史")
    hl.add_argument("--page", type=int, default=1)
    hl.add_argument("--page-size", type=int, default=20)
    hl.add_argument("--status", default=None)
    hl.add_argument("--config", default=None)
    hs = history_sub.add_parser("show", help="按 id 查看单条")
    hs.add_argument("record_id", type=int)
    hs.add_argument("--config", default=None)
    hd = history_sub.add_parser("delete", help="删除单条历史记录（需 --server-url）")
    hd.add_argument("record_id", type=int)
    hd.add_argument("--server-url", default=os.environ.get("VOSR2_SERVER_URL", ""))

    p_jobs = sub.add_parser("jobs", help="常驻服务任务：列表/详情/取消（VOS-09）")
    jobs_sub = p_jobs.add_subparsers(dest="action", required=True)
    jl = jobs_sub.add_parser("list", help="分页列出历史任务")
    jl.add_argument("--status", default=None)
    jl.add_argument("--q", default=None, help="按输入/输出文件名模糊检索")
    jl.add_argument("--page", type=int, default=1)
    jl.add_argument("--page-size", type=int, default=20)
    jl.add_argument("--server-url", default=os.environ.get("VOSR2_SERVER_URL", ""))
    js = jobs_sub.add_parser("show", help="按 task_id / record_id 查看任务")
    js.add_argument("task_id", help="task_id 或 history record_id")
    js.add_argument("--server-url", default=os.environ.get("VOSR2_SERVER_URL", ""))
    jc = jobs_sub.add_parser("cancel", help="取消运行中的任务")
    jc.add_argument("task_id")
    jc.add_argument("--server-url", default=os.environ.get("VOSR2_SERVER_URL", ""))

    p_download = sub.add_parser("download", help="下载任务结果到本地目录")
    p_download.add_argument("task_id")
    p_download.add_argument("-o", "--output-dir", default="outputs")
    p_download.add_argument("--filename", default="")
    p_download.add_argument("--server-url", default=os.environ.get("VOSR2_SERVER_URL", ""))

    p_downloads = sub.add_parser("downloads", help="运行时/模型下载管理")
    downloads_sub = p_downloads.add_subparsers(dest="action", required=True)
    for action, help_text in (
        ("status", "运行时与模型下载状态"),
        ("catalog", "可下载清单"),
        ("start", "开始下载"),
        ("cancel", "取消下载"),
        ("uninstall", "卸载已下载组件"),
    ):
        dp = downloads_sub.add_parser(action, help=help_text)
        dp.add_argument("--kind", default="runtime", choices=["runtime", "model"])
        dp.add_argument("--target", default="")
        dp.add_argument("--server-url", default=os.environ.get("VOSR2_SERVER_URL", ""))

    p_settings = sub.add_parser("settings", help="只读设置与运行时摘要")
    settings_sub = p_settings.add_subparsers(dest="action", required=True)
    st = settings_sub.add_parser("show", help="聚合 system/health 与 downloads/status")
    st.add_argument("--server-url", default=os.environ.get("VOSR2_SERVER_URL", ""))

    return parser


def _inputs_from_args(args: argparse.Namespace) -> list[str]:
    if args.batch:
        if not os.path.isdir(args.input):
            raise ValueError(f"--batch 要求输入是目录: {args.input}")
        from app.integrated_app.cli_service import IMAGE_EXTENSIONS

        names = sorted(
            name
            for name in os.listdir(args.input)
            if os.path.splitext(name)[1].lower() in IMAGE_EXTENSIONS
        )
        if not names:
            raise ValueError(f"输入目录没有图片: {args.input}")
        return [os.path.join(args.input, name) for name in names]
    return [args.input]


def _run_restore(args: argparse.Namespace, as_json: bool) -> int:
    from app.integrated_app.cli_remote import restore as remote_restore
    from app.integrated_app.cli_service import restore as local_restore

    if getattr(args, "async_mode", False):
        if not args.server_url:
            return emit(
                Result.failure(
                    "--async 需要 --server-url（常驻服务）", "USAGE_ERROR", command="restore"
                ),
                as_json,
            )
        if args.batch:
            return emit(
                Result.failure(
                    "--async 只支持单文件；批量请逐个提交", "USAGE_ERROR", command="restore"
                ),
                as_json,
            )
        from app.integrated_app.cli_remote import submit_restore

        checkpoint = args.checkpoint or "VOSR2"
        params = {
            "upscale": args.upscale,
            "steps": args.steps,
            "align_method": args.align_method,
            "seed": args.seed,
            "tile_size": args.tile_size,
            "vae_tile_size": args.vae_tile_size,
        }
        try:
            data = submit_restore(args.server_url, args.input, params=params, checkpoint=checkpoint)
        except Exception as exc:
            return emit(Result.failure(str(exc), "BUSINESS_ERROR", command="restore"), as_json)
        return emit(Result.success({"mode": "async", **data}, command="restore"), as_json)

    try:
        inputs = _inputs_from_args(args)
    except ValueError as exc:
        return emit(Result.failure(str(exc), "USAGE_ERROR", command="restore"), as_json)

    checkpoint = args.checkpoint or "VOSR2"

    def _progress(stage: str, ratio: float) -> None:
        if not as_json:
            print(f"[{stage}] {ratio * 100:.0f}%", file=sys.stderr)

    try:
        if args.server_url:
            params = {
                "upscale": args.upscale,
                "steps": args.steps,
                "align_method": args.align_method,
                "seed": args.seed,
                "tile_size": args.tile_size,
                "vae_tile_size": args.vae_tile_size,
            }
            data = remote_restore(
                args.server_url,
                inputs,
                args.output_dir,
                params=params,
                checkpoint=checkpoint,
                progress_cb=_progress,
            )
        else:
            data = local_restore(
                inputs,
                args.output_dir,
                checkpoint=args.checkpoint,
                config_path=args.config,
                args=args,
                progress_cb=_progress,
            )
    except FileNotFoundError as exc:
        return emit(Result.failure(str(exc), "NOT_READY", command="restore"), as_json)
    except Exception as exc:
        return emit(Result.failure(str(exc), "BUSINESS_ERROR", command="restore"), as_json)

    if data.get("failed"):
        result = Result.failure(
            f"{data['failed']} 张失败: "
            + "; ".join(f"{f['input']}: {f['error']}" for f in data.get("failures", [])),
            "BUSINESS_ERROR",
            command="restore",
        )
        result.data = data
        return emit(result, as_json)
    return emit(Result.success(data, command="restore"), as_json)


def _require_server(args: argparse.Namespace, as_json: bool, command: str) -> str | None:
    base = (getattr(args, "server_url", "") or "").strip().rstrip("/")
    if not base:
        emit(
            Result.failure(
                "该命令需要 --server-url 指向已运行的常驻服务（或设置 VOSR2_SERVER_URL）",
                "NOT_READY",
                command=command,
            ),
            as_json,
        )
        return None
    return base


def _find_history_record(base: str, key: str) -> dict[str, Any] | None:
    from app.integrated_app.cli_remote import api_request

    page = 1
    while page <= 20:
        data = api_request(
            base, "GET", "/api/system/history", params={"page": page, "page_size": 100}
        )
        records = (data or {}).get("records") or []
        for record in records:
            if str(record.get("id")) == key or str(record.get("task_id")) == key:
                return record
        if len(records) < 100:
            return None
        page += 1
    return None


def _run_jobs(args: argparse.Namespace, as_json: bool) -> int:
    from app.integrated_app.cli_remote import api_request

    command = f"jobs {args.action}"
    base = _require_server(args, as_json, command)
    if base is None:
        return 3
    try:
        if args.action == "list":
            data = api_request(
                base,
                "GET",
                "/api/system/history",
                params={
                    "page": args.page,
                    "page_size": args.page_size,
                    "status": args.status,
                    "q": args.q,
                },
            )
        elif args.action == "show":
            key = str(args.task_id)
            record = _find_history_record(base, key)
            progress: dict[str, Any] = {}
            try:
                progress = api_request(base, "GET", f"/api/restore/{key}/result") or {}
            except Exception:  # noqa: BLE001 - 历史记录不一定是运行中任务
                progress = {}
            if record is None and not progress:
                return emit(
                    Result.failure(f"未找到任务 {key}", "NOT_FOUND", command=command), as_json
                )
            data = {"record": record, "runtime": progress}
        else:  # cancel
            data = api_request(base, "POST", f"/api/restore/{args.task_id}/cancel")
    except Exception as exc:  # noqa: BLE001
        return emit(Result.failure(str(exc), "BUSINESS_ERROR", command=command), as_json)
    return emit(Result.success(data, command=command), as_json)


def _run_download(args: argparse.Namespace, as_json: bool) -> int:
    from app.integrated_app.cli_remote import download_file

    base = _require_server(args, as_json, "download")
    if base is None:
        return 3
    try:
        data = download_file(
            base,
            f"/api/restore/{args.task_id}/download",
            args.output_dir,
            filename=args.filename,
        )
    except Exception as exc:  # noqa: BLE001
        return emit(Result.failure(str(exc), "BUSINESS_ERROR", command="download"), as_json)
    return emit(Result.success(data, command="download"), as_json)


def _run_history_delete(args: argparse.Namespace, as_json: bool) -> int:
    from app.integrated_app.cli_remote import api_request

    base = _require_server(args, as_json, "history delete")
    if base is None:
        return 3
    try:
        data = api_request(base, "DELETE", f"/api/system/history/{args.record_id}")
    except Exception as exc:  # noqa: BLE001
        return emit(Result.failure(str(exc), "BUSINESS_ERROR", command="history delete"), as_json)
    return emit(Result.success(data, command="history delete"), as_json)


def _run_downloads(args: argparse.Namespace, as_json: bool) -> int:
    from app.integrated_app.cli_remote import api_request

    command = f"downloads {args.action}"
    base = _require_server(args, as_json, command)
    if base is None:
        return 3
    try:
        if args.action in {"status", "catalog"}:
            data = api_request(base, "GET", f"/api/downloads/{args.action}")
        else:
            data = api_request(
                base,
                "POST",
                f"/api/downloads/{args.action}",
                json_body={"kind": args.kind, "target": args.target},
            )
    except Exception as exc:  # noqa: BLE001
        return emit(Result.failure(str(exc), "BUSINESS_ERROR", command=command), as_json)
    return emit(Result.success(data, command=command), as_json)


def _run_settings(args: argparse.Namespace, as_json: bool) -> int:
    from app.integrated_app.cli_remote import api_request

    base = _require_server(args, as_json, "settings show")
    if base is None:
        return 3
    try:
        data = {
            "health": api_request(base, "GET", "/api/system/health"),
            "downloads": api_request(base, "GET", "/api/downloads/status"),
        }
    except Exception as exc:  # noqa: BLE001
        return emit(Result.failure(str(exc), "BUSINESS_ERROR", command="settings show"), as_json)
    return emit(Result.success(data, command="settings show"), as_json)


def main(argv: list[str] | None = None) -> int:
    """入口：管理 JSON 模式的 stdout 隔离生命周期，委托给 _main_impl。"""
    raw = list(sys.argv[1:] if argv is None else argv)
    meta = handle_meta_command(raw, build_parser(), prog="vosr2", port=7871)
    if meta is not None:
        return meta
    as_json = "--json" in raw
    if as_json:
        raw = [a for a in raw if a != "--json"]
        # 必须在导入 cli_service / 引擎之前：vendored vosr/tiled_vae.py 直接 print，
        # 否则分块信息会混进 JSON 的 stdout（实测本轮超分踩到）。
        begin_json_mode()
    try:
        return _main_impl(raw, as_json)
    finally:
        if as_json:
            end_json_mode()


def _main_impl(raw: list[str], as_json: bool) -> int:
    # --json 已由 main 预提取
    parser = build_parser()
    try:
        args = parser.parse_args(raw)
    except SystemExit as exc:
        return EXIT_USAGE_ERROR if exc.code else 0

    cmd = args.command
    try:
        if cmd == "restore":
            return _run_restore(args, as_json)
        if cmd == "models" and args.action == "status":
            from app.integrated_app.cli_service import models_status

            return emit(
                Result.success(models_status(config_path=args.config), command="models status"),
                as_json,
            )
        if cmd == "system" and args.action == "status":
            from app.integrated_app.cli_service import system_status

            return emit(
                Result.success(system_status(config_path=args.config), command="system status"),
                as_json,
            )
        if cmd == "history" and args.action == "list":
            from app.integrated_app.cli_service import history_list

            return emit(
                Result.success(
                    history_list(
                        page=args.page,
                        page_size=args.page_size,
                        status=args.status,
                        config_path=args.config,
                    ),
                    command="history list",
                ),
                as_json,
            )
        if cmd == "history" and args.action == "show":
            from app.integrated_app.cli_service import history_show

            data = history_show(args.record_id, config_path=args.config)
            return emit(Result.success(data, command="history show"), as_json)
        if cmd == "history" and args.action == "delete":
            return _run_history_delete(args, as_json)
        if cmd == "jobs":
            return _run_jobs(args, as_json)
        if cmd == "download":
            return _run_download(args, as_json)
        if cmd == "downloads":
            return _run_downloads(args, as_json)
        if cmd == "settings":
            return _run_settings(args, as_json)
    except FileNotFoundError as exc:
        return emit(Result.failure(str(exc), "NOT_READY", command=cmd), as_json)
    except ValueError as exc:
        return emit(Result.failure(str(exc), "USAGE_ERROR", command=cmd), as_json)
    except Exception as exc:
        return emit(Result.failure(str(exc), "BUSINESS_ERROR", command=cmd), as_json)

    parser.print_help()
    return EXIT_USAGE_ERROR


if __name__ == "__main__":
    sys.exit(main())
