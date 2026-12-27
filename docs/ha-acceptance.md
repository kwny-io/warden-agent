# Warden 第六阶段联合验收

目标是减少单机 SQLite 争写，验证一台业务机停止后另一台能否自动接管，确保旧主恢复时无法覆盖新提交。使用 Windows 本机、Python 3.12.6、SQLite 3.45.3、独立临时目录、项目模拟账表和回环端口。没有接入真实财务库、银行或大模型。部署命令与限制见[操作指南](ha-workflow.md)。

## 三个窗口和主会话

| 分工 | 合入内容 | 专项通过 |
| --- | --- | ---: |
| 01 写入并发 | [有界单写者队列](../src/warden_agent/finance/group_commit.py)，覆盖 FIFO、队满、重入、异常、关停排空与提交后返回 | 18 |
| 02 镜像同步 | [单文件安装](../src/warden_agent/finance/standby.py)，覆盖旧版本、异物、破损、跨集群、竞争、发布中断 | 11 |
| 03 独立仲裁 | [任期和原子提交](../src/warden_agent/finance/arbiter.py)，覆盖租约过期、旧主、版本冲突、时钟回拨、事务回滚、并发接管 | 12 |
| 主会话 | [同月批量入账](../src/warden_agent/finance/journal_service.py)与[命令入口](../src/warden_agent/finance/journal_cli.py) | 2 |
| 主会话 | [主备状态](../src/warden_agent/finance/ha_node.py)、[权限与回执](../src/warden_agent/finance/ha_dispatch.py)、[传输](../src/warden_agent/finance/ha_transport.py)、[CLI](../src/warden_agent/finance/ha_cli.py)及[故障注入](../tests/test_finance_ha.py) | 20 |

主会话在同一个工程里独立复跑以上 63 项，全部通过。额外检查了接管前磁盘复核、旧主提交延迟至新主写入之后、仲裁已提交但回复途中断线、单侧网络隔离、错误密钥和权限、同号不同内容、禁止从本地入口直接写集群镜像。

## 8 进程对照压测

[脚本](../scripts/finance_stress.py)让每进程执行 16 项操作，包括相同工资和 ERP 资料，以及 14 份互不重复的手工凭证。共 128 项，按中点屏障切分，在业务进行期间做快照并异地目录恢复。合批列的上限是每次提交的手工凭证文件数。下列为单次实测，WAL 组按逐份、合批、合批、逐份的顺序执行。

| 日志模式 | 每批上限 | 业务事务 | 总秒数 | 每秒操作 | P95 毫秒 | 最长毫秒 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 默认 DELETE | 1 | 128 | 4.304 | 29.7 | 657.98 | 996.62 |
| 默认 DELETE | 7 | 40 | 1.089 | 117.6 | 455.43 | 455.43 |
| WAL | 1 | 128 | 3.011 | 42.5 | 439.22 | 1148.09 |
| WAL | 7 | 40 | 1.038 | 123.3 | 427.62 | 427.62 |
| WAL | 7 | 40 | 1.093 | 117.1 | 506.47 | 506.47 |
| WAL | 1 | 128 | 2.387 | 53.6 | 455.24 | 860.84 |

六轮结果均为 1 个工资批次、6 张 ERP 凭证和 112 张手工凭证。检查了全部手工凭证号集合、完整性、工资审批与凭证审计记录。每次并发快照都恢复出 54 张凭证。默认日志实测吞吐约为逐份的 3.96 倍，业务事务减少 68.75%。吞吐按输入操作数除以首个进程开始至最后进程结束的墙钟时间计算。P95 用每个输入所在事务的执行及等锁时间统计，包含合批内的处理时间，不含造数与等候成批的时间。WAL 有一轮合批 P95 升高，不保证所有请求都更快。

合批改变了审计事件粒度。逐份导入会产生 113 条风险事件，合批后为 25 条，入账和审计刷新都按整批进行。要求逐份留痕的场景可走独立请求队列。独立请求仍逐一执行业务检查，上表加速比只适用于同月文件合并导入。SQLite 3.45.3 在[官方披露的 WAL 重置问题](https://www.sqlite.org/wal.html)影响范围之内。上线前应先核实修复版本。本次未替换系统运行库。

## 独立进程切换演练

[演练脚本](../scripts/finance_failover.py)按以下顺序运行。每轮均由脚本创建和清理子进程、临时密钥及账套。HTTPS 使用短期回环证书和指定信任文件，不修改系统信任列表。

1. 单机服务收到 12 个并发请求，逐个校验回执并检查实际账库。停止单机测试进程。
2. 启动独立仲裁、A 和 B，等待 A 主 B 备。A 受理工资后直接中止 A。客户端仍使用原有两个地址及相同请求编号，B 获取新任期后返回同一回执，没有重复建立工资批次。
3. B 审批后重启 A，验证 A 自动跟随至最新版本且不主动夺主。核对银行回单并生成两张工资凭证，额外并发提交 12 张手工凭证。
4. 中止独立仲裁服务，两台业务机均进入 isolated，向两端分别提交请求均返回 503。用同一仲裁库重启，提交原请求只增加一个版本。核对两端实际文件字节、版本和摘要及仲裁端保存的镜像。

| 回环传输 | A 退出至客户端收到原回执 | 接管任期 | 本机 12 条请求使用的事务数 | 主备最大合批数 |
| --- | ---: | ---: | ---: | ---: |
| HTTP | 2.328 秒 | 2 | 1 | 12 |
| HTTPS | 2.312 秒 | 2 | 1 | 12 |
| HTTPS，接管前增加磁盘复核 | 2.390 秒 | 2 | 1 | 12 |

演练采用 2 秒租约、0.15 秒轮询、40 毫秒合批窗口。默认配置分别为 6 秒、0.5 秒、8 毫秒。以上接管时间包含客户端重试，只代表此次本机试验。初次演练发现脚本写死了两笔银行流水，已改为从样例读取并逐笔比对全部三笔。通过的演练最终均有 1 个工资批次、3 笔银行流水、14 张凭证、17 份唯一请求回执，两端与仲裁端账库逐字节一致。

## 复验命令

在项目根目录执行。财务相关回归包含本轮专项。

```powershell
$python = ".\.venv\Scripts\python.exe"
& $python -B -m pytest -v -p no:cacheprovider --tb=short tests/test_finance_group_commit.py tests/test_finance_standby.py tests/test_finance_arbiter.py tests/test_finance_import_batch.py tests/test_finance_ha.py
$tests = @(Get-ChildItem -Path tests/test_finance*.py | ForEach-Object { "tests/$($_.Name)" })
& $python -B -m pytest -o addopts= -q -p no:cacheprovider --tb=short -rs @tests tests/test_cli.py tests/test_cli_commands.py tests/test_cli_stuck_notify.py tests/test_architecture.py tests/test_backup_restore.py tests/test_backup_retention.py
& $python -B scripts/finance_stress.py --workers 8 --rounds 16
& $python -B scripts/finance_stress.py --workers 8 --rounds 16 --group-size 7
& $python -B scripts/finance_stress.py --workers 8 --rounds 16 --wal
& $python -B scripts/finance_stress.py --workers 8 --rounds 16 --wal --group-size 7
& $python -B scripts/finance_failover.py
& $python -B scripts/finance_failover.py --tls
```

相关回归共 651 项通过、2 项跳过、0 项失败，另有 44 个子测试通过。当前 Windows 环境缺少创建符号链接的权限，且未安装 pg_dump 和 pg_restore。Ruff 检查通过，34 个文件的格式检查及 56 个源文件的严格类型检查通过，Bandit 扫描财务目录未报告中高等级问题，Git 差异检查通过。未运行仓库其他无关模块的全部测试。

## 上线边界

本次通过本机功能验收。两台业务机之外必须有独立的有状态仲裁。单一仲裁服务或磁盘故障期间不可继续写入。未验证仲裁存储永久丢失、两台物理主机、真实网络丢包与隔离、断电时的磁盘行为或大规模长期负载。故障注入通过进程中止、模拟通信异常和可控时钟完成。当前每批同步整库，镜像上限 32 MiB。旧 CLI 的全部功能尚未迁入双机接口。生产前需在目标机器用脱敏数据验收峰值、最慢提交、租期、备份与恢复目标。
