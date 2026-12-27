# Warden 工资流程首轮验收

本轮按[企业架构建议](Warden-Agent-企业级财务架构与工程化建议.md)中工资场景验收。[操作指南](payroll-workflow.md)提供可复现命令。三个子会话均按约定交付，主会话将它们接入本地命令与统一事务，并独立运行测试。结论仅适用于本次本机工作区。

## 任务交付

| 负责窗口 | 本轮实现 | 独立复跑 |
| --- | --- | --- |
| 01 财务数据与规则引擎 | [批次与净薪上限](../src/warden_agent/finance/batches.py)，按账套和月份选取历史规则。规范化输入去重，修订保留历史 | [22 项通过](../tests/test_finance_batches.py) |
| 02 工资核算与银行对账 | [独立回单](../src/warden_agent/finance/payroll_bank.py)，按工号逐人核对。标明缺失、多出、重复、跨月和拆分流水 | [29 项通过](../tests/test_finance_payroll_bank.py) |
| 03 权限审批与审计追踪 | [审批与审计](../src/warden_agent/finance/controls.py)，禁止越权、自批、异常审批和旧版本导出。核验操作链和对账摘要 | [21 项通过](../tests/test_finance_controls.py) |
| 主会话 | [统一服务](../src/warden_agent/finance/workflow.py)与[命令行](../src/warden_agent/finance/payroll_cli.py)，账套凭据、事务、回单跨批次防重及异常恢复 | [11 项通过](../tests/test_finance_workflow.py) |

以上 83 项包含在本轮相关回归的 235 项通过中。另有 [1 项 PostgreSQL 备份测试](../tests/test_backup_retention.py#L159)因缺少 pg_dump 和 pg_restore 跳过。未运行全仓库所有测试。Ruff 检查通过，9 个新增代码和测试文件格式通过，mypy 严格检查 20 个文件通过，财务目录 Bandit 未报告中高等级问题。

## 实际命令行演练

使用 Windows 项目虚拟环境的 `warden.exe`，各步独立启动进程，使用临时 SQLite 文件与模拟数据。

| 步骤 | 观察结果 |
| --- | --- |
| 初始化、设置上限、提交、复核、导出 | 3 人试算合计 18,360.00 元，审批后仍显示未对账 |
| 第一次导入模拟回单 | 总差额为零，E002 少 50 元，E003 多 50 元。退出码 3，保留 2 项待复核 |
| 导入更正回单 | 3 人逐笔一致，退出码 0。保留前一次差异历史 |
| 审计员查询 | 本次演练的 7 条日志依次记录规则、提交、审批、导出、两次回单核对和查阅 |

联调发现并修复了两处问题。批次概览现在计入最近一次回单的未解决差异。强制回滚审批事务后，导出文件不再出现。文件写入发生在数据库提交之后，磁盘写入失败时须单独确认文件与摘要。

## 对照第一版 12 条验收标准

| 编号 | 验收项 | 结果和边界 |
| --- | --- | --- |
| 1 | 重复导入 | 本地通过。相同输入与规则重试返回同一批次，未接总账入账 |
| 2 | 并发提交 | 本地通过。两个并发连接只新增一个批次，未压测多机环境 |
| 3 | 金额追溯 | 部分验证。可查来源行、分级舍入、规则版本和结果。个税等扣款按输入值，未独立核定 |
| 4 | 跨月跨年查询与重算 | 部分验证。可按批次查看不同年度数据，原始表可重提，尚无一键历史规则回放 |
| 5 | 工资权限 | 应用入口通过。审计凭据无法查看明细，其他账套凭据被拒。主机和数据库权限另需管控 |
| 6 | 异常阻止正式导出 | 本地通过。未审批、未处理异常、审批回滚均未生成正式工资单 |
| 7 | 修改后重新审批 | 本地通过。改动一分钱或更改生效规则使旧审批失效，篡改月份和修订号被拒 |
| 8 | 独立逐笔核对 | 模拟数据通过。按月与工号匹配一人一笔，跨批次流水复用被拒。未验证银行回单真实性 |
| 9 | 中断恢复 | 部分验证。子进程提交事务前强制退出，重启后没有半笔记录。未测试物理断电 |
| 10 | 备份恢复 | 部分验证。同一台机器上备份并恢复到新库，保留审批、回单、去重结果。未换机测试 |
| 11 | 断网运行 | 关键路径通过。测试中禁止套接字连接和域名解析，成功跑完工资流程 |
| 12 | 三个真实周期并行验证 | 未验证。仅用模拟数据，未接生产系统、真实发薪或真实账套 |

## 复跑命令

```powershell
$tests = @(Get-ChildItem -Path tests/test_finance*.py | ForEach-Object { $_.FullName })
.\.venv\Scripts\python.exe -B -m pytest -p no:cacheprovider --tb=short -rs @tests tests/test_cli.py tests/test_cli_commands.py tests/test_cli_stuck_notify.py tests/test_architecture.py tests/test_backup_restore.py tests/test_backup_retention.py
```
