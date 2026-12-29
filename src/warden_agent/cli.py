"""warden —— 命令行入口：连接运行中的 Warden Agent HTTP 服务。

提供：
  warden chat <run_id> "<问题>"     送一句话给 Agent（POST /chat/{run_id}）
  warden chat-stream <run_id> "..."  流式对话（POST /chat/stream/{run_id}）
  warden approvals                  查看待审批队列（GET /approvals）
  warden approve <run_id>           批准该会话的审批（POST /approve/{run_id}）
  warden reject <run_id>            拒绝（POST /reject/{run_id}）
  warden health                     健康检查（GET /health/live + /health/ready）
  warden caps                       列出能力（GET /capabilities）
  warden coding "<需求>"             本地编码任务（读代码 → 出 diff → 门禁落地）
  warden finance --demo             离线财务核算、审计和经营分析（模拟数据）
  warden finance --excel <表.xlsx>   自动识别工作表并生成本地报告
  warden payroll --help             本地工资批次、审批与独立银行回单对账
  warden ledger --help              本地凭证、月报、月结与审计
  warden finance-console --demo     统一财务管理后台（本机模拟账套）
  warden finance-books --help       总账、三大报表、往来、资产、薪资计划和规则
  warden finance-archive --help     加密归档、核查与离线提取
  warden finance-pg --help          PostgreSQL 财务账套初始化、迁移与并行服务
  warden finance-vault --help       财务文件与备份加密、解密和换钥
  warden finance-ha --help          单机合批写入服务、双机仲裁、自动切换与请求重试
  warden finance-ops --help         财务账库检查、WAL、在线快照和异机恢复
  warden recover                    本地读存档点，输出跨 Run 恢复计划（只判断不执行）
  warden backup [dest]              做一份一致性备份（SQLite 在线备份 API）
  warden backup-pg --dbname X       PostgreSQL 备份（pg_dump -Fc + 产物校验）
  warden backup-prune --dir D --keep N  按保留策略清理备份（默认只演练，--yes 才真删）
  warden restore <backup> [--force] 从备份恢复（破坏性，会覆盖目标库）
  warden stuck [--older-than-min N] [--all | --limit N]
                      列出等待人工处理超时的 run（接告警用；有则退出码 3，
                      告警也没送出去则 6；默认只列 20 条）
                                     --notify 投递失败则是 6）
  warden audit-verify               校验审计链是否完整（被动过则退出码 4）
  warden audit-export               导出审计记录（JSONL/CSV，带链字段，顺带校链）
  warden rotate-credentials         把存量凭证密文重加密到当前密钥（密钥轮换）

默认连 http://127.0.0.1:8000；可用环境变量 `WARDEN_SERVER_URL` 覆盖要连的**服务地址**。
需要先启动服务：  py -m warden_agent.web.run_server

⚠️ 为什么这里用 `WARDEN_SERVER_URL` 而不是 `WARDEN_BASE_URL`：
  后者已经被 **custom 模型**占用（`model/deepseek.py` 拿它当 OpenAI 兼容端点）。
  两者曾经同名 → 配了自建模型网关之后，`warden chat` 会把请求发到那个**模型网关**上去。
  现在彻底分开：`WARDEN_SERVER_URL` = CLI 要连的 Warden 服务；`WARDEN_BASE_URL` = 模型端点。
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx


def default_base_url(env: Mapping[str, str] | None = None) -> str:
    """CLI 要连的 Warden 服务地址。`WARDEN_SERVER_URL` 可覆盖。

    刻意**不**读 `WARDEN_BASE_URL`——那是模型端点（custom provider）；
    混用的后果是 CLI 把请求发到模型网关上去。
    """
    from warden_agent.core.settings import env_str

    return env_str("WARDEN_SERVER_URL", "http://127.0.0.1:8000", env)


DEFAULT_BASE = default_base_url()


def _db_from_args(args: argparse.Namespace) -> str:
    """解析要操作的数据库路径：`--db` 优先 → `WARDEN_DB_PATH` → 本机默认文件。

    抽出来是因为**七个命令**原本各写一遍同一个表达式（`args.db or os.environ.get(...) or ...`）——
    同一个默认值散在多处正是"改一处漏一处"的来源。
    """
    from warden_agent.core.settings import env_str

    return args.db or env_str("WARDEN_DB_PATH", "warden-agent-local.db")


def _client() -> httpx.Client:
    # trust_env=False：访问本地服务不走系统代理（避免 127.0.0.1 被代理转发导致 502）
    return httpx.Client(base_url=DEFAULT_BASE, timeout=60.0, trust_env=False)


def _open_audit_store(args: argparse.Namespace) -> tuple[object, str]:
    """打开审计后端：默认 SQLite（`--db`）；`--pg` 则连 PostgreSQL（读 `WARDEN_PG_*`）。

    返回 (store, 展示标签)。多副本部署审计落在 PG 上，`audit-verify`/`audit-export`
    必须也能连 PG，否则"链校验"在最需要它的多副本场景用不了。
    """
    import os

    from warden_agent.core.settings import env_int, env_opt, env_str
    from warden_agent.web.audit import PostgresAuditStore

    if getattr(args, "pg", False):
        host = env_str("WARDEN_PG_HOST", "", os.environ).strip()
        if not host:
            _die("--pg 需要设置 WARDEN_PG_HOST（其余 WARDEN_PG_* 可选）")
        label = f"postgres://{host}/{env_str('WARDEN_PG_DB', 'warden', os.environ)}"
        store: Any
        try:
            store = PostgresAuditStore(connect_kwargs={
                "host": host,
                "port": env_int("WARDEN_PG_PORT", 5432, os.environ),
                "dbname": env_str("WARDEN_PG_DB", "warden", os.environ),
                "user": env_str("WARDEN_PG_USER", "postgres", os.environ),
                "password": env_opt("WARDEN_PG_PASSWORD", os.environ) or "",
            })
        except Exception as e:  # noqa: BLE001 - 连不上就是打不开库
            _die(f"无法连接审计库 {label}: {e}")
        return store, label

    from warden_agent.web.audit import SqliteAuditStore

    db = _db_from_args(args)
    sqlite_store: Any
    try:
        sqlite_store = SqliteAuditStore(db_path=db)
    except Exception as e:  # 打不开库（路径不对/损坏）
        _die(f"无法打开审计库 {db}: {e}")
    return sqlite_store, db


def _die(msg: str, code: int = 1) -> None:
    print(f"warden: 错误: {msg}", file=sys.stderr)
    sys.exit(code)


def _cmd_chat(args: argparse.Namespace) -> None:
    try:
        with _client() as c:
            resp = c.post(f"/chat/{args.run_id}", json={"text": args.text})
            body = resp.json()
    except httpx.HTTPError as e:
        _die(f"无法连接服务 {DEFAULT_BASE}（先启动: py -m warden_agent.web.run_server）：{e}")
    if resp.status_code != 200:
        _die(f"服务返回 {resp.status_code}: {body.get('detail', body)}")
    kind = body.get("kind")
    if kind == "needs_approval":
        ap = body.get("approval", {})
        print("需要审批:")
        print(f"  工具   : {ap.get('tool_name')}")
        print(f"  参数   : {ap.get('arguments')}")
        print(f"  原因   : {ap.get('reason')}")
        print(f"  审批   : warden approve {args.run_id}   /   warden reject {args.run_id}")
        return
    print(body.get("text", ""))


def _cmd_approvals(args: argparse.Namespace) -> None:
    try:
        with _client() as c:
            resp = c.get("/approvals")
            items = resp.json()
    except httpx.HTTPError as e:
        _die(f"无法连接服务：{e}")
    if resp.status_code != 200:
        _die(f"服务返回 {resp.status_code}")
    if not items:
        print("（审批队列为空）")
        return
    for it in items:
        print(f"run_id : {it.get('run_id')}")
        print(f"  工具 : {it.get('tool_name')}  参数: {it.get('arguments')}")
        print(f"  原因 : {it.get('reason')}")
        print(f"  审批 : warden approve {it.get('run_id')}")


def _cmd_approve(args: argparse.Namespace) -> None:
    _do_decision("approve", args.run_id)


def _cmd_reject(args: argparse.Namespace) -> None:
    _do_decision("reject", args.run_id)


def _do_decision(action: str, run_id: str) -> None:
    try:
        with _client() as c:
            resp = c.post(f"/{action}/{run_id}")
            body = resp.json()
    except httpx.HTTPError as e:
        _die(f"无法连接服务：{e}")
    if resp.status_code != 200:
        _die(f"服务返回 {resp.status_code}: {body.get('detail', body)}")
    if body.get("kind") == "needs_approval":
        print(f"已{action}，但随后又触发新的审批:")
        print(f"  工具 : {body['approval']['tool_name']}")
        return
    print(f"{action} 完成 -> 状态: {body.get('status')}")
    if body.get("text"):
        print(body["text"])


def _cmd_stream(args: argparse.Namespace) -> None:
    try:
        with _client() as c, c.stream(
            "POST", f"/chat/stream/{args.run_id}", json={"text": args.text}
        ) as resp:
            if resp.status_code != 200:
                print(resp.text, file=sys.stderr)
                sys.exit(1)
            for line in resp.iter_lines():
                if line.strip():
                    print(line)
    except httpx.HTTPError as e:
        _die(f"无法连接服务：{e}")


def _cmd_health(args: argparse.Namespace) -> None:
    try:
        with _client() as c:
            live = c.get("/health/live")
            ready = c.get("/health/ready")
    except httpx.HTTPError as e:
        _die(f"无法连接服务：{e}")
    print(f"live  {live.status_code}  {live.text}")
    print(f"ready {ready.status_code}  {ready.text}")


def _cmd_caps(args: argparse.Namespace) -> None:
    try:
        with _client() as c:
            resp = c.get("/capabilities")
    except httpx.HTTPError as e:
        _die(f"无法连接服务：{e}")
    if resp.status_code != 200:
        _die(f"服务返回 {resp.status_code}")
    body = resp.json()
    print("工具:", ", ".join(body.get("tools", [])))
    print("特性:", body.get("features"))


def _cmd_coding(args: argparse.Namespace) -> None:
    """本地跑一个编码需求（不需 HTTP 服务）：读代码 → 出 diff → 走门禁落地。"""
    from warden_agent.coding_agent import run_coding_task

    result = run_coding_task(args.requirement, args.workdir)
    print(result.text)
    if result.applied_files:
        print("\n已应用改动的文件:", ", ".join(result.applied_files))


def _cmd_finance(args: argparse.Namespace) -> None:
    """本地财务工具，不连接 Warden 服务或远程模型。"""
    from warden_agent.finance import build_finance_agent

    if args.interactive and (args.output or args.json):
        _die("交互模式不能同时导出，请用 --ask 指定要导出的报告", code=2)
    try:
        agent = build_finance_agent(
            journal=args.journal, cashbook=args.cashbook, opening=args.opening, bank=args.bank,
            bank_account=args.bank_account, claims=args.claims, rules=args.rules,
            payroll=args.payroll, excel=args.excel, aging=args.aging, assets=args.assets,
            costs=args.costs, cashflow=args.cashflow, demo=args.demo, as_json=args.json,
        )
        if args.interactive:
            print("离线财务问答。可输入 完整报告、计算工资、账龄、折旧、成本核算、"
                  "现金流预测、异常检测，输入 退出 结束。")
            while True:
                try:
                    question = input("财务> ").strip()
                except EOFError:
                    return
                if question in ("退出", "exit", "quit"):
                    return
                if question:
                    try:
                        print(agent.chat(question))
                    except ValueError as exc:
                        print(exc, file=sys.stderr)
        answer = agent.chat(args.ask)
        if args.output:
            with args.output.open("x", encoding="utf-8") as file:
                file.write(answer + "\n")
            print(f"报告已保存到 {args.output}")
        else:
            print(answer)
    except (OSError, ValueError) as exc:
        _die(str(exc), code=2)


def _cmd_finance_archive(args: argparse.Namespace) -> None:
    from warden_agent.finance.ha_archive import run_archive

    run_archive(args)


def _cmd_finance_pg(args: argparse.Namespace) -> None:
    from warden_agent.finance.pg_cli import run_pg

    run_pg(args)


def _cmd_finance_vault(args: argparse.Namespace) -> None:
    from warden_agent.finance.vault_cli import run_vault

    run_vault(args)


def _cmd_finance_ha(args: argparse.Namespace) -> None:
    from warden_agent.finance.ha_cli import run_ha

    run_ha(args)


def _cmd_finance_ops(args: argparse.Namespace) -> None:
    from warden_agent.finance.ops_cli import run_ops

    run_ops(args)


def _cmd_finance_console(args: argparse.Namespace) -> None:
    from warden_agent.finance.console_server import run_console

    run_console(args)


def _cmd_finance_books(args: argparse.Namespace) -> None:
    from warden_agent.finance.books_cli import run_books

    run_books(args)


def _cmd_ledger(args: argparse.Namespace) -> None:
    from warden_agent.finance.journal_cli import run_ledger

    run_ledger(args)


def _cmd_payroll(args: argparse.Namespace) -> None:
    from warden_agent.finance.payroll_cli import run_payroll

    run_payroll(args)


def _cmd_recover(args: argparse.Namespace) -> None:
    """读取存档点，输出跨 Run 恢复计划；`--apply` 则真正执行一轮恢复。

    默认**只判断不执行**（打印计划）。加 `--apply` 会用 `RecoveryWorker` 真正续跑：
    该续的续、该重试的重试（超上限不再试）、等人工的不碰、终态的跳过。

    ⚠️ 真跑起来需要与原会话一致的模型/工具/策略装配（`build_agent(...)` 的参数）。
    这里用默认装配（离线假模型、无工具），够验证链路与离线场景；生产请在自己的
    工作进程里用同一套装配构造 `RecoveryWorker`（见 `runtime/worker.py`）。
    """
    import json

    from warden_agent.runtime.checkpoint import checkpoint_store_for
    from warden_agent.runtime.recovery import RecoveryController
    from warden_agent.store.sqlite import SqliteStore

    db = _db_from_args(args)
    try:
        store = SqliteStore(db)
    except Exception as e:  # 打不开库（路径不对/损坏）
        _die(f"无法打开存档库 {db}: {e}")
    cp_store = checkpoint_store_for(store)
    assert cp_store is not None  # SqliteStore 一定支持 checkpoint
    controller = RecoveryController(cp_store)

    if args.apply:
        _apply_recovery(store, cp_store, controller, args)
        return

    plan = controller.plan()

    owner = args.owner
    def _visible(run_id: str) -> bool:
        if not owner:
            return True
        run = store.load_run(run_id)
        return run is not None and run.user_id == owner

    groups = {
        "该续跑 (resume)": plan.to_resume,
        "该重试 (retry)": plan.to_retry,
        "等待人工 (await_human)": plan.awaiting_human,
        "已终态 (skip)": plan.terminal,
    }
    if args.json:
        payload = {
            "db": db,
            "decisions": {k: v for k, v in plan.decisions.items() if _visible(k)},
            "to_resume": [c.to_dict() for c in plan.to_resume if _visible(c.run_id)],
            "to_retry": [c.to_dict() for c in plan.to_retry if _visible(c.run_id)],
            "awaiting_human": [c.to_dict() for c in plan.awaiting_human if _visible(c.run_id)],
            "terminal": [c.to_dict() for c in plan.terminal if _visible(c.run_id)],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    total = sum(1 for k in plan.decisions if _visible(k))
    if total == 0:
        print(f"存档库 {db} 里没有可恢复的 run（可能从未运行过，或已全部处理）。")
        return
    print(f"存档库: {db}")
    for title, cps in groups.items():
        rows = [c for c in cps if _visible(c.run_id)]
        if not rows:
            continue
        print(f"\n{title}  ({len(rows)})")
        for cp in rows:
            print(
                f"  {cp.run_id:<28} 状态={cp.status.name:<16} "
                f"迭代={cp.iteration} 步骤={cp.step} 尝试={cp.attempts}"
            )
    print("\n（以上只是计划；真正续跑请加 --apply）")


def _cmd_backup(args: argparse.Namespace) -> None:
    """做一份一致性备份（SQLite 在线备份 API，不需要停服务）。"""
    from warden_agent.runtime.backup import BackupError, backup_sqlite

    db = _db_from_args(args)
    try:
        info = backup_sqlite(db, args.dest or None)
    except BackupError as e:
        _die(str(e))
    print(f"备份完成：{info['backup']}")
    print(f"  源库：{info['source']}")
    print(f"  大小：{info['bytes']} 字节｜校验：{info['verified']}")
    if args.keep:
        _prune_after_backup(Path(str(info["backup"])).parent, args.keep, args.dry_run)


def _prune_after_backup(directory: Path, keep: int, dry_run: bool) -> None:
    """备份后按保留策略清理旧备份（`--keep N`）。"""
    from typing import cast

    from warden_agent.runtime.backup import BackupError, prune_backups

    try:
        result = prune_backups(directory, keep, dry_run=dry_run)
    except BackupError as e:
        _die(str(e))
    tail = "（演练，未真删）" if result["dry_run"] else ""
    removed = cast("list[str]", result["removed"])
    print(f"保留策略 keep={keep}{tail}：目录内 {result['found']} 份，保留 {result['kept']}，"
          f"待删/已删 {len(removed)}")
    for path in removed:
        print(f"  - {path}")


def _cmd_backup_prune(args: argparse.Namespace) -> None:
    """按保留策略清理备份目录（默认**只演练**，加 `--yes` 才真删）。

    删除不可逆，所以默认干跑：先看清要删什么，再决定。
    """
    from typing import cast

    from warden_agent.runtime.backup import BackupError, prune_backups

    dry_run = not args.yes
    try:
        result = prune_backups(args.dir, args.keep, pattern=args.pattern, dry_run=dry_run)
    except BackupError as e:
        _die(str(e))
    removed = cast("list[str]", result["removed"])
    print(f"目录：{result['directory']}（匹配 {result['pattern']}）")
    print(f"共 {result['found']} 份，保留最近 {args.keep} 份，"
          f"{'待删' if dry_run else '已删'} {len(removed)} 份"
          + ("（演练，未真删；确认无误加 --yes）" if dry_run else ""))
    for path in removed:
        print(f"  - {path}")


def _cmd_backup_pg(args: argparse.Namespace) -> None:
    """PostgreSQL 备份（`pg_dump -Fc` + 产物校验）。

    密码走 `PGPASSWORD` 环境变量（libpq 的标准变量名），**不放命令行**——
    命令行参数会出现在 `ps` 与 shell history 里。
    """
    from warden_agent.core.settings import env_opt
    from warden_agent.runtime.backup import BackupError, backup_postgres

    params = {
        "host": args.host, "port": args.port,
        "dbname": args.dbname, "user": args.user,
        "password": env_opt("PGPASSWORD"),
    }
    try:
        info = backup_postgres(
            params, args.dest or None,
            pg_dump_bin=args.pg_dump, pg_restore_bin=args.pg_restore,
        )
    except BackupError as e:
        _die(str(e))
    print(f"备份完成：{info['backup']}")
    print(f"  源库：{info['source']}")
    print(f"  大小：{info['bytes']} 字节｜格式：{info['format']}｜校验：{info['verified']}")
    if args.keep:
        _prune_after_backup(Path(str(info["backup"])).parent, args.keep, args.dry_run)


def _cmd_restore(args: argparse.Namespace) -> None:
    """从备份恢复。目标库已存在时必须显式 --force（恢复是破坏性操作）。"""
    from warden_agent.runtime.backup import BackupError, restore_sqlite

    db = _db_from_args(args)
    try:
        info = restore_sqlite(args.backup, db, overwrite=args.force)
    except BackupError as e:
        _die(str(e))
    print(f"恢复完成：{info['backup']} → {info['restored_to']}")
    print(f"  大小：{info['bytes']} 字节｜校验：{info['verified']}")
    print("  ⚠️ 请确认该库当前没有别的进程在用（服务应已停止）")


def _stuck_limit(args: argparse.Namespace) -> int | None:
    """`stuck` 的列数上界：`--all` / `--limit 0` = 不设上限，`--limit N` = 最多 N 条。

    什么都不给时用默认的 `ALERT_LIST_LIMIT`（20）。

    第五十七批：`--limit` 曾经**只写在文档里**（CHANGELOG 与 `docs/operations.md` 都写了
    `--limit N`），而 argparse 里从来没有这个参数——`warden stuck --limit 3` 直接
    `unrecognized arguments`（退出码 2）。所以逃逸口本身也得有守卫（见
    `tests/test_cli_stuck_notify.py::test_文档里写的_stuck_参数必须真的存在`）。
    """
    if getattr(args, "all", False):
        return None
    given = getattr(args, "limit", None)
    if given is None:
        from warden_agent.runtime.alerting import ALERT_LIST_LIMIT

        return ALERT_LIST_LIMIT
    return None if given <= 0 else given


def _cmd_stuck(args: argparse.Namespace) -> None:
    """列出"等待人工处理超时"的 run —— 可直接接 cron 告警（有输出就该有人看）。"""
    import json

    from warden_agent.runtime.alerting import (
        describe_stuck,
        stuck_awaiting_human,
    )
    from warden_agent.runtime.checkpoint import checkpoint_store_for
    from warden_agent.store.sqlite import SqliteStore

    db = _db_from_args(args)
    try:
        store = SqliteStore(db)
    except Exception as e:  # 打不开库
        _die(f"无法打开存档库 {db}: {e}")
    cp_store = checkpoint_store_for(store)
    assert cp_store is not None

    runs = stuck_awaiting_human(
        store, cp_store,
        older_than_seconds=args.older_than_min * 60.0,
        owner=args.owner or None,
    )
    lost_alert = False
    if getattr(args, "notify", False):
        # 把结论真正投递出去（webhook / Alertmanager 接收端）；未配通道则是空实现。
        # 投递的**成败必须说出来**：以前这里只看“命中几个 Run”，于是未配通道（NullNotifier，
        # send 恒 False）和 webhook 连不上时都照样打印「已投递告警」——值班的人以为有人被叫醒了，
        # 实际一条都没出去（第五十六批）。
        from warden_agent.runtime.notify import notifier_from_env, notify_stuck

        notifier = notifier_from_env()
        outcome = notify_stuck(
            store, cp_store, notifier,
            older_than_seconds=args.older_than_min * 60.0,
            owner=args.owner or None,
        )
        if outcome.found and outcome.delivered:
            # `--json` 时 stdout 必须是**纯 JSON**（机器读），所以人话一律走 stderr；
            # 非 --json 时两边都写（人只看 stdout，cron 两边都能收）
            msg = f"已投递告警：{outcome.found} 个 Run（通道 {outcome.channel}）"
            print(msg, file=sys.stderr)
            if not args.json:
                print(msg)
        elif outcome.found:
            lost_alert = True
            why = (
                "未配置告警通道（WARDEN_ALERT_WEBHOOK_URL 为空；空实现不发任何请求）"
                if outcome.channel == "NullNotifier"
                else "通道投递失败（webhook 返非 2xx / 连不上 / 超时；原因见日志 warning）"
            )
            msg = f"⚠️ 告警未投递：{outcome.found} 个 Run（通道 {outcome.channel}）——{why}"
            print(msg, file=sys.stderr)
            if not args.json:
                print(msg)
    # 输出有上界（第五十七批）：默认只列最该先看的 ALERT_LIST_LIMIT 个，`--all` 才全量。
    # 首行始终是真实总数、末尾写明省略了多少——「少给了」必须说出来。
    limit = _stuck_limit(args)
    shown = runs if limit is None else runs[:limit]
    if args.json:
        # 形状保持是**列表**（改形状会打破消费方），但同样有上界；
        # 被省略的个数走 stderr（同「--json 时人话只走 stderr」的约定）
        print(json.dumps(
            [{"run_id": r.run_id, "status": r.status,
              "waiting_seconds": r.waiting_seconds, "detail": r.detail} for r in shown],
            ensure_ascii=False, indent=2,
        ))
        if len(shown) < len(runs):
            print(
                f"⚠️ 只列出了 {len(shown)} 个（共 {len(runs)} 个）；要全量加 --all",
                file=sys.stderr,
            )
    else:
        print(describe_stuck(runs, limit=limit))
    # 有需要人工处理的就返回非 0，便于 cron/监控用退出码判断
    if runs:
        # 3 = 有人等着处理；6 = 有人等着处理**且**告警没送出去（比 3 更严重：值班不会知道）
        raise SystemExit(6 if lost_alert else 3)


def _cmd_audit_verify(args: argparse.Namespace) -> None:
    """校验审计链是否完整（防篡改的兑现方式：改了必然被发现）。

    有输出即代表**审计被人动过**（字段被改 / 中间被删 / 被重排），返回非 0 便于接巡检告警。
    """
    import json

    store, label = _open_audit_store(args)

    ok, detail = store.verify_chain()  # type: ignore[attr-defined]
    if args.json:
        print(json.dumps({"ok": ok, "detail": detail, "db": label}, ensure_ascii=False))
    else:
        print(("✅ " if ok else "❌ ") + detail)
    if not ok:
        # 审计被动过是**需要人立刻看**的事件，用非 0 退出码让巡检能报警
        raise SystemExit(4)


def _safe_export_name(name: str) -> str:
    """校验导出文件名：只允许**纯文件名**（不许带目录、`..`、盘符、反斜杠）。

    导出物集中落在 `--out-dir` 指定的目录里，文件名由本函数把关，
    所以"写到哪"完全由 out-dir 决定，文件名无法把写入引到别处。
    """
    text = (name or "").strip()
    if not text:
        raise ValueError("导出文件名不能为空")
    if "\\" in text or "/" in text or ".." in text or text.startswith("."):
        raise ValueError(f"导出文件名必须是纯文件名（不含目录/..）：{name!r}")
    if len(text) > 3 and text[1] == ":":  # Windows 盘符
        raise ValueError(f"导出文件名不能带盘符：{name!r}")
    return text


def _utc_stamp() -> str:
    """UTC 时间戳（用于导出文件默认命名，如 20260922T120000Z）。"""
    import datetime as _dt

    return _dt.datetime.now(_dt.UTC).strftime("%Y%m%dT%H%M%SZ")


def _cmd_audit_export(args: argparse.Namespace) -> None:
    """导出审计记录（JSONL / CSV），并**顺带校验链是否完整**。

    用途：归档 / 取证 / 交给审计方。导出**带上链字段**（id / prev_hash / hash），
    接收方可以拿同样的 `WARDEN_AUDIT_KEY` 独立复核这份导出有没有被动过——
    只导出内容的话，它只是一份"看起来对"的表格。

    产物落在 `--out-dir`（默认 `./audit-exports/`）下的一个文件里；文件名可用 `--name` 指定，
    只接受**纯文件名**（不带目录/`..`/盘符）——所以"写到哪"完全由 out-dir 决定。
    这是本机运维命令（直接读库、按操作者权限写盘），不是 HTTP 接口。

    退出码：0 正常；**4 = 链已断**（导出仍会写出，便于取证，但要立刻报警）；1 = 打不开库/写不出去。
    """
    import csv
    import json
    from pathlib import Path

    store, label = _open_audit_store(args)

    chain_ok, detail = store.verify_chain()  # type: ignore[attr-defined]
    rows = store.export_records(after_id=args.after_id, limit=args.limit)  # type: ignore[attr-defined]

    suffix = "csv" if args.format == "csv" else "jsonl"
    try:
        safe_name = _safe_export_name(args.name or f"audit-{_utc_stamp()}.{suffix}")
    except ValueError as e:
        _die(str(e))
    out_dir = Path(args.out_dir).expanduser()
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        _die(f"无法创建导出目录 {out_dir}: {e}")
    target_path = out_dir / safe_name

    try:
        with target_path.open("w", encoding="utf-8", newline="") as fh:
            if args.format == "csv":
                fields = [
                    "id", "at", "correlation_id", "tenant_id", "principal_type",
                    "principal_id", "product_id", "operation", "run_id", "method",
                    "path", "status", "prev_hash", "hash",
                ]
                writer = csv.DictWriter(fh, fieldnames=fields)
                writer.writeheader()
                for row in rows:
                    writer.writerow(row)
            else:  # jsonl（默认）
                for row in rows:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError as e:
        _die(f"无法写入 {target_path}: {e}")

    print(f"导出 {len(rows)} 条（after_id={args.after_id}"
          + (f", limit={args.limit}" if args.limit else "")
          + f"）→ {target_path}")
    print(("✅ " if chain_ok else "❌ ") + detail)
    if not chain_ok:
        # 链断了要立刻让人知道：数据已导出，但"这份审计被动过"
        raise SystemExit(4)


def _open_run_store(args: argparse.Namespace) -> tuple[object, object]:
    """打开主存储 + 配套记忆库：默认 SQLite（`--db`）；`--pg` 则连 PostgreSQL。"""
    import os

    from warden_agent.core.settings import env_int, env_opt, env_str

    if getattr(args, "pg", False):
        host = env_str("WARDEN_PG_HOST", "", os.environ).strip()
        if not host:
            _die("--pg 需要设置 WARDEN_PG_HOST（其余 WARDEN_PG_* 可选）")
        from warden_agent.memory import PostgresMemoryStore
        from warden_agent.store.postgres import PostgresStore

        params = {
            "host": host,
            "port": env_int("WARDEN_PG_PORT", 5432, os.environ),
            "dbname": env_str("WARDEN_PG_DB", "warden", os.environ),
            "user": env_str("WARDEN_PG_USER", "postgres", os.environ),
            "password": env_opt("WARDEN_PG_PASSWORD", os.environ) or "",
        }
        try:
            store: object = PostgresStore(**params)  # type: ignore[arg-type]
        except Exception as e:  # noqa: BLE001
            _die(f"无法连接 {host}: {e}")
        return store, PostgresMemoryStore(conn=store.new_connection())  # type: ignore[attr-defined]

    from warden_agent.memory import SqliteMemoryStore
    from warden_agent.store.sqlite import SqliteStore

    db = _db_from_args(args)
    try:
        store = SqliteStore(db)
    except Exception as e:  # noqa: BLE001
        _die(f"无法打开存档库 {db}: {e}")
    return store, SqliteMemoryStore(db)


def _cmd_prune(args: argparse.Namespace) -> None:
    """按保留策略清扫：幂等表（TTL）/ 限流计数 / 过期记忆。可接 cron 定时跑。"""
    import contextlib
    import json

    from warden_agent.runtime.maintenance import sweep

    store, memory = _open_run_store(args)
    try:
        counts = sweep(
            store,
            idempotency_ttl_s=args.ttl_hours * 3600.0,
            memory_repository=memory,
        )
    finally:
        for obj in (memory, store):
            with contextlib.suppress(Exception):
                obj.close()  # type: ignore[attr-defined]
    if args.json:
        print(json.dumps(counts, ensure_ascii=False))
    else:
        print(
            f"清扫完成：幂等 {counts['idempotency']} 条"
            f"｜限流 {counts['rate_limits']} 条｜记忆 {counts['memories']} 条"
        )


def _cmd_audit_archive(args: argparse.Namespace) -> None:
    """把审计记录归档成**只追加**的证据包（新文件 + 清单登记，绝不覆盖已有归档）。

    退出码：0 正常；**4 = 审计链已断**（归档仍写出，便于取证，但要立刻报警）；1 = 打不开库。
    """
    from warden_agent.runtime.archive import archive_records

    store, label = _open_audit_store(args)
    chain_ok, detail = store.verify_chain()  # type: ignore[attr-defined]
    rows = store.export_records(after_id=args.after_id, limit=args.limit)  # type: ignore[attr-defined]
    try:
        info = archive_records(args.dir, rows, name=args.name or None)
    except (FileExistsError, ValueError) as e:
        _die(str(e))
    print(f"归档 {len(rows)} 条（来源 {label}）→ {info['file']}"
          f"｜sha256={info['sha256'][:16]}…")
    print(("✅ " if chain_ok else "❌ ") + detail)
    if not chain_ok:
        raise SystemExit(4)


def _cmd_audit_archive_verify(args: argparse.Namespace) -> None:
    """校验归档目录：清单链完整 + 每个文件 sha256 与清单一致。链断则退出码 4。"""
    import json

    from warden_agent.runtime.archive import verify_archive

    ok, detail = verify_archive(args.dir)
    if args.json:
        print(json.dumps({"ok": ok, "detail": detail, "dir": args.dir}, ensure_ascii=False))
    else:
        print(("✅ " if ok else "❌ ") + detail)
    if not ok:
        raise SystemExit(4)


def _cmd_rotate_credentials(args: argparse.Namespace) -> None:
    """把存量凭证密文从旧密钥重加密到当前密钥（轮换的第二半）。

    用法：先把新密钥配成 `WARDEN_CREDENTIAL_KEY`、旧密钥放进
    `WARDEN_CREDENTIAL_OLD_KEYS`，跑本命令完成重加密，确认无误后再摘掉旧密钥。
    不做这一步直接换密钥 = 存量凭证全部解不开。

    存储后端与其它命令一致：默认 SQLite（`--db`），`--pg` 则连 PostgreSQL——
    多副本部署的凭证落在 PG 上，不接 `--pg` 就永远轮换不了它们。
    """
    import contextlib
    import json
    from typing import cast

    from warden_agent.credential.broker import default_broker
    from warden_agent.credential.vault import CredentialVault, rotate_credentials

    store, memory = _open_run_store(args)  # 复用同一套后端解析（含 --pg）
    try:
        broker = default_broker(os.environ, vault=cast(CredentialVault, store))
        # 作用域：默认只处理部署级；多用户各自导入的 key 用 --scope 逐个指定（或 --all-scopes）
        scopes = [s for s in (args.scope or "").split(",") if s]
        extra = _scopes_in_store(store) if args.all_scopes else ()
        report = rotate_credentials(
            store, broker._cipher, scopes or ("",), extra_scopes=extra  # noqa: SLF001
        )
    finally:
        for obj in (memory, store):
            with contextlib.suppress(Exception):
                obj.close()  # type: ignore[attr-defined]

    if args.json:
        print(json.dumps(
            {"scanned": report.scanned, "rotated": report.rotated,
             "already_current": report.already_current, "failed": list(report.failed)},
            ensure_ascii=False, indent=2,
        ))
    else:
        print(report.describe())
    if not report.ok:
        # 有解不开的凭证 → 不能假装轮换成功（那些密文还是旧密钥，摘掉旧密钥就永久损失）
        raise SystemExit(5)


def _scopes_in_store(store: Any) -> list[str]:
    """列出库里出现过的所有凭证作用域（给 `--all-scopes` 用）。

    `store` 是 SqliteStore / PostgresStore，这里只读它的连接，取 distinct scope。
    取不到（表不存在 / 连接异常）就当作没有额外作用域，不因此中断轮换。
    """
    conn = getattr(store, "conn", None)
    if conn is None:
        return []
    try:
        rows = conn.execute("SELECT DISTINCT scope FROM credentials").fetchall()
    except Exception:  # noqa: BLE001 - 表不存在 / 连接异常
        return []
    return [str(r[0]) for r in rows]


def _apply_recovery(
    store: Any, cp_store: Any, controller: Any, args: argparse.Namespace
) -> None:
    """`recover --apply`：用默认装配真正执行一轮恢复，并打印每个 run 的处置。"""
    from warden_agent.agent import build_agent
    from warden_agent.core.settings import env_bool
    from warden_agent.runtime.locking import run_lock_for
    from warden_agent.runtime.worker import RecoveryWorker

    # Run 级锁：多副本下同一个 run 可能同时出现在两边的恢复计划里，没有闸门就会
    # 两边一起写、后写覆盖前写。开了 WARDEN_SHARED_STATE 就用存储里的共享锁。
    lock = run_lock_for(store, shared=env_bool("WARDEN_SHARED_STATE", False))
    agent = build_agent(store=store)
    worker = RecoveryWorker(controller, agent.session_factory, lock=lock)
    actions = worker.run_once()
    if not actions:
        print("没有需要处理的 run。")
        return
    print(f"执行一轮恢复，共 {len(actions)} 个 run：")
    for a in actions:
        detail = f"  {a.detail}" if a.detail else ""
        print(f"  {a.run_id:<28} {a.action}{detail}")


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="warden", description="Warden Agent 命令行")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_chat = sub.add_parser("chat", help="送一句话给 Agent")
    p_chat.add_argument("run_id")
    p_chat.add_argument("text")
    p_chat.set_defaults(func=_cmd_chat)

    p_stream = sub.add_parser("stream", help="流式对话")
    p_stream.add_argument("run_id")
    p_stream.add_argument("text")
    p_stream.set_defaults(func=_cmd_stream)

    sub.add_parser("approvals", help="查看待审批队列").set_defaults(func=_cmd_approvals)

    p_appr = sub.add_parser("approve", help="批准某 run 的审批")
    p_appr.add_argument("run_id")
    p_appr.set_defaults(func=_cmd_approve)

    p_rej = sub.add_parser("reject", help="拒绝某 run 的审批")
    p_rej.add_argument("run_id")
    p_rej.set_defaults(func=_cmd_reject)

    sub.add_parser("health", help="健康检查").set_defaults(func=_cmd_health)
    sub.add_parser("caps", help="列出能力").set_defaults(func=_cmd_caps)

    p_coding = sub.add_parser("coding", help="本地跑一个编码需求（读代码→出diff→门禁落地）")
    p_coding.add_argument("requirement")
    p_coding.add_argument("--workdir", default=".", help="git 仓库根目录（默认当前目录）")
    p_coding.set_defaults(func=_cmd_coding)

    finance = sub.add_parser("finance", help="离线财务核算、审计和经营分析（Excel / CSV）")
    finance.add_argument("--demo", action="store_true", help="使用内置模拟账表")
    finance.add_argument("--journal", type=Path, help="凭证分录 CSV")
    finance.add_argument("--cashbook", type=Path, help="用已分类收支 CSV 生成分录草稿")
    finance.add_argument("--opening", type=Path, help="导入期初的科目余额 CSV")
    finance.add_argument("--bank", type=Path, help="单个银行账户的流水 CSV")
    finance.add_argument("--bank-account", default="银行存款", help="对应账面科目")
    finance.add_argument("--claims", type=Path, help="报销明细 CSV")
    finance.add_argument("--rules", type=Path, help="报销制度 CSV")
    finance.add_argument("--payroll", type=Path, help="工资试算与已发金额核对 CSV")
    finance.add_argument("--excel", type=Path, help="按表头自动识别 .xlsx 工作簿")
    finance.add_argument("--aging", type=Path, help="应收应付未结余额 CSV")
    finance.add_argument("--assets", type=Path, help="固定资产及折旧参数 CSV")
    finance.add_argument("--costs", type=Path, help="生产批次与当月制造费用 CSV")
    finance.add_argument("--cashflow", type=Path, help="现金流历史月报 CSV")
    mode = finance.add_mutually_exclusive_group()
    mode.add_argument("--ask", default="完整报告", help="如 2026年9月有哪些报销超标")
    mode.add_argument("-i", "--interactive", action="store_true", help="连续本地问答")
    finance.add_argument("--json", action="store_true", help="输出结构化报告，含配对明细")
    finance.add_argument("--output", type=Path, help="新建报告文件，禁止覆盖")
    finance.set_defaults(func=_cmd_finance)

    from warden_agent.finance.books_cli import configure_books
    from warden_agent.finance.console_server import configure_console
    from warden_agent.finance.ha_archive import configure_archive
    from warden_agent.finance.ha_cli import configure_ha
    from warden_agent.finance.journal_cli import configure_ledger
    from warden_agent.finance.ops_cli import configure_ops
    from warden_agent.finance.payroll_cli import configure_payroll
    from warden_agent.finance.pg_cli import configure_pg
    from warden_agent.finance.vault_cli import configure_vault

    archive = sub.add_parser("finance-archive", help="财务仲裁库加密归档和离线核验")
    configure_archive(archive)
    archive.set_defaults(func=_cmd_finance_archive)

    pg = sub.add_parser("finance-pg", help="PostgreSQL 财务账套、迁移和并行服务")
    configure_pg(pg)
    pg.set_defaults(func=_cmd_finance_pg)

    vault = sub.add_parser("finance-vault", help="财务文件加密与换钥")
    configure_vault(vault)
    vault.set_defaults(func=_cmd_finance_vault)

    ha = sub.add_parser("finance-ha", help="单机写入队列与双机自动切换")
    configure_ha(ha)
    ha.set_defaults(func=_cmd_finance_ha)

    ops = sub.add_parser("finance-ops", help="本地管理员账库检查、快照和容灾恢复")
    configure_ops(ops)
    ops.set_defaults(func=_cmd_finance_ops)

    payroll = sub.add_parser("payroll", help="本地工资批次、审批与独立银行回单对账")
    configure_payroll(payroll)
    payroll.set_defaults(func=_cmd_payroll)

    console = sub.add_parser("finance-console", help="本机财务管理后台")
    configure_console(console)
    console.set_defaults(func=_cmd_finance_console)

    books = sub.add_parser("finance-books", help="总账、三大报表、业务核算和规则回放")
    configure_books(books)
    books.set_defaults(func=_cmd_finance_books)

    ledger = sub.add_parser("ledger", help="多账套凭证、月度报表与双人月结")
    configure_ledger(ledger)
    ledger.set_defaults(func=_cmd_ledger)

    p_recover = sub.add_parser("recover", help="跨 Run 恢复计划（读存档点，只判断不执行）")
    p_recover.add_argument(
        "--db", default="", help="存档库路径（默认取 WARDEN_DB_PATH，再退到本地默认库）"
    )
    p_recover.add_argument("--owner", default="", help="只看某个用户的 run（默认全部）")
    p_recover.add_argument("--json", action="store_true", help="以 JSON 输出（便于脚本消费）")
    p_recover.add_argument(
        "--apply", action="store_true",
        help="真正执行一轮恢复（默认只打印计划；用默认模型/工具装配，见命令文档）",
    )
    p_recover.set_defaults(func=_cmd_recover)

    p_backup = sub.add_parser("backup", help="做一份一致性备份（不需要停服务）")
    p_backup.add_argument(
        "dest", nargs="?", default="", help="备份文件路径（默认带时间戳自动命名）"
    )
    p_backup.add_argument("--db", default="", help="源库路径（默认取 WARDEN_DB_PATH）")
    p_backup.add_argument("--keep", type=int, default=0, help="备份后只保留最近 N 份（0 = 不清）")
    p_backup.add_argument("--dry-run", action="store_true", help="保留策略只演练、不真删")
    p_backup.set_defaults(func=_cmd_backup)

    p_restore = sub.add_parser("restore", help="从备份恢复（破坏性：会覆盖目标库）")
    p_restore.add_argument("backup", help="备份文件路径")
    p_restore.add_argument("--db", default="", help="目标库路径（默认取 WARDEN_DB_PATH）")
    p_restore.add_argument("--force", action="store_true", help="目标库已存在时确认覆盖")
    p_restore.set_defaults(func=_cmd_restore)

    p_bpg = sub.add_parser("backup-pg", help="PostgreSQL 备份（pg_dump -Fc + 产物校验）")
    p_bpg.add_argument("--host", default="localhost", help="数据库主机（默认 localhost）")
    p_bpg.add_argument("--port", default="5432", help="端口（默认 5432）")
    p_bpg.add_argument("--dbname", required=True, help="库名")
    p_bpg.add_argument("--user", default="", help="用户名")
    p_bpg.add_argument("--dest", default="", help="备份文件路径（默认按时间自动命名）")
    p_bpg.add_argument("--pg-dump", default="pg_dump", help="pg_dump 可执行文件（默认取 PATH）")
    p_bpg.add_argument("--pg-restore", default="pg_restore", help="pg_restore（用于校验产物）")
    p_bpg.add_argument("--keep", type=int, default=0, help="备份后只保留最近 N 份（0 = 不清）")
    p_bpg.add_argument("--dry-run", action="store_true", help="保留策略只演练、不真删")
    p_bpg.set_defaults(func=_cmd_backup_pg)

    p_prune = sub.add_parser(
        "backup-prune", help="按保留策略清理备份目录（默认只演练，--yes 才真删）"
    )
    p_prune.add_argument("--dir", required=True, help="备份目录")
    p_prune.add_argument("--keep", type=int, required=True, help="保留最近 N 份")
    p_prune.add_argument("--pattern", default="*.backup-*", help="匹配的备份文件名模式")
    p_prune.add_argument("--yes", action="store_true", help="确认真删（不加则只演练）")
    p_prune.set_defaults(func=_cmd_backup_prune)

    p_stuck = sub.add_parser("stuck", help="列出等待人工处理超时的 run（接告警用）")
    p_stuck.add_argument(
        "--older-than-min", type=float, default=60.0, help="超过多少分钟算超时（默认 60）"
    )
    p_stuck.add_argument("--owner", default="", help="只看某个用户的 run（默认全部）")
    p_stuck.add_argument("--db", default="", help="存档库路径（默认取 WARDEN_DB_PATH）")
    p_stuck.add_argument("--json", action="store_true", help="以 JSON 输出")
    p_stuck.add_argument("--notify", action="store_true",
                         help="同时投递告警到 WARDEN_ALERT_WEBHOOK_URL；未配则**明确报未投递**"
                              "（退出码 6），不再显示成已投递")
    p_stuck.add_argument("--all", action="store_true",
                         help="列出全部命中（默认只列最该先看的 20 个：告警消息有体积上限，"
                              "5000 个 Run 会渲染出 1.29MB，接收端会拒绝，恰好在最需要告警时）")
    p_stuck.add_argument(
        "--limit",
        type=int,
        default=None,
        metavar="N",
        help="最多列几条（默认 20；0 = 不设上限，与 --all 等价）",
    )
    p_stuck.set_defaults(func=_cmd_stuck)

    p_audit = sub.add_parser("audit-verify", help="校验审计链是否完整（防篡改巡检）")
    p_audit.add_argument("--db", default="", help="审计库路径（默认取 WARDEN_DB_PATH）")
    p_audit.add_argument("--pg", action="store_true",
                         help="连 PostgreSQL 审计库（读 WARDEN_PG_*；多副本部署用）")
    p_audit.add_argument("--json", action="store_true", help="以 JSON 输出")
    p_audit.set_defaults(func=_cmd_audit_verify)

    p_export = sub.add_parser(
        "audit-export", help="导出审计记录（JSONL/CSV，顺带校验链是否完整）"
    )
    p_export.add_argument("--db", default="", help="审计库路径（默认取 WARDEN_DB_PATH）")
    p_export.add_argument("--pg", action="store_true",
                          help="连 PostgreSQL 审计库（读 WARDEN_PG_*；多副本部署用）")
    p_export.add_argument(
        "--out-dir", default="audit-exports", help="导出目录（默认 ./audit-exports）"
    )
    p_export.add_argument("--name", default="", help="导出文件名（纯文件名，默认按时间自动命名）")
    p_export.add_argument("--format", choices=["jsonl", "csv"], default="jsonl", help="导出格式")
    p_export.add_argument(
        "--after-id", type=int, default=0, help="只导出 id 大于该值的记录（增量导出）"
    )
    p_export.add_argument("--limit", type=int, default=0, help="最多导出多少条（0 = 全部）")
    p_export.set_defaults(func=_cmd_audit_export)

    p_archive = sub.add_parser(
        "audit-archive", help="把审计记录归档成只追加的证据包（新文件 + 清单登记）"
    )
    p_archive.add_argument("--db", default="", help="审计库路径（默认取 WARDEN_DB_PATH）")
    p_archive.add_argument("--pg", action="store_true",
                           help="连 PostgreSQL 审计库（读 WARDEN_PG_*）")
    p_archive.add_argument("--dir", required=True, help="归档目录（清单 manifest.jsonl 落这里）")
    p_archive.add_argument("--name", default="", help="归档文件名（纯文件名，默认按时间命名）")
    p_archive.add_argument("--after-id", type=int, default=0, help="只归档 id 大于该值的记录")
    p_archive.add_argument("--limit", type=int, default=0, help="最多归档多少条（0 = 全部）")
    p_archive.set_defaults(func=_cmd_audit_archive)

    p_archive_v = sub.add_parser(
        "audit-archive-verify", help="校验审计归档（清单链 + 文件 sha256）；断链退出码 4"
    )
    p_archive_v.add_argument("--dir", required=True, help="归档目录")
    p_archive_v.add_argument("--json", action="store_true", help="以 JSON 输出")
    p_archive_v.set_defaults(func=_cmd_audit_archive_verify)

    p_prune = sub.add_parser(
        "prune", help="按保留策略清扫（幂等表 TTL / 限流计数 / 过期记忆）"
    )
    p_prune.add_argument("--db", default="", help="存档库路径（默认取 WARDEN_DB_PATH）")
    p_prune.add_argument("--pg", action="store_true",
                         help="连 PostgreSQL（读 WARDEN_PG_*；多副本部署用）")
    p_prune.add_argument("--ttl-hours", type=float, default=24.0,
                         help="幂等记录保留小时数（默认 24）")
    p_prune.add_argument("--json", action="store_true", help="以 JSON 输出")
    p_prune.set_defaults(func=_cmd_prune)

    p_rotate = sub.add_parser(
        "rotate-credentials", help="把存量凭证密文重加密到当前密钥（密钥轮换的第二半）"
    )
    p_rotate.add_argument("--db", default="", help="凭证库路径（默认取 WARDEN_DB_PATH）")
    p_rotate.add_argument("--pg", action="store_true",
                          help="连 PostgreSQL 凭证库（读 WARDEN_PG_*；多副本部署用）")
    p_rotate.add_argument("--scope", default="", help="只处理这些作用域（逗号分隔，默认部署级）")
    p_rotate.add_argument("--all-scopes", action="store_true", help="处理库里出现过的全部作用域")
    p_rotate.add_argument("--json", action="store_true", help="以 JSON 输出")
    p_rotate.set_defaults(func=_cmd_rotate_credentials)
    return p


def main(argv: list[str] | None = None) -> None:
    # 审计/审批这些命令的成败是用 `✅`/`❌` 报的；中文 Windows 的 cp936 写不出它们，
    # 会在 reporting 那一行崩掉（而不是在判断那一行）——取证装置不能死于打印。
    from warden_agent.core.console import force_utf8_stdio

    force_utf8_stdio()
    args = _build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
