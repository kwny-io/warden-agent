"""在本机回环网络上验证大库加密、双向增量传输和接管重试。

只使用临时模拟账套。额外表内 33 MiB 的随机字节用于模拟历史占用，不计入业务量。
同步字节数来自节点统计，指差量或镜像内容，不含 HTTP、Base64 和 TLS 封装。
"""

import argparse
import base64
import json
import secrets
import sqlite3
import subprocess
import sys
import time
from contextlib import ExitStack, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from warden_agent.finance.arbiter import Arbiter, FencedError
from warden_agent.finance.ha_dispatch import Data
from warden_agent.finance.ha_transport import connection, submit
from warden_agent.finance.health import validate
from warden_agent.finance.replica import snapshot
from warden_agent.finance.standby import current_image, read_image, verify_image
from warden_agent.finance.vault import Vault
from warden_agent.finance.workflow import _private_file, init_book

if TYPE_CHECKING or not __package__:
    from finance_failover import _loopback_tls, _ports, _stop, _wait
else:
    from scripts.finance_failover import _loopback_tls, _ports, _stop, _wait

_MIB = 1024 * 1024
_BOOK = "增量演练"
_ROWS = 6500
_CMD = [sys.executable, "-B", "-m", "warden_agent.cli", "finance-ha"]
_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def large_journal(count: int = _ROWS) -> bytes:
    """各笔合同对应一对平衡的借贷分录，金额为 i 元 25 分。"""
    data = bytearray("日期,凭证号,科目,类别,借方,贷方,流水号,摘要\n", "utf-8")
    for i in range(1, count + 1):
        day = f"2026-09-{i % 30 + 1:02d}"
        note = f"R202609{i:06d},合同 HT-202609-{i:06d} 九月项目验收回款 第 {i % 12 + 1} 期 交易核对"
        data.extend(
            (
                f"{day},V{i:06d},银行存款,资产,{i}.25,,{note}\n"
                f"{day},V{i:06d},服务收入,收入,,{i}.25,{note}\n"
            ).encode()
        )
    return bytes(data)


def _seed(root: Path, marker: str) -> tuple[Path, str]:
    path = root / "source.db"
    init_book(path, _BOOK, root / "keys", "甲", "乙", "丙")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE drill_history(marker TEXT, payload BLOB)")
        db.execute("INSERT INTO drill_history VALUES (?, randomblob(?))", (marker, 33 * _MIB))
        validate(db)
    image = root / "seed.db"
    info = snapshot(path, image, validate=validate)
    if image.stat().st_size <= 32 * _MIB:
        raise RuntimeError("模拟库未超过旧限额")
    return image, str(info["sha256"])


def _delta(before: tuple[Data, Data], after: tuple[Data, Data]) -> Data:
    old_a, old_b = before
    new_a, new_b = after
    pub = new_a["sync"]
    sub = new_b["sync"]
    sent = pub["sent_delta_bytes"] - old_a["sync"]["sent_delta_bytes"]
    received = sub["received_delta_bytes"] - old_b["sync"]["received_delta_bytes"]
    size = new_a["image_bytes"]
    if not (
        new_a["digest"] == new_b["digest"]
        and new_a["revision"] == new_b["revision"] == old_a["revision"] + 1
        and pub["delta_publications"] == old_a["sync"]["delta_publications"] + 1
        and sub["delta_fetches"] == old_b["sync"]["delta_fetches"] + 1
        and pub["sent_full_bytes"] == old_a["sync"]["sent_full_bytes"]
        and sub["received_full_bytes"] == old_b["sync"]["received_full_bytes"]
        and 0 < sent < size
        and 0 < received < size
    ):
        raise RuntimeError(f"增量传输或版本校验失败 {before=} {after=}")
    return {
        "版本": new_a["revision"],
        "镜像字节": size,
        "主机发送字节": sent,
        "备机接收字节": received,
    }


def _verify(root: Path, cluster: str, key: bytes, marker: str) -> Data:
    state = root / "witness.db"
    vault = Vault(key)
    head, data = Arbiter(state, vault=vault).fetch(cluster)
    if head["revision"] != 2 or not head["encrypted"]:
        raise RuntimeError("重试产生多余版本，或仲裁记录未加密")
    try:
        Arbiter(state, vault=Vault(secrets.token_bytes(32))).fetch(cluster)
    except FencedError:
        pass
    else:
        raise RuntimeError("仲裁端错误密钥未被拒绝")
    checks = verify_image(data, head["digest"])
    if checks["凭证数"] != _ROWS + 1:
        raise RuntimeError("凭证数量不符")
    if marker.encode() not in data or marker.encode() in state.read_bytes():
        raise RuntimeError("仲裁镜像标识缺失或落盘时未加密")
    for name in ("A", "B"):
        current = current_image(root / name, cluster, vault=vault)
        if current is None or current[:2] != (head["revision"], head["digest"]):
            raise RuntimeError(f"节点 {name} 磁盘版本不符")
        path = current[2]
        if marker.encode() in path.read_bytes() or read_image(path, vault) != data:
            raise RuntimeError(f"节点 {name} 镜像未加密或解密后不一致")
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(data)
        refs = set(db.execute("SELECT id FROM finance_ha_requests"))
        if refs != {("first",), ("next",)}:
            raise RuntimeError("请求回执不符")
        debit = credit = 0
        for (lines,) in db.execute("SELECT lines FROM finance_vouchers"):
            for line in json.loads(lines):
                debit += line["debit"]
                credit += line["credit"]
    expected = _ROWS * (_ROWS + 1) // 2 * 100 + _ROWS * 25 + 9901
    if debit != credit or debit != expected:
        raise RuntimeError("账务金额核对失败")
    return {
        **checks,
        "借贷各合计分": debit,
        "唯一回执数": len(refs),
        "错误密钥已拒绝": True,
        "三端镜像解密一致": True,
    }


def exercise(tls: bool = False) -> Data:
    with TemporaryDirectory(prefix="warden-delta-") as folder:
        root = Path(folder)
        marker = "warden-drill-" + secrets.token_hex(16)
        image, digest = _seed(root, marker)
        key = secrets.token_bytes(32)
        key_path = root / "storage.key"
        _private_file(key_path, key)
        secret = root / "node.secret"
        shared = ["--secret", str(secret), "--storage-key", str(key_path)]
        config = ["--state", str(root / "witness.db"), *shared]
        initialized = json.loads(
            subprocess.check_output(
                [*_CMD, "init", *config, "--snapshot", str(image), "--sha256", digest],
                timeout=60,
                creationflags=_FLAGS,
            )
        )
        cluster = initialized["cluster"]
        server_args: list[str] = []
        ca_args: list[str] = []
        ca = None
        if tls:
            ca, private = _loopback_tls(root)
            server_args = ["--cert", str(ca), "--tls-key", str(private)]
            ca_args = ["--ca", str(ca)]
        scheme = "https" if tls else "http"
        ports = _ports()
        urls = {name: f"{scheme}://127.0.0.1:{p}" for name, p in ports.items()}
        nodes = [urls["A"], urls["B"]]
        maker = root / "keys" / "maker.key"
        csv = root / "large.csv"
        csv.write_bytes(large_journal())
        if csv.stat().st_size <= _MIB:
            raise RuntimeError("传输样例未超过旧 CSV 限额")

        with connection(ca) as client, ExitStack() as stack:

            def launch(name: str) -> subprocess.Popen[bytes]:
                if name == "witness":
                    args = ["witness", *config, "--ttl", "15"]
                else:
                    args = [
                        "node",
                        "--node",
                        name,
                        "--witness",
                        urls["witness"],
                        "--directory",
                        str(root / name),
                        "--cluster",
                        cluster,
                        "--poll",
                        "0.3",
                        *shared,
                        *ca_args,
                    ]
                process = subprocess.Popen(
                    [*_CMD, *args, "--port", str(ports[name]), *server_args],
                    stdout=subprocess.DEVNULL,
                    creationflags=_FLAGS,
                )
                stack.callback(_stop, process)
                return process

            def pair(revision: int) -> tuple[Data, Data]:
                return (
                    _wait(client, urls["A"], role="primary", revision=revision),
                    _wait(client, urls["B"], role="standby", revision=revision),
                )

            launch("witness")
            primary = launch("A")
            _wait(client, urls["A"], role="primary", revision=0)
            launch("B")
            old = pair(0)
            receipt = json.loads(
                subprocess.check_output(
                    [
                        *_CMD,
                        "run",
                        *ca_args,
                        "--cluster",
                        cluster,
                        "--nodes",
                        *nodes,
                        "--key",
                        str(maker),
                        "--book",
                        _BOOK,
                        "--operation",
                        "import",
                        "--request-id",
                        "first",
                        "--csv",
                        str(csv),
                        "--timeout",
                        "90",
                    ],
                    timeout=110,
                    creationflags=_FLAGS,
                )
            )
            if receipt["新增凭证数"] != _ROWS:
                raise RuntimeError("大文件凭证数量不符")
            middle = pair(1)
            large = _delta(old, middle)
            small = (
                "日期,凭证号,科目,类别,借方,贷方\n"
                "2026-09-30,VNEXT,银行存款,资产,99.01,\n"
                "2026-09-30,VNEXT,服务收入,收入,,99.01\n"
            ).encode()
            body = {
                "book": _BOOK,
                "operation": "import",
                "request_id": "next",
                "csv": base64.b64encode(small).decode(),
            }
            result = submit(client, nodes, cluster, maker.read_bytes(), body, timeout=90)
            if result["新增凭证数"] != 1:
                raise RuntimeError("小额凭证未入账")
            last = pair(2)
            single = _delta(middle, last)
            start = time.monotonic()
            _stop(primary)
            body.update(request_id="first", csv=base64.b64encode(csv.read_bytes()).decode())
            retry = submit(client, nodes, cluster, maker.read_bytes(), body, timeout=60)
            elapsed = round(time.monotonic() - start, 3)
            successor = _wait(client, urls["B"], role="primary", revision=2)
            if retry != receipt or successor["term"] <= last[0]["term"]:
                raise RuntimeError("接管后原始回执或任期不符")

        return {
            "传输": scheme,
            "初始快照字节": image.stat().st_size,
            "模拟历史占用字节": 33 * _MIB,
            "输入CSV字节": csv.stat().st_size,
            "首次导入": large,
            "单笔增加": single,
            "原请求重试秒": elapsed,
            "接管任期": successor["term"],
            **_verify(root, cluster, key, marker),
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tls", action="store_true", help="启用临时 HTTPS 证书")
    print(json.dumps(exercise(parser.parse_args().tls), ensure_ascii=False))
