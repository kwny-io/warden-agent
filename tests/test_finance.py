"""离线财务回归。用已知错账、恒等式和原始行号验证结果。"""

from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

from warden_agent import cli
from warden_agent.finance import build_finance_agent
from warden_agent.finance.data import Row, money

JOURNAL = "日期,凭证号,科目,类别,借方,贷方,流水号\n"
OPENING = "科目,类别,借方,贷方\n"
BANK = "日期,金额,流水号\n"
CLAIMS = "日期,报销单号,费用类别,城市等级,职级,天数,金额,发票号,票面金额,附件数\n"
RULES = "规则编号,费用类别,城市等级,职级,每日限额,最少附件数\n"
POLICY = "R1,住宿,一类,员工,300,2\n"


def _file(folder: Path, name: str, body: str) -> Path:
    path = folder / name
    path.write_text(body, encoding="utf-8-sig")
    return path


def _report(question="完整报告", **sources):
    return json.loads(build_finance_agent(as_json=True, **sources).chat(question))["报告"]


def test_offline_cli_and_stream_cannot_reach_a_model(monkeypatch, capsys, tmp_path):
    def forbidden(*args, **kwargs):
        pytest.fail("财务入口试图访问网络、HTTP 服务或演示模型")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-test")
    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(cli, "_client", forbidden)
    monkeypatch.setattr("warden_agent.agent.FakeModel", forbidden)
    cli.main(["finance", "--demo", "--json"])
    output = json.loads(capsys.readouterr().out)
    assert output["数据"] == "模拟样例"
    assert set(output["报告"]) == {
        "凭证核算",
        "银行对账",
        "报销预审",
        "工资试算",
        "应收应付账龄",
        "固定资产折旧",
        "成本核算",
        "现金流预测",
        "本地异常检测",
    }
    assert not list(tmp_path.iterdir())
    events = list(build_finance_agent(demo=True).stream("银行对账和报销预审"))
    assert [e["name"] for e in events if e["type"] == "tool"] == ["finance.bank", "finance.claims"]
    assert len([e for e in events if e["type"] == "tool_result" and e["ok"]]) == 2
    assert "超出 70.00" in events[-1]["text"]
    assert "凭证核算" not in events[-1]["text"]


def test_monthly_carry_and_expense():
    agent = build_finance_agent(demo=True, as_json=True)
    sep = json.loads(agent.chat("2026年9月收入和费用是多少？"))["报告"]["凭证核算"]
    oct_ = json.loads(agent.chat("2026-10凭证是否平衡"))["报告"]["凭证核算"]
    assert sep["汇总"]["收支差额（结转前试算）"] == "7000.00"
    assert oct_["汇总"]["收入"] == "600.00"
    assert oct_["汇总"]["凭证数"] == 1
    assert sep["待复核"] == oct_["待复核"] == []
    start = {r["科目"]: r["期初"] for r in oct_["科目发生额"]}
    assert start["银行存款"] == "借 9000.00"
    assert all(start[r["科目"]] == r["期末"] for r in sep["科目发生额"])
    assert "本期无凭证" in agent.chat("2026-11凭证")


def test_exact_cents_compound_voucher_no_assumed_opening(tmp_path):
    journal = _file(
        tmp_path,
        "账.csv",
        JOURNAL + "2026-09-01,001,甲,资产,0.10,,\n"
        "2026-09-01,001,乙,资产,0.2,,\n"
        "2026-09-01,001,丙,收入,,0.30,\n",
    )
    result = _report(journal=journal)["凭证核算"]
    assert result["汇总"]["借方合计"] == result["汇总"]["收入"] == "0.30"
    assert result["待复核"] == []
    assert all("期末" not in r for r in result["科目发生额"])
    assert money(-1) == "-0.01"
    assert money(Row(1, {"钱": "999999999999999999.99"}).amount("钱")) == "999999999999999999.99"


def test_offsetting_errors_do_not_pass_or_roll_forward(tmp_path):
    journal = _file(
        tmp_path,
        "账.csv",
        JOURNAL + "2026-09-01,001,甲,资产,11,,\n2026-09-01,001,乙,收入,,10,\n"
        "2026-09-01,002,甲,资产,20,,\n2026-09-01,002,乙,收入,,21,\n",
    )
    opening = _file(tmp_path, "期初.csv", OPENING + "甲,资产,1,\n丙,权益,,1")
    for month in ("09", "10"):
        result = _report(f"2026-{month}试算", journal=journal, opening=opening)["凭证核算"]
        assert result["汇总"]["借减贷"] == "0.00"
        assert [r["借减贷"] for r in result["待复核"]] == ["1.00", "-1.00"]
        assert "收入" not in result["汇总"]
        assert all("期末" not in r for r in result["科目发生额"])


def test_duplicate_and_mixed_day_vouchers(tmp_path):
    journal = _file(
        tmp_path,
        "账.csv",
        JOURNAL + "2026-09-01,001,甲,资产,11,,\n2026-09-01,001,乙,收入,,11,\n"
        "2026-09-01,002,乙,收入,,11,\n2026-09-01,002,甲,资产,11,,\n"
        "2026-09-02,003,乙,收入,,11,\n2026-09-03,003,甲,资产,11,,\n",
    )
    result = _report(journal=journal)["凭证核算"]
    assert result["待复核"][0]["相似凭证行"] == [2, 3]
    assert result["待复核"][1]["问题"] == "同月同号凭证跨日"
    assert "收入" not in result["汇总"]


def test_reconcile_direction_and_mismatch():
    r = _report("银行对账", demo=True)["银行对账"]
    assert r["汇总"]["账面减银行"] == "2.60"
    assert r["汇总"]["配对笔数"] == 2
    assert r["待复核"][0]["凭证表行"] == [7]
    assert r["待复核"][0]["银行表行"] == [4]
    assert r["待复核"][1]["问题"] == "仅银行有记录"


def test_equal_totals_ambiguous_matches_and_conflicting_ids(tmp_path):
    journal = _file(
        tmp_path,
        "账.csv",
        JOURNAL
        + "".join(
            f"2026-09-01,{i},结算户,资产,{v},,{ref}\n2026-09-01,{i},乙,收入,,{v},\n"
            for i, (v, ref) in enumerate([(20, ""), (20, ""), (10, ""), (5, "A")])
        ),
    )
    bank = _file(
        tmp_path,
        "流水.csv",
        BANK + "2026-09-01,20,\n2026-09-01,20,\n2026-09-01,10,\n2026-09-01,5,B\n",
    )
    report = _report(journal=journal, bank=bank, bank_account="结算户")["银行对账"]
    assert report["汇总"]["账面减银行"] == "0.00"
    assert report["汇总"]["配对笔数"] == 1
    assert report["配对明细"][0]["银行表行"] == 4
    assert report["汇总"]["银行未配对"] == report["汇总"]["账面未配对"] == 3
    assert any(r["凭证表行"] == [2, 4] and r["银行表行"] == [2, 3] for r in report["待复核"])


def test_invoice_across_months_and_split_limit(tmp_path):
    claims = _file(
        tmp_path,
        "报销.csv",
        CLAIMS + "2026-09-30,01,住宿,一类,员工,1,150,AB001,300,2\n"
        "2026-10-01,01,住宿,一类,员工,1,150.01,ＡＢ001,300,1\n",
    )
    rules = _file(tmp_path, "规则.csv", RULES + POLICY)
    report = _report("2026年10月有哪些报销超标", claims=claims, rules=rules)["报销预审"]
    assert report["汇总"]["申报合计（含待核）"] == "150.01"
    assert report["汇总"]["已核限额行数"] == 1
    issues = report["待复核"]
    assert len(issues) == 4
    assert issues[0]["报销表行"] == [2, 3]
    assert issues[1]["累计申报"] == "300.01"
    assert issues[2]["实附"] == 1
    assert issues[3]["超出"] == "0.01"
    assert issues[3]["规则"] == "R1"
    assert "AB001" not in str(report)


def test_exact_limit_and_missing_rules(tmp_path):
    claims = _file(tmp_path, "报销.csv", CLAIMS + "2026-10-01,A,住宿,一类,员工,2,600,F1,600,2\n")
    rules = _file(tmp_path, "规则.csv", RULES + POLICY)
    assert _report(claims=claims, rules=rules)["报销预审"]["待复核"] == []
    report = _report(claims=claims)["报销预审"]
    assert report["汇总"]["已核限额行数"] == 0
    assert "无匹配制度" in report["待复核"][0]["问题"]
    with pytest.raises(ValueError, match="未提供银行对账"):
        build_finance_agent(claims=claims).chat("银行对账")
    rules.write_text(RULES + POLICY * 2, encoding="utf-8")
    with pytest.raises(ValueError, match="重复匹配条件"):
        build_finance_agent(claims=claims, rules=rules)


@pytest.mark.parametrize("amount", ["0.001", "-1", "0", "NaN", "inf", "1e3", "", "一元"])
def test_bad_amounts_have_line_numbers(tmp_path, amount):
    path = _file(tmp_path, "账.csv", JOURNAL + f"\n2026-09-10,1,甲,资产,{amount},,")
    with pytest.raises(ValueError, match="账.csv 第3行"):
        build_finance_agent(journal=path)


@pytest.mark.parametrize(
    ("text", "error"),
    [
        (JOURNAL, "没有数据行"),
        (JOURNAL.strip() + ",科目\n", "列名重复"),
        (JOURNAL + "2026-09-01,001", "列数"),
        (JOURNAL + "2026-02-29,1,甲,资产,10,,", "日期"),
        (JOURNAL + "2026-09-10,1,甲,资产,1,1,", "恰有一方"),
        (JOURNAL + "2026-09-10,1,甲,未知,1,,", "类别"),
        (JOURNAL.strip() + ",币种\n2026-09-10,1,甲,资产,1,,,USD", "人民币"),
        (JOURNAL + "2026-09-10,1,甲,资产,1,,\n2026-09-10,1,甲,收入,,1,", "不一致"),
    ],
)
def test_invalid_csv(tmp_path, text, error):
    with pytest.raises(ValueError, match=error):
        build_finance_agent(journal=_file(tmp_path, "账.csv", text))


def test_opening_must_balance(tmp_path):
    journal = _file(tmp_path, "账.csv", JOURNAL + "2026-09-10,1,甲,资产,1,,")
    opening = _file(tmp_path, "期初.csv", OPENING + "甲,资产,2,")
    with pytest.raises(ValueError, match="期初表借贷不平"):
        build_finance_agent(journal=journal, opening=opening)


@pytest.mark.parametrize("question", ["给员工付款", "查上月报销", "2026-13利润", "小张报销了多少"])
def test_no_unsupported_scopes_or_actions(question):
    with pytest.raises(ValueError):
        build_finance_agent(demo=True).chat(question)


def test_cli_exclusive_export_and_read_only(tmp_path):
    journal = _file(
        tmp_path, "账.csv", JOURNAL + "2026-09-01,001,甲,资产,11,,\n2026-09-01,001,乙,收入,,11,\n"
    )
    before = journal.read_bytes()
    out = tmp_path / "报告.json"
    args = ["finance", "--journal", str(journal), "--json", "--output"]
    cli.main([*args, str(out)])
    assert json.loads(out.read_text(encoding="utf-8"))["数据"] == "本地文件"
    with pytest.raises(SystemExit) as exc:
        cli.main([*args, str(journal)])
    assert exc.value.code == 2 and journal.read_bytes() == before
    with pytest.raises(ValueError, match="不可混用"):
        build_finance_agent(journal=journal, demo=True)


def test_interactive_recovers_after_unknown_question(monkeypatch, capsys):
    questions = iter(["自动付款", "银行对账", "退出"])
    monkeypatch.setattr("builtins.input", lambda _: next(questions))
    cli.main(["finance", "--demo", "-i"])
    out, err = capsys.readouterr()
    assert "无法识别" in err
    assert "配对笔数  2" in out


CASHBOOK = "日期,凭证号,对方科目,类别,金额,流水号\n"


def test_cashbook_draft_repayment_is_not_income(tmp_path):
    cash = _file(
        tmp_path,
        "收支.csv",
        CASHBOOK + "2026-09-01,01,应收账款,资产,80.50,001\n"
        "2026-09-02,02,办公费,费用,-10.20,002\n"
        "2026-10-01,01,销售收入,收入,99,003\n",
    )
    bank = _file(tmp_path, "银行.csv", BANK + "2026-09-02,-10.20,002\n")
    data = _report("2026-09生成分录草稿和银行对账", cashbook=cash, bank=bank)
    ledger = data["凭证核算"]
    assert ledger["汇总"]["收入"] == "0.00"
    assert ledger["汇总"]["费用"] == "10.20"
    rows = ledger["分录草稿"]
    assert [r["借"] for r in rows] == ["银行存款", "办公费"]
    assert [r["贷"] for r in rows] == ["应收账款", "银行存款"]
    assert rows[1]["金额"] == "10.20"
    assert data["银行对账"]["配对明细"][0]["收支表行"] == 3
    with pytest.raises(ValueError, match="二选一"):
        build_finance_agent(cashbook=cash, journal=cash)


def test_cashbook_duplicate_voucher_and_same_account(tmp_path):
    line = "2026-09-01,1,应收账款,资产,1,A\n"
    cash = _file(tmp_path, "收支.csv", CASHBOOK + line * 2)
    with pytest.raises(ValueError, match="须唯一"):
        build_finance_agent(cashbook=cash)
    with pytest.raises(ValueError, match="对方科目不同"):
        build_finance_agent(cashbook=cash, bank_account="应收账款")


def test_outlier_boundary_and_small_samples(tmp_path):
    # 最近秩法 Q1=10，Q3=12，筛查界限为15，等于界限的金额不标记。
    amounts = [9, 10, 10, 11, 12, 12, 15, "15.01"]
    cash = _file(
        tmp_path,
        "收支.csv",
        CASHBOOK
        + "".join(
            f"2026-09-{i:02},V{i},耗材,费用,-{amount},\n" for i, amount in enumerate(amounts, 1)
        )
        + "2026-09-22,X,差旅费,费用,-10000,\n",
    )
    report = _report("哪些费用金额偏高", cashbook=cash)["凭证核算"]
    assert report["汇总"]["费用"] == "10094.01"
    assert len(report["待复核"]) == 1
    issue = report["待复核"][0]
    assert issue["金额"] == "15.01" and issue["收支表行"] == [9]
    assert issue["样本笔数"] == 8


def test_invalid_claims_and_inconsistent_invoice(tmp_path):
    rules = _file(tmp_path, "规则.csv", RULES + POLICY)
    claims = _file(
        tmp_path,
        "报销.csv",
        CLAIMS + "2026-09-01,B,住宿,一类,员工,1,90,F1,120,2\n"
        "2026-09-02,B,住宿,一类,员工,2,30,F1,130,2\n",
    )
    issues = _report(claims=claims, rules=rules)["报销预审"]["待复核"]
    assert any("票面金额不一致" in i["问题"] for i in issues)
    assert any("天数不一致" in i["问题"] for i in issues)
    assert not any("超出限额" in i["问题"] for i in issues)
    claims.write_text(CLAIMS + "2026-09-01,B,住宿,一类,员工,0,90,F1,120,2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="天数"):
        build_finance_agent(claims=claims)


@pytest.mark.parametrize("args", [[], ["-i", "--json"], ["--demo", "--journal", "unused"]])
def test_cli_rejects_invalid_options(args):
    with pytest.raises(SystemExit) as exc:
        cli.main(["finance", *args])
    assert exc.value.code == 2
