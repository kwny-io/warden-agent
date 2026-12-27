# Warden 第七阶段联合验收

[部署和迁移](finance-phase7.md) · [全部待办](finance-backlog.md) · [原始架构](Warden-Agent-企业级财务架构与工程化建议.md)

主会话统一集成三个窗口和三个子 agent 的交付，在 Windows 本机运行独立 PostgreSQL、临时账套、回环 HTTPS 服务。所有数据均为模拟数据。下列数字取主会话独立复跑，不能外推为生产容量或切换承诺。

## 分工与交付

| 分工 | 可复核的实现 | 结果 |
| --- | --- | --- |
| 窗口 01 | [PostgreSQL 后端](../src/warden_agent/finance/pg_finance.py)与[适配层](../src/warden_agent/finance/pg_schema.py) | 关系表复用业务检查，按账套取得事务锁，业务期不运行 PG 建表 |
| 窗口 02 | [分页差量](../src/warden_agent/finance/page_delta.py)与[加密版本归档](../src/warden_agent/finance/ha_archive.py) | 覆盖增长、缩短、错误基线、断档、最低版本及离线提取 |
| 窗口 03 | [认证加密](../src/warden_agent/finance/vault.py)与[文件工具](../src/warden_agent/finance/vault_cli.py) | 独立密钥、随机 nonce、上下文绑定、禁止覆盖，换错密钥或篡改均拒绝 |
| PG 实验组 | [账库迁移](../src/warden_agent/finance/pg_migrate.py)与[专项测试](../tests/test_finance_pg_migrate.py) | PostgreSQL 17.12，19 张表跨账套迁移逐行比对，含序列、并发和末表失败回滚 |
| 压测组 | [规模压测](../scripts/finance_scale.py)和[PG 并发验收](../scripts/finance_pg_drill.py) | 10 万和 100 万张真实格式凭证，8 个并发写事务 |
| 大文件组 | [内存 CSV 处理](../src/warden_agent/finance/ha_dispatch.py)和[大库演练](../scripts/finance_delta_drill.py) | 服务上传不落明文临时 CSV，16 MiB 单份上限及并发背压 |
| 主会话 | [仲裁](../src/warden_agent/finance/arbiter.py)、[主备](../src/warden_agent/finance/ha_node.py)、[传输](../src/warden_agent/finance/ha_transport.py)、[并发入口](../src/warden_agent/finance/pg_writer.py)、[联合测试](../tests/test_finance_delta_service.py) | 完成两段增量、加密落盘、超限保护、损坏恢复、客户端重试与本地版本纳管 |

## 规模和并发

| 单机 SQLite 回滚日志 | 100,000 张 | 1,000,000 张 |
| --- | ---: | ---: |
| 账套数，每套 10,000 张 | 10 | 100 |
| 实际分录行数 | 200,000 | 2,000,000 |
| 纯导入秒数 | 14.490 | 150.867 |
| 每秒凭证数 | 6,901.5 | 6,628.4 |
| 单批导入 P95 毫秒 | 1,510.03 | 1,869.62 |
| 1,000 次索引点查 P95 毫秒 | 0.476 | 1.7626 |
| 全库检查秒数 | 4.010 | 33.107 |
| 含造数、逐笔核验、报表及全库检查总秒数 | 21.552 | 200.470 |
| 库文件字节 | 45,154,304 | 451,137,536 |
| 进程峰值驻留 MiB | 80.02 | 80.18 |
| 每侧合计，分 | 5,999,950,000 | 509,999,500,000 |

两轮均按单库多账套依次导入，借贷逐笔一致，重复导入新增 0，内容冲突整批回滚，完整性通过。百万级测试没有覆盖单账套热点、长期并发写入、PG 百万级或百万账库的主备传输。百万账库体积已超过主备默认 256 MiB，切换前需单独评估容量、内存、磁盘和租期。

真实 PG 17.12 上用数据库锁视图与同步阻塞点观察到 8 个不同账套的凭证写事务同时存在。锁住其中一个账套时，另外 7 个账套仍能完成工资提交。计时段 120 次请求含 24 次同号重试，净增 96 张凭证，用时 4.781 秒，P95 为 512.10 毫秒，峰值在途 16。包含前置验证后共 8 个工资批次、104 张凭证、112 份唯一回执。这是进程内 ASGI 加本机 PostgreSQL 实测。另在独立安装包中通过 CLI 启动服务，真实 HTTP 重试保留一个工资批次。

## 加密与故障恢复

- 以 33 MiB 随机历史占用和正常账套制作 34,717,696 字节快照。单份 CSV 为 1,743,094 字节，包含 6,500 张平衡凭证。导入后镜像为 37,232,640 字节，主机发送 2,519,948 字节增量，备机收到 2,519,961 字节含版本链封装的增量。
- 再新增 1 张，主机发送 49,340 字节，约占完整镜像 0.133%，备机收到 49,353 字节。以上均为应用载荷，未计入 Base64、HTTP 或 TLS 封装。初始化、断档和差量过大时仍使用完整镜像。
- 使用 15 秒租约强制中止主进程，原大请求在 15.719 秒后由备机确认，任期升为 2。最终 6,501 张凭证，两侧各 2,112,997,401 分，两份唯一请求回执。错误密钥被拒绝，仲裁和双方解密内容逐字节相同。另以原有 2 秒租约跑小库，接管回执耗时 2.297 秒。
- 漏收三个版本时按序合并。小账库合并成本超过整库时回退全量。损坏差量不会晋升为主，下一轮重新校验权威整库。加密归档最低版本检查、错误集群、篡改、目标冲突均有测试。
- 目前采用单一有状态仲裁。网络增量降低传输量，本机仍会做整库校验与落盘。不同账套并发通过 PG 入口提供，SQLite 仍按单写者运行。PG 复制、独立仲裁高可用、物理双机、断电、异地自动备份和时间点恢复尚未验收。静态加密须显式启用，单机活动库、PG 数据卷、源文件和密钥备份仍需单独保护。

## 回归与交付

主工程 Python 3.12.6 的财务、命令行、架构、PG 并发初始化和备份恢复相关测试共 766 项通过、1 项因 Windows 符号链接权限跳过，另有 44 个子测试通过。首次复验中两个旧 PG 测试未显式传递临时端口，修正为读取测试端口后整组复验通过。Ruff 检查与 91 个文件的格式检查通过，mypy 严格检查 65 个源文件，财务模块 Bandit 未报告中高等级问题。

从 Git 索引导出的干净源码构建 wheel，使用独立 Python 3.13.15 和 SQLite 3.53.1 安装运行，验证离线工资、PG 服务和防重、文件密钥与加密归档、HTTPS 大库接管、8 进程 WAL 合批与快照还原。原有 .venv 仍使用 SQLite 3.45.3，未替换用户环境。仓库现有 CI 已增加财务 PG 测试连接配置。交付台账中补录的 CI 证据属于父提交 8188156。本次为本机验证，未推送或运行远程流水线，未运行无关模块的完整测试集。

## 复验

在项目根目录使用安装了开发依赖、postgres 扩展和 PG 客户端工具的环境。仅对专用临时测试数据库设置 `WARDEN_FINANCE_TEST_DSN`。仓库原有 PG 测试另外读取 `WARDEN_TEST_PG_HOST`、`WARDEN_TEST_PG_PORT`、`WARDEN_TEST_PG_DB`、`WARDEN_TEST_PG_USER`、`WARDEN_TEST_PG_PASSWORD`。请勿把口令写入仓库。

```powershell
$py = ".\.venv\Scripts\python.exe"
$tests = @(Get-ChildItem -Path tests/test_finance*.py | ForEach-Object { "tests/$($_.Name)" })
& $py -B -m pytest -o addopts= -q -p no:cacheprovider --tb=short -rs @tests tests/test_cli.py tests/test_cli_commands.py tests/test_cli_stuck_notify.py tests/test_architecture.py tests/test_backup_restore.py tests/test_backup_retention.py tests/test_pg_concurrent_init.py
& $py -B scripts/finance_scale.py --count 100000
& $py -B scripts/finance_scale.py --count 1000000
& $py -B scripts/finance_pg_drill.py
& $py -B scripts/finance_delta_drill.py --tls
& $py -B scripts/finance_failover.py --tls
```
