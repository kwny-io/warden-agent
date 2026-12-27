import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from warden_agent.finance import erp

type Data = dict[str, Any]
CSV = Path("demo.csv")
MAP = Path("mapping.json")
HEADER = "账套,来源单号,日期,凭证号,科目编码,借方,贷方\n"
A = "甲,0001,2024-02-29,007,001,12.01,\n"
B = "甲,0001,2024-02-29,007,002,0,12.01\n"
BODY = HEADER + A + B


def _config() -> Data:
    return {
        "system": "demo_1",
        "columns": {
            "book": "账套",
            "id": "来源单号",
            "day": "日期",
            "number": "凭证号",
            "account": "科目编码",
            "debit": "借方",
            "credit": "贷方",
        },
        "accounts": {
            "001": {"account": "银行存款", "kind": "资产"},
            "002": {"account": "服务收入", "kind": "收入"},
        },
    }


def _read(data: str | bytes = BODY, config: Data | str | bytes | None = None) -> Data:
    if config is None:
        config = _config()
    if isinstance(config, dict):
        config = json.dumps(config, ensure_ascii=False)
    files = {
        CSV: data.encode() if isinstance(data, str) else data,
        MAP: config.encode() if isinstance(config, str) else config,
    }
    with patch.object(Path, "read_bytes", autospec=True, side_effect=files.pop):
        result = erp.read_erp(CSV, MAP, "甲")
    assert not files
    return result


def test_exact_result() -> None:
    result = _read(BODY.encode("utf-8-sig"), json.dumps(_config()).encode("utf-8-sig"))
    assert re.fullmatch("[0-9a-f]{64}", result["digest"])
    assert result == {
        "system": "demo_1",
        "book": "甲",
        "month": "2024-02",
        "digest": result["digest"],
        "rows": 2,
        "vouchers": [
            {
                "external_id": "0001",
                "day": "2024-02-29",
                "number": "007",
                "lines": [
                    {"account": "银行存款", "kind": "资产", "debit": 1201, "credit": 0},
                    {"account": "服务收入", "kind": "收入", "debit": 0, "credit": 1201},
                ],
            }
        ],
    }


def test_mapping_and_grouping() -> None:
    cfg = _config()
    cfg["columns"].update({"id": "DOC", "book": "LEDGER"})
    other = "0002,甲,2024-02-25,008,"
    first = "0001,甲,2024-02-29,007,"
    rows = (
        "DOC,LEDGER,日期,凭证号,科目编码,借方,贷方\n"
        f"{first}001,0.1,\n"
        f"{other}001,1,\n"
        f"{first}001,0.20,\n"
        f"{first}002,,0.30\n"
        f"{other}002,,1\n"
    )
    result = _read(rows, cfg)
    assert result["rows"] == 5
    assert [v["external_id"] for v in result["vouchers"]] == ["0001", "0002"]
    assert [line["debit"] for line in result["vouchers"][0]["lines"]] == [10, 20, 0]


def test_digest_binds_raw_snapshots() -> None:
    raw = json.dumps(_config(), ensure_ascii=False)
    digest = _read()["digest"]
    assert _read(BODY, raw)["digest"] == digest
    assert _read(BODY.replace("\n", "\r\n"), raw)["digest"] != digest
    assert _read(BODY, raw + "\n")["digest"] != digest
    assert _read("\ufeff" + BODY, raw)["digest"] != digest


@pytest.mark.parametrize(
    "bad",
    [
        "",
        HEADER,
        BODY.replace("借方", "贷方"),
        BODY.replace("借方", "金额"),
        BODY.replace("借方", "借方,币种"),
        BODY.replace("借方,", ""),
        BODY.replace("12.01,", "12.01,,"),
        HEADER + A + B.rstrip()[:-6],
        BODY.replace("甲", "乙", 1),
        BODY.replace("2024-02-29", "2024-03-01", 1),
        BODY.replace("2024-02-29", "2025-02-29"),
        BODY.replace("2024-02-29", "20240229"),
        BODY.replace("2024-02-29", "2024-02-28", 1),
        BODY.replace("0001", "0002", 1),
        BODY.replace("007", "008", 1),
        BODY.replace("007", "PAY-1"),
        BODY.replace("007", "pay-1"),
        BODY.replace("0001", "=A1"),
        BODY.replace("0001", ""),
        BODY.replace(",001,", ",1,"),
        BODY.replace(",001,", ",002,"),
        BODY.replace("12.01,", "12.01,2"),
        BODY.replace("12.01", "12.02", 1),
        BODY.replace("12.01", "0"),
        BODY.replace("12.01", "12.001"),
        BODY.replace("12.01", "1e2"),
        BODY.replace("12.01", "-12.01"),
        BODY.replace("12.01", "=10+2"),
        BODY.replace("12.01", "92233720368547758.08"),
        BODY.replace("12.01", '"12.01'),
        b"\xff",
    ],
)
def test_bad_csv(bad: str | bytes) -> None:
    with pytest.raises(ValueError):
        _read(bad)


def test_balanced_file_unbalanced_vouchers() -> None:
    other = B.replace("0001", "0002").replace("007", "008")
    first = A.replace("0001", "0002").replace("007", "008")
    with pytest.raises(ValueError, match="借贷不平衡"):
        _read(HEADER + A + B.replace("12.01", "12") + first.replace("12.01", "12") + other)


@pytest.mark.parametrize("system", ["", "x:y", "../demo", "demo.1", "汉字", "x" * 33, 1, None])
def test_bad_system(system: object) -> None:
    with pytest.raises(ValueError):
        _read(config={**_config(), "system": system})


@pytest.mark.parametrize(
    "bad",
    [
        b"\xff",
        "",
        "{",
        "[]",
        '{"system":"x","system":"y","columns":{},"accounts":{}}',
        json.dumps(_config()).replace('"001":', '"001": {}, "001":'),
        json.dumps(_config()).replace('"book":', '"book": "x", "book":'),
        {**_config(), "currency": "USD"},
        {**_config(), "columns": []},
        {**_config(), "accounts": {}},
    ],
)
def test_bad_json(bad: str | bytes | Data) -> None:
    with pytest.raises(ValueError):
        _read(config=bad)


@pytest.mark.parametrize(
    "change",
    [
        {"account": "工资费用"},
        {"account": "应付职工薪酬"},
        {"account": "服务收入"},
        {"account": ""},
        {"kind": "未知"},
        {"kind": []},
        {"extra": 1},
    ],
)
def test_bad_mapping(change: Data) -> None:
    cfg = _config()
    cfg["accounts"]["001"].update(change)
    with pytest.raises(ValueError):
        _read(config=cfg)


def test_duplicate_columns() -> None:
    cfg = _config()
    cfg["columns"]["credit"] = "借方"
    with pytest.raises(ValueError, match="重复"):
        _read(config=cfg)


def test_quoted_fields_and_large_cents() -> None:
    data = BODY.replace("0001", '"0001,2"').replace("12.01", "92233720368547758.07")
    item = _read(data)["vouchers"][0]
    assert item["external_id"] == "0001,2"
    assert item["lines"][0]["debit"] == 2**63 - 1


def test_missing_file() -> None:
    with (
        patch.object(Path, "read_bytes", side_effect=FileNotFoundError),
        pytest.raises(ValueError, match="无法读取"),
    ):
        erp.read_erp(CSV, MAP, "甲")


def test_network_path_rejected_before_read() -> None:
    with patch.object(Path, "read_bytes") as read, pytest.raises(ValueError, match="网络"):
        erp.read_erp(Path("//example.invalid/demo/erp.csv"), MAP, "甲")
    read.assert_not_called()
