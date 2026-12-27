"""独立仲裁库，双连接竞争、超时、回拨与故障测试。"""

import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

import pytest

from warden_agent.finance.arbiter import Arbiter, FencedError

C = "c" * 32
A, B = "A-" + "a" * 32, "B-" + "b" * 32
DATA = b"initial"
H = hashlib.sha256(DATA).hexdigest()


def test_initialize_once_and_restart(tmp_path: Path) -> None:
    path = tmp_path / "独立仲裁 #1%.db"
    node = Arbiter(path, clock=lambda: 10.0)
    with pytest.raises(FencedError):
        node.status(C)
    assert not path.exists()
    with pytest.raises(FencedError):
        node.initialize("wrong", DATA)
    assert not path.exists()
    first = node.initialize(C, DATA)
    assert first == {
        "cluster": C,
        "owner": "",
        "term": 0,
        "revision": 0,
        "digest": H,
        "remaining": 0.0,
    }
    with pytest.raises(FencedError):
        node.initialize(C, b"other")
    with pytest.raises(FencedError):
        node.fetch("d" * 32)
    assert node.acquire(C, A, 0, H)["term"] == 1
    again = Arbiter(path, clock=lambda: 12.0)
    assert again.status(C)["remaining"] == 4.0
    with pytest.raises(FencedError):
        again.acquire(C, B, 0, H)
    assert again.renew(C, A, 1)["remaining"] == 6.0
    with pytest.raises(FencedError):
        again.renew(C, B, 1)
    assert again.fetch(C)[1] == DATA


def test_fencing_and_stale_replica(tmp_path: Path) -> None:
    now = 10.0
    node = Arbiter(tmp_path / "arb.db", clock=lambda: now)
    node.initialize(C, DATA)
    with pytest.raises(FencedError):
        node.acquire(C, A, 0, "0" * 64)
    node.acquire(C, A, 0, H)
    first = node.publish(C, A, 1, 0, H, b"v1")
    digest = hashlib.sha256(b"v1").hexdigest()
    assert first["revision"] == 1 and first["digest"] == digest
    with pytest.raises(FencedError):
        node.publish(C, A, 1, 0, H, b"repeat")
    with pytest.raises(FencedError):
        node.publish(C, A, 1, 1, H, b"bad")
    now = 16.0
    with pytest.raises(FencedError):
        node.renew(C, A, 1)
    with pytest.raises(FencedError):
        node.publish(C, A, 1, 1, digest, b"late")
    with pytest.raises(FencedError):
        node.acquire(C, B, 0, H)
    assert node.acquire(C, B, 1, digest)["term"] == 2
    with pytest.raises(FencedError):
        node.publish(C, A, 1, 1, digest, b"old")
    with pytest.raises(FencedError):
        node.publish(C, B, 1, 1, digest, b"term")
    assert node.fetch(C)[1] == b"v1"


def test_clock_regression_and_disallowed_revival(tmp_path: Path) -> None:
    path = tmp_path / "arb.db"
    now = 100.0
    node = Arbiter(path, clock=lambda: now)
    node.initialize(C, DATA)
    node.acquire(C, A, 0, H)
    now = 105.0
    node.status(C)
    now = 104.0
    with pytest.raises(FencedError, match="倒退"):
        node.renew(C, A, 1)
    now = 105.0
    restarted = Arbiter(path, clock=lambda: now)
    with pytest.raises(FencedError):
        restarted.publish(C, A, 1, 0, H, b"old")
    assert restarted.acquire(C, B, 0, H)["term"] == 2
    now = 112.0
    with pytest.raises(FencedError):
        restarted.renew(C, B, 2)
    now = 110.0
    with pytest.raises(FencedError):
        node.renew(C, B, 2)


def test_lease_expires_during_publication(tmp_path: Path) -> None:
    path = tmp_path / "arb.db"
    ticks = iter([1.0, 1.0, 2.0, 7.0])
    node = Arbiter(path, clock=lambda: next(ticks))
    node.initialize(C, DATA)
    node.acquire(C, A, 0, H)
    with pytest.raises(FencedError):
        node.publish(C, A, 1, 0, H, b"partial")
    state, blob = Arbiter(path, clock=lambda: 8.0).fetch(C)
    assert blob == DATA and state["revision"] == 0 and not state["owner"]


@pytest.mark.parametrize("publish", [False, True])
def test_single_winner(tmp_path: Path, publish: bool) -> None:
    path = tmp_path / "arb.db"
    node = Arbiter(path, clock=lambda: 0.0)
    node.initialize(C, DATA)
    node.acquire(C, A, 0, H)
    barrier = Barrier(2)

    def race(owner: str) -> bool:
        peer = Arbiter(path, clock=lambda: 1.0 if publish else 6.0)
        barrier.wait(timeout=5)
        try:
            if publish:
                peer.publish(C, A, 1, 0, H, owner.encode())
            else:
                peer.acquire(C, owner, 0, H)
            return True
        except FencedError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        won = list(pool.map(race, (A, B)))
    assert sum(won) == 1
    winner = (A, B)[won.index(True)]
    state, data = Arbiter(path, clock=lambda: 7.0).fetch(C)
    if publish:
        assert state["revision"] == 1 and data == winner.encode()
    else:
        assert state["term"] == 2 and state["owner"] == winner


@pytest.mark.parametrize("damage", ["state", "blob", "missing", "corrupt"])
def test_corruption_and_loss(tmp_path: Path, damage: str) -> None:
    path = tmp_path / "arb.db"
    node = Arbiter(path)
    node.initialize(C, DATA)
    if damage == "missing":
        path.unlink()
    elif damage == "corrupt":
        path.write_bytes(b"bad")
    else:
        with closing(sqlite3.connect(path)) as db, db:
            if damage == "state":
                db.execute("UPDATE authority SET state=X'01'")
            else:
                db.execute("UPDATE image SET data=X'02'")
    with pytest.raises(FencedError):
        Arbiter(path).fetch(C)
    with pytest.raises(FencedError):
        node.acquire(C, A, 0, H)
    assert path.exists() == (damage != "missing")


def test_metadata_failure_rolls_back_image(tmp_path: Path) -> None:
    path = tmp_path / "arb.db"
    arb = Arbiter(path, clock=lambda: 7.0)
    arb.initialize(C, DATA)
    before = arb.acquire(C, A, 0, H)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            """CREATE TRIGGER fault BEFORE UPDATE ON authority
               BEGIN SELECT RAISE(ABORT,'模拟写入失败'); END"""
        )
    with pytest.raises(FencedError):
        arb.publish(C, A, 1, 0, H, b"new")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TRIGGER fault")
    assert arb.fetch(C) == (before, DATA)


def test_invalid_arguments(tmp_path: Path) -> None:
    path = tmp_path / "arb.db"
    for ttl in (True, 0, -1, float("inf"), float("nan")):
        with pytest.raises(FencedError):
            Arbiter(path, ttl=ttl)
    arb = Arbiter(path)
    arb.initialize(C, DATA)
    with pytest.raises(FencedError):
        arb.acquire(C, " ", 0, H)
    with pytest.raises(FencedError):
        arb.acquire(C, A, False, H)
    arb.acquire(C, A, 0, H)
    with pytest.raises(FencedError):
        arb.renew(C, A, True)
    with pytest.raises(FencedError):
        arb.publish(C, A, 1, 0, H, b"")
