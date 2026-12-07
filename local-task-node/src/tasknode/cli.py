"""Easy-to-remember `task` CLI for Local Task Node."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import time
from typing import Optional

from . import board, bridges, db, reconciler, runner
from .config import get_home_dir, get_runs_dir, get_status_md_path
from .winproc import configure_utf8_stdio, enable_ansi_colors


def _refresh_md() -> None:
    try:
        board.write_status_markdown()
    except Exception:
        pass


def cmd_board(args: argparse.Namespace) -> int:
    snap = board.build_snapshot(do_reconcile=True)
    _refresh_md()
    if args.json:
        print(json.dumps(snap, ensure_ascii=False, indent=2))
        return 0
    print(board.render_terminal_board(snap, show_closed=args.all, color=not args.no_color))
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    interval = max(1.0, float(args.interval))
    try:
        while True:
            snap = board.build_snapshot(do_reconcile=True)
            _refresh_md()
            # Clear screen & move cursor home
            sys.stdout.write("\033[2J\033[H")
            sys.stdout.write(
                board.render_terminal_board(
                    snap,
                    show_closed=args.all,
                    color=not args.no_color,
                    watch_mode=True,
                )
                + "\n"
            )
            sys.stdout.flush()
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n已退出实时看板。")
        return 0


def cmd_add(args: argparse.Namespace) -> int:
    if args.file:
        data = json.loads(Path(args.file).read_text(encoding="utf-8"))
        ticket_id = args.id or data["id"]
        title = args.title or data["title"]
        command = args.cmd or data["command"]
        workdir = args.workdir or data.get("workdir") or os.getcwd()
        owner = args.owner or data.get("owner") or "dot"
    else:
        if not args.id or not args.cmd:
            print("错误：请提供工单号和执行指令，例如：task add T-01 --title \"测试\" --cmd \"echo ok\"", file=sys.stderr)
            return 2
        ticket_id = args.id
        title = args.title or ticket_id
        command = args.cmd
        workdir = args.workdir or os.getcwd()
        owner = args.owner or "dot"

    ticket = db.add_ticket(
        ticket_id=ticket_id,
        title=title,
        command=command,
        workdir=workdir,
        owner=owner,
        actor=args.actor,
    )
    _refresh_md()
    if args.json:
        print(json.dumps(ticket, ensure_ascii=False, indent=2))
    else:
        print(f"✔ 已登记工单 [{ticket['id']}]（状态: APPROVED）")
        print(f"  标题: {ticket['title']}")
        print(f"  目录: {ticket['workdir']}")
        print(f"  下一步: 运行 task run {ticket['id']} 开始执行")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    reconciler.reconcile_all()
    try:
        res = runner.claim_and_run_once(ticket_id=args.id, on_state_change=_refresh_md)
    except KeyError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1

    if res is None:
        if args.id:
            print(f"未执行：工单 [{args.id}] 已被占用或当前不是 APPROVED 状态（已防双跑拦截）。")
            print(f"请运行 task show {args.id} 查看当前状态。")
        else:
            print("当前没有待执行的 APPROVED 工单。")
        return 0

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"✔ 工单 [{res['ticket_id']}] 执行结束 -> {res['final_state']} (exit_code={res['exit_code']})")
        print(f"  Run ID:   {res['run_id']} (PID={res['pid']})")
        print(f"  产物清单: {res['manifest_path']}")
        print(f"  清单哈希: {res['artifact_sha256'][:16]}...")
    return 0 if res["exit_code"] == 0 else 1


def cmd_serve(args: argparse.Namespace) -> int:
    interval = max(1.0, float(args.interval))
    print(f"本机节点已启动（账本目录: {get_home_dir()}），每 {interval:.0f}s 巡检一次，只执行 APPROVED 工单，不擅自派单。")
    print("按 Ctrl+C 安全停止。")
    try:
        while True:
            reconciled = reconciler.reconcile_all()
            for r in reconciled:
                print(f"[{db.utc_now_iso()}] [对账] {r['ticket_id']}: {r['reason']}")
            res = runner.claim_and_run_once(on_state_change=_refresh_md)
            if res:
                print(
                    f"[{db.utc_now_iso()}] [完工] {res['ticket_id']} ({res['run_id']}) "
                    f"-> {res['final_state']} (exit={res['exit_code']})"
                )
            else:
                _refresh_md()
                time.sleep(interval)
    except KeyboardInterrupt:
        print("\n本机节点已停止。")
        return 0


def cmd_check(args: argparse.Namespace) -> int:
    reconciled = reconciler.reconcile_all()
    _refresh_md()
    if args.json:
        print(json.dumps({"reconciled": reconciled, "checked_at": db.utc_now_iso()}, ensure_ascii=False, indent=2))
        return 0
    if not reconciled:
        print("✔ 对账完成：所有运行中工单进程指纹正常，无异常掉线进程。")
    else:
        print(f"⚠ 发现 {len(reconciled)} 个异常中断进程，已更新账本（未自动重跑）：")
        for r in reconciled:
            print(f"  - [{r['ticket_id']}] ({r['run_id']}): {r['reason']}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    reconciler.reconcile_all()
    detail = db.get_ticket_detail(args.id)
    if not detail:
        print(f"找不到工单: {args.id}", file=sys.stderr)
        return 1
    latest = detail["runs"][0] if detail["runs"] else None
    diag = reconciler.diagnose_ticket(detail["ticket"], latest)
    detail["diagnosis"] = diag

    if args.json:
        print(json.dumps(detail, ensure_ascii=False, indent=2))
        return 0

    t = detail["ticket"]
    print(f"工单: [{t['id']}]  状态: {t['state']} ({diag['stage']})")
    print(f"标题: {t['title']}")
    print(f"负责: {t['owner']}  |  目录: {t['workdir']}")
    print(f"指令: {t['command']}")
    print(f"诊断: {diag['where']}")
    print(f"建议: {diag['next']}")
    if t.get("review_anchor"):
        print(f"评审锚点: {t['review_anchor']}")
    if t.get("review_summary"):
        print(f"评审摘要: {t['review_summary']}")
    if t.get("decision_note"):
        print(f"裁决备注: {t['decision_note']}")

    print("\n--- 执行记录 (Runs) ---")
    if not detail["runs"]:
        print("  (尚未执行)")
    else:
        for r in detail["runs"]:
            print(
                f"  #{r['attempt']} {r['run_id']}  state={r['state']}  "
                f"pid={r['pid']}  exit={r['exit_code']}  start={r['started_at']}  end={r['finished_at'] or '-'}"
            )
            if r.get("manifest_path"):
                print(f"     manifest: {r['manifest_path']} (sha256={str(r['artifact_sha256'])[:12]})")

    print("\n--- 审计事件 (最近 10 条) ---")
    for ev in detail["events"][:10]:
        print(f"  {ev['created_at']}  {ev['event_type']:<24}  ({ev['actor']})  {ev.get('detail') or ''}")
    return 0


def cmd_log(args: argparse.Namespace) -> int:
    run = db.get_latest_run(args.id)
    if not run:
        print(f"工单 [{args.id}] 还没有执行记录。", file=sys.stderr)
        return 1
    path_str = run["stderr_path"] if args.err else run["stdout_path"]
    if not path_str or not Path(path_str).exists():
        print(f"日志文件不存在: {path_str}", file=sys.stderr)
        return 1
    content = Path(path_str).read_text(encoding="utf-8", errors="replace").splitlines()
    tail = content[-args.lines :] if args.lines > 0 else content
    label = "STDERR" if args.err else "STDOUT"
    print(f"=== [{args.id}] {run['run_id']} {label} ({path_str}) ===")
    for line in tail:
        print(line)
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    if args.pull:
        try:
            data = bridges.pull_latest_gemini_reply(tab_url=args.tab_url or "")
        except RuntimeError as exc:
            print(f"拉取失败: {exc}", file=sys.stderr)
            return 1
        reply_text = (data.get("reply") or "").strip()
        if not reply_text:
            print("拉取失败：Gemini 当前标签页最新回复为空。", file=sys.stderr)
            return 1
        review_dir = get_runs_dir() / args.id
        review_dir.mkdir(parents=True, exist_ok=True)
        review_file = review_dir / "gemini_review.md"
        review_file.write_text(reply_text, encoding="utf-8")
        anchor = args.anchor or f"[pulled][{args.id}]"
        summary = f"(已存 {review_file}) " + reply_text.replace("\n", " ")[:180]
        ok, msg = db.record_review(
            ticket_id=args.id,
            stage="received",
            anchor=anchor,
            summary=summary,
            actor="gemini-bridge",
        )
        _refresh_md()
        if args.json:
            print(json.dumps({"ok": ok, "message": msg, "review_file": str(review_file)}, ensure_ascii=False, indent=2))
        else:
            print(f"✔ {msg}")
            print(f"  完整评审已保存: {review_file}")
        return 0

    if not args.state or not args.anchor:
        print("错误：不使用 --pull 时必须同时提供 --state (sent|received) 和 --anchor", file=sys.stderr)
        return 2

    ok, msg = db.record_review(
        ticket_id=args.id,
        stage=args.state,
        anchor=args.anchor,
        summary=args.summary or "",
        actor=args.actor,
    )
    _refresh_md()
    if args.json:
        print(json.dumps({"ok": ok, "message": msg}, ensure_ascii=False, indent=2))
    else:
        prefix = "✔" if ok else "⚠"
        print(f"{prefix} {msg}")
    return 0


def cmd_decide(args: argparse.Namespace) -> int:
    new_state = db.record_decision(
        ticket_id=args.id,
        action=args.action,
        note=args.note or "",
        actor=args.actor,
    )
    _refresh_md()
    if args.json:
        print(json.dumps({"ticket_id": args.id, "state": new_state}, ensure_ascii=False, indent=2))
    else:
        print(f"✔ 工单 [{args.id}] 裁决完成 -> {new_state}")
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    tid = args.id or f"DEMO-{datetime.now().strftime('%H%M%S')}"
    workdir = get_home_dir() / "demo-workdir"
    workdir.mkdir(parents=True, exist_ok=True)
    cmd = (
        f'"{sys.executable}" -c "import time; print(\'开始无害测试单...\', flush=True); '
        f'time.sleep(2); print(\'测试单执行完成，产物校验通过。\', flush=True)"'
    )
    db.add_ticket(
        ticket_id=tid,
        title="无害自检测试单（验证开工/完工/防双跑）",
        command=cmd,
        workdir=str(workdir),
        owner="dot",
        actor="demo",
    )
    _refresh_md()
    print(f"1/2 已创建无害测试单 [{tid}]，正在不依赖 Dot 在线的情况下执行...")
    res = runner.claim_and_run_once(ticket_id=tid, on_state_change=_refresh_md)
    assert res is not None
    print(f"2/2 执行完成 -> {res['final_state']} (PID={res['pid']}, exit={res['exit_code']})")
    print(f"    产物清单: {res['manifest_path']}")
    print(f"    只读看板: {get_status_md_path()}")
    print(f"    试试看: task show {tid}  或  task watch")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="task",
        description="本机任务节点 (Local Task Node) — 记住一个词 `task` 就够了",
    )
    parser.add_argument("--all", action="store_true", help="显示包括已结单在内的所有工单")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    parser.add_argument("--no-color", action="store_true", help="关闭彩色输出")
    sub = parser.add_subparsers(dest="subcommand")

    p_watch = sub.add_parser("watch", help="打开实时刷新终端看板（一眼看清卡在哪里）")
    p_watch.add_argument("-i", "--interval", type=float, default=2.0, help="刷新间隔秒数（默认 2）")
    p_watch.add_argument("--all", action="store_true", help="同时显示已结单")
    p_watch.add_argument("--no-color", action="store_true", help="关闭彩色输出")
    p_watch.set_defaults(func=cmd_watch)

    p_status = sub.add_parser("status", help="查看当前看板一次（支持 --json 给 Dot 读取）")
    p_status.add_argument("--all", action="store_true", help="同时显示已结单")
    p_status.add_argument("--json", action="store_true", help="输出结构化 JSON")
    p_status.add_argument("--no-color", action="store_true", help="关闭彩色输出")
    p_status.set_defaults(func=cmd_board)

    p_add = sub.add_parser("add", help="录入一张已批准 (APPROVED) 的工单")
    p_add.add_argument("id", nargs="?", help="工单号，如 G1-FORCE-10")
    p_add.add_argument("--title", help="工单标题")
    p_add.add_argument("--cmd", help="要执行的命令行（如 OpenCode CLI 命令）")
    p_add.add_argument("--workdir", help="隔离执行目录（默认当前目录）")
    p_add.add_argument("--owner", default="dot", help="当前派单负责人（默认 dot）")
    p_add.add_argument("--actor", default="user", help="录入人")
    p_add.add_argument("--file", help="从 JSON 文件导入工单")
    p_add.add_argument("--json", action="store_true", help="输出 JSON")
    p_add.set_defaults(func=cmd_add)

    p_run = sub.add_parser("run", help="认领并执行一张已批准工单（原子防双跑）")
    p_run.add_argument("id", nargs="?", help="指定工单号（留空则按顺序认领最早一张）")
    p_run.add_argument("--json", action="store_true", help="输出 JSON")
    p_run.set_defaults(func=cmd_run)

    p_serve = sub.add_parser("serve", help="常驻运行本机节点，自动认领 APPROVED 工单并持续对账")
    p_serve.add_argument("-i", "--interval", type=float, default=3.0, help="轮询间隔秒数（默认 3）")
    p_serve.set_defaults(func=cmd_serve)

    p_check = sub.add_parser("check", help="立即核对所有运行中进程指纹，抓出掉电/强杀的异常单")
    p_check.add_argument("--json", action="store_true", help="输出 JSON")
    p_check.set_defaults(func=cmd_check)

    p_show = sub.add_parser("show", help="查看某张工单的完整详情、运行记录与审计事件")
    p_show.add_argument("id", help="工单号")
    p_show.add_argument("--json", action="store_true", help="输出 JSON")
    p_show.set_defaults(func=cmd_show)

    p_log = sub.add_parser("log", help="查看某张工单最近一次执行的输出日志")
    p_log.add_argument("id", help="工单号")
    p_log.add_argument("--err", action="store_true", help="查看 stderr 错误日志")
    p_log.add_argument("-n", "--lines", type=int, default=60, help="显示最后 N 行（默认 60）")
    p_log.set_defaults(func=cmd_log)

    p_review = sub.add_parser("review", help="记录或直接拉取 Gemini 评审状态（带锚点防重发）")
    p_review.add_argument("id", help="工单号")
    p_review.add_argument("--pull", action="store_true", help="直接通过 Gemini Web Bridge 拉取最新回复并入账（不重发消息）")
    p_review.add_argument("--tab-url", default="", help="配合 --pull 指定 Gemini 标签页 URL（留空用当前绑定页）")
    p_review.add_argument("--state", choices=["sent", "received"], help="sent 或 received")
    p_review.add_argument("--anchor", default="", help="幂等锚点，如 [dot][G1-FORCE-10][rev-1]")
    p_review.add_argument("--summary", default="", help="评审要点摘要")
    p_review.add_argument("--actor", default="gemini", help="记录人")
    p_review.add_argument("--json", action="store_true", help="输出 JSON")
    p_review.set_defaults(func=cmd_review)

    p_decide = sub.add_parser("decide", help="记录裁决结果（close 结单 / rework 返工 / block 升级人工）")
    p_decide.add_argument("id", help="工单号")
    p_decide.add_argument("--action", required=True, choices=["close", "rework", "block", "await"])
    p_decide.add_argument("--note", default="", help="裁决说明或卡点原因")
    p_decide.add_argument("--actor", default="dot", help="裁决人")
    p_decide.add_argument("--json", action="store_true", help="输出 JSON")
    p_decide.set_defaults(func=cmd_decide)

    p_demo = sub.add_parser("demo", help="跑一张无害测试单，一键验证开工/完工/产物落盘")
    p_demo.add_argument("--id", help="自定义测试单号")
    p_demo.set_defaults(func=cmd_demo)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    configure_utf8_stdio()
    enable_ansi_colors()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.subcommand:
        return cmd_board(args)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
