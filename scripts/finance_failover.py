"""仅在临时模拟账库和回环端口演练。只会中止本脚本启动的子进程。"""

import argparse
import base64
import csv
import json
import socket
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from typing import Any

import httpx

from warden_agent.finance.arbiter import Arbiter
from warden_agent.finance.ha_dispatch import Data
from warden_agent.finance.ha_transport import connection, submit
from warden_agent.finance.health import check, validate
from warden_agent.finance.replica import snapshot
from warden_agent.finance.standby import current_image, verify_image
from warden_agent.finance.workflow import init_book

EX = Path(__file__).resolve().parents[1] / "src/warden_agent/finance/examples"
BOOK = "演练"
CMD = [sys.executable, "-B", "-m", "warden_agent.cli", "finance-ha"]


def _ports() -> dict[str, int]:
    with ExitStack() as stack:
        ports = {}
        for name in ("witness", "A", "B", "local"):
            sock = stack.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            ports[name] = sock.getsockname()[1]
        return ports


def _wait(client: httpx.Client, url: str, **expected: Any) -> Data:
    end = time.monotonic() + 25
    state: Data = {}
    while time.monotonic() < end:
        try:
            res = client.get(url + "/status", timeout=1)
            if res.status_code == 200:
                state = res.json()
                if all(state.get(k) == v for k, v in expected.items()):
                    return state
        except httpx.TransportError:
            pass
        time.sleep(0.1)
    raise RuntimeError(f"等待节点超时 {expected} {state}")


def _stop(child: subprocess.Popen[bytes]) -> None:
    if child.poll() is None:
        child.kill()
    child.wait(timeout=10)


def _csv(name: str) -> str:
    return base64.b64encode((EX / name).read_bytes()).decode()


def _op(op: str, ident: str, **args: Any) -> Data:
    return {"book": BOOK, "operation": op, "request_id": ident, **args}


def _burst(client: httpx.Client, urls: list[str], cluster: str, token: bytes) -> None:
    gate = Barrier(12)

    def request(i: int) -> None:
        csv = (
            "日期,凭证号,科目,类别,借方,贷方\n"
            f"2026-09-20,V{i},银行存款,资产,{100 + i},\n"
            f"2026-09-20,V{i},收入,收入,,{100 + i}\n"
        )
        body = _op("import", f"v-{i}", csv=base64.b64encode(csv.encode()).decode())
        gate.wait(timeout=20)
        if submit(client, urls, cluster, token, body)["新增凭证数"] != 1:
            raise RuntimeError("并发凭证没有正确入账")

    with ThreadPoolExecutor(12) as pool:
        list(pool.map(request, range(12)))


def _loopback_tls(root: Path) -> tuple[Path, Path]:
    """仅演练进程信任这份短期回环证书，不写系统证书库。"""
    from datetime import UTC, datetime, timedelta
    from ipaddress import ip_address

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "warden-drill")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    pub, private = root / "loopback.pem", root / "key.pem"
    pub.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return pub, private


def exercise(tls: bool = False) -> Data:
    with (
        TemporaryDirectory(prefix="warden-drill-") as folder,
        ExitStack() as stack,
    ):
        root = Path(folder)
        server_args, ca_args = [], []
        ca = None
        if tls:
            ca, private = _loopback_tls(root)
            server_args = ["--cert", str(ca), "--tls-key", str(private)]
            ca_args = ["--ca", str(ca)]
        client = stack.enter_context(connection(ca))
        scheme = "https" if tls else "http"
        path, keys = root / "source.db", root / "keys"
        init_book(path, BOOK, keys, "甲", "乙", "丙")
        maker = (keys / "maker.key").read_bytes()
        reviewer = (keys / "reviewer.key").read_bytes()
        image = root / "seed.db"
        meta = snapshot(path, image, validate=validate)
        secret = root / "node.secret"
        state = root / "witness.db"
        config = ["--state", str(state), "--secret", str(secret)]
        initial = json.loads(
            subprocess.check_output(
                [*CMD, "init", *config, "--snapshot", str(image), "--sha256", meta["sha256"]],
                timeout=25,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        )
        cluster = initial["cluster"]
        ports = _ports()
        urls = {k: f"{scheme}://127.0.0.1:{p}" for k, p in ports.items()}
        nodes = [urls["A"], urls["B"]]

        def launch(name: str) -> subprocess.Popen[bytes]:
            if name == "witness":
                args = ["witness", *config, "--ttl", "2.0"]
            elif name == "local":
                args = ["local", "--db", str(path), "--window-ms", "40"]
            else:
                args = [
                    "node",
                    "--node",
                    name,
                    "--witness",
                    urls["witness"],
                    "--secret",
                    str(secret),
                    "--directory",
                    str(root / name),
                    "--cluster",
                    cluster,
                    "--poll",
                    "0.15",
                    "--window-ms",
                    "40",
                ]
            args.extend(server_args)
            if name in ("A", "B"):
                args.extend(ca_args)
            child = subprocess.Popen(
                [*CMD, *args, "--port", str(ports[name])],
                stdout=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            stack.callback(_stop, child)
            return child

        local = launch("local")
        _wait(client, urls["local"], role="local")
        _burst(client, [urls["local"]], "local", maker)
        queue = _wait(client, urls["local"])["queue"]
        _stop(local)
        if check(path)["凭证数"] != 12 or queue["largest"] < 2:
            raise RuntimeError("本地队列合批失败")

        witness = launch("witness")
        primary = launch("A")
        before = _wait(client, urls["A"], role="primary", revision=0)
        launch("B")
        _wait(client, urls["B"], role="standby", revision=0)
        payroll = _op("submit", "salary", month="2026-09", csv=_csv("payroll_ready.csv"))
        result = json.loads(
            subprocess.check_output(
                [
                    *CMD,
                    "run",
                    *ca_args,
                    "--nodes",
                    *nodes,
                    "--cluster",
                    cluster,
                    "--book",
                    BOOK,
                    "--key",
                    str(keys / "maker.key"),
                    "--request-id",
                    "salary",
                    "--operation",
                    "submit",
                    "--month",
                    "2026-09",
                    "--csv",
                    str(EX / "payroll_ready.csv"),
                ],
                timeout=35,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        )
        batch = result["批次"]
        start = time.monotonic()
        _stop(primary)
        replay = submit(client, nodes, cluster, maker, payroll)
        delay = round(time.monotonic() - start, 3)
        new = _wait(client, urls["B"], role="primary", revision=1)
        if result != replay or not replay["新建"] or new["term"] <= before["term"]:
            raise RuntimeError("故障接管后回执或任期不符")
        submit(client, nodes, cluster, reviewer, _op("approve", "approve", batch=batch))
        launch("A")
        _wait(client, urls["A"], role="standby", revision=2)
        bank = submit(
            client,
            nodes,
            cluster,
            reviewer,
            _op("reconcile", "bank", batch=batch, csv=_csv("payroll_receipts.csv")),
        )
        posted = submit(
            client,
            nodes,
            cluster,
            maker,
            _op("post-payroll", "post", batch=batch, date="2026-09-28"),
        )
        if bank["待复核项数"] != 0 or posted["新增凭证数"] != 2:
            raise RuntimeError("工资对账或入账失败")
        _wait(client, urls["A"], role="standby", revision=4)
        _burst(client, nodes, cluster, maker)
        stats = _wait(client, urls["B"], role="primary")["queue"]
        head = Arbiter(state).status(cluster)
        _wait(client, urls["A"], role="standby", revision=head["revision"])
        _stop(witness)
        report = _op("report", "outage", month="2026-09")
        for url in nodes:
            _wait(client, url, role="isolated")
            code = client.post(
                url + "/run/" + cluster,
                json=report,
                headers={"Authorization": "Bearer " + maker.hex()},
            ).status_code
            if code != 503:
                raise RuntimeError(f"失去仲裁仍未拒绝写入 {code}")
        launch("witness")
        answer = submit(client, nodes, cluster, maker, report, timeout=30)
        final, data = Arbiter(state).fetch(cluster)
        checks = verify_image(data, final["digest"])
        roles = set()
        for name in ("A", "B"):
            status = _wait(client, urls[name], revision=final["revision"], digest=final["digest"])
            roles.add(status["role"])
            latest = current_image(root / name, cluster)
            if latest is None or latest[2].read_bytes() != data:
                raise RuntimeError("两端实际镜像不一致")
        with closing(sqlite3.connect(":memory:")) as db:
            db.deserialize(data)
            count = db.execute("SELECT COUNT(*) FROM finance_ha_requests").fetchone()[0]
            references = {r[0] for r in db.execute("SELECT reference FROM payroll_receipts")}
        with (EX / "payroll_receipts.csv").open(encoding="utf-8-sig") as book:
            expected = {r["流水号"] for r in csv.DictReader(book)}
        if (
            roles != {"primary", "standby"}
            or final["revision"] != head["revision"] + 1
            or checks["工资批次"] != 1
            or answer["凭证数"] != 14
            or checks["凭证数"] != 14
            or count != 17
            or references != expected
            or stats["largest"] < 2
        ):
            raise RuntimeError(f"恢复检查失败 {roles=} {checks=} {count=} {stats=} {references=}")
        return {
            **checks,
            "传输": scheme,
            "本机12笔事务数": queue["batches"],
            "本机最大批": queue["largest"],
            "A退出至原请求收到回执秒": delay,
            "接管任期": new["term"],
            "主备最大批": stats["largest"],
            "拒写节点数": 2,
            "最终版本": final["revision"],
            "唯一回执": count,
            "对账流水": len(references),
            "镜像逐字节相同": True,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tls", action="store_true", help="启用临时回环证书进行 HTTPS 演练")
    print(json.dumps(exercise(parser.parse_args().tls), ensure_ascii=False))
