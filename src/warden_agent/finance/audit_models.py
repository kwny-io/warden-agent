"""本地审计模型。训练只使用未标异常的基线，校准集选阈值，验证集只做最终评估。

特征按 features 的顺序提供整数，金额用分。label 为 True 表示待查异常。
树用 JSON 数组和十六进制浮点文本无损保存，不需要执行模型内的任何代码。
"""

from __future__ import annotations

import hashlib
import json
from itertools import groupby
from math import ceil, isfinite, log2
from random import Random
from typing import Any

from warden_agent.finance.anomaly import _MIN_ROWS, _TREES, Point, _adjust, _fit, _Node
from warden_agent.finance.tables import rounded

type Data = dict[str, Any]
type Tree = _Node | float
type Samples = dict[str, tuple[Point, bool | None]]
type Results = list[tuple[int, bool]]

_ALGORITHM = "isolation-forest-v1"
_SEED = 202609
_PPM = 1_000_000


def _sha(value: Any) -> str:
    raw = json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def _identifier(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 128
        or value.strip() != value
        or not value.isprintable()
    ):
        raise ValueError("样本编号和特征名须为 1 至 128 字的规范文本")
    return value


def _features(values: Any) -> list[str]:
    if not isinstance(values, list) or not 1 <= len(values) <= 64:
        raise ValueError("需指定 1 至 64 个特征")
    fields = [_identifier(v) for v in values]
    if len(set(fields)) != len(fields):
        raise ValueError("特征名重复")
    return fields


def _integer(value: Any, low: int = -(2**63), high: int = 2**63 - 1) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError("整数类型或范围无效")
    return value


def _samples(rows: Any, width: int, split: str) -> Samples:
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"{split} 样本不能为空")
    result: Samples = {}
    for row in rows:
        if not isinstance(row, dict) or row.keys() - {"id", "values", "label"}:
            raise ValueError("样本字段无效")
        key = _identifier(row.get("id"))
        if key in result:
            raise ValueError(f"{split} 存在重复样本编号")
        vals = row.get("values")
        if not isinstance(vals, list) or len(vals) != width:
            raise ValueError("样本特征维度与模型不匹配")
        label = row.get("label")
        if "label" in row and (type(label) is not bool or split == "score"):
            raise ValueError("训练和评估标签须为布尔值，新样本不接收标签")
        result[key] = tuple(_integer(x) for x in vals), label
    if split in ("calibration", "validation") and {v[1] for v in result.values()} != {True, False}:
        raise ValueError(f"{split} 需要完整标签且同时包含正常和异常样本")
    return result


def _feedback(rows: Any, train: Samples) -> dict[str, bool]:
    if not isinstance(rows, list):
        raise ValueError("反馈必须是列表")
    labels: dict[str, bool] = {}
    for row in rows:
        if (
            not isinstance(row, dict)
            or row.keys() != {"id", "label"}
            or type(row["label"]) is not bool
        ):
            raise ValueError("反馈需包含样本编号及布尔标签")
        key = _identifier(row["id"])
        if key not in train or key in labels:
            raise ValueError("仅允许对训练集的每个编号反馈一次")
        labels[key] = row["label"]
    return labels


def _dump(tree: Tree) -> list[Any] | str:
    if isinstance(tree, _Node):
        return [tree.column, tree.pivot, _dump(tree.left), _dump(tree.right)]
    return tree.hex()


def _load(tree: Any, width: int, limit: int, depth: int = 0) -> Tree:
    if isinstance(tree, str) and len(tree) <= 32:
        try:
            length = float.fromhex(tree)
        except (ValueError, OverflowError) as exc:
            raise ValueError("模型叶子节点损坏") from exc
        if (
            not isfinite(length)
            or not depth <= length <= depth + _adjust(128)
            or length.hex() != tree
        ):
            raise ValueError("模型路径长度无效")
        return length
    if not isinstance(tree, list) or len(tree) != 4 or depth >= limit:
        raise ValueError("模型树结构无效")
    return _Node(
        _integer(tree[0], 0, width - 1),
        _integer(tree[1]),
        _load(tree[2], width, limit, depth + 1),
        _load(tree[3], width, limit, depth + 1),
    )


def _score(point: Point, trees: list[Tree], size: int) -> int:
    length = 0.0
    for node in trees:
        while isinstance(node, _Node):
            node = node.left if point[node.column] <= node.pivot else node.right
        length += node
    return round(_PPM * 2 ** (-length / (_TREES * _adjust(size))))


def _labelled(samples: Samples, trees: list[Tree], size: int) -> Results:
    return [
        (_score(point, trees, size), label)
        for point, label in samples.values()
        if label is not None
    ]


def _threshold(results: Results) -> int:
    """遍历所有可分界的分数，最大化平衡准确率。同分时优先减少漏报。"""
    pos = sum(t for _, t in results)
    neg = len(results) - pos
    tp = fp = 0
    best = (-1, -1)
    cutoff = _PPM
    for score, group in groupby(sorted(results, reverse=True), key=lambda x: x[0]):
        for _, label in group:
            tp += int(label)
            fp += int(not label)
        rank = (tp * neg + (neg - fp) * pos, tp)
        if rank > best:
            best = rank
            cutoff = score
    return cutoff


def _metrics(results: Results, cutoff: int) -> Data:
    pos = sum(t for _, t in results)
    neg = len(results) - pos
    tp = sum(t for s, t in results if s >= cutoff)
    fp = sum(not t for s, t in results if s >= cutoff)
    fn, tn = pos - tp, neg - fp
    return {
        "count": len(results),
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "accuracy_ppm": rounded((tp + tn) * _PPM, len(results)),
        "balanced_accuracy_ppm": rounded((tp * neg + tn * pos) * _PPM, 2 * pos * neg),
        "false_positive_rate_ppm": rounded(fp * _PPM, neg),
        "false_negative_rate_ppm": rounded(fn * _PPM, pos),
    }


def train_model(config: Data) -> Data:
    """按版本生成完整 JSON 模型。反馈覆盖训练标签，已知异常不进入拟合。"""
    required = {"version", "features", "train", "calibration", "validation"}
    if (
        not isinstance(config, dict)
        or not required <= config.keys()
        or config.keys() - required - {"feedback"}
    ):
        raise ValueError("模型配置字段缺失或多余")
    version = _integer(config["version"], 1)
    features = _features(config["features"])
    train = _samples(config["train"], len(features), "train")
    calib = _samples(config["calibration"], len(features), "calibration")
    valid = _samples(config["validation"], len(features), "validation")
    if train.keys() & calib.keys() or train.keys() & valid.keys() or calib.keys() & valid.keys():
        raise ValueError("训练、校准和验证集的样本编号必须互不重复")
    feedback = _feedback(config.get("feedback", []), train)
    baseline = sorted(p for k, (p, label) in train.items() if not feedback.get(k, label))
    if len(baseline) < _MIN_ROWS or baseline[0] == baseline[-1]:
        raise ValueError(f"训练基线至少 {_MIN_ROWS} 行且特征不能全相同")
    size = min(128, len(baseline))
    rng = Random(_SEED)
    trees = [_fit(rng.sample(baseline, size), 0, ceil(log2(size)), rng) for _ in range(_TREES)]
    calibration = _labelled(calib, trees, size)
    cutoff = _threshold(calibration)
    model: Data = {
        "algorithm": _ALGORITHM,
        "version": version,
        "features": features,
        "seed": _SEED,
        "sample_size": size,
        "train_count": len(train),
        "baseline_count": len(baseline),
        "feedback_count": len(feedback),
        "data_sha256": _sha(
            {"train": train, "calibration": calib, "validation": valid, "feedback": feedback}
        ),
        "threshold_ppm": cutoff,
        "calibration_metrics": _metrics(calibration, cutoff),
        "metrics": _metrics(_labelled(valid, trees, size), cutoff),
        "forest": [_dump(t) for t in trees],
    }
    return {**model, "digest": _sha(model)}


def score_model(model: Data, samples: list[Data]) -> Data:
    """仅读取已训练模型。复核标志只提供审计线索，不自动判定违规。"""
    if not isinstance(model, dict) or model.get("algorithm") != _ALGORITHM:
        raise ValueError("不支持的审计模型")
    if model.get("digest") != _sha({k: v for k, v in model.items() if k != "digest"}):
        raise ValueError("审计模型摘要不符")
    version = _integer(model.get("version"), 1)
    width = len(_features(model.get("features")))
    size = _integer(model.get("sample_size"), _MIN_ROWS, 128)
    cutoff = _integer(model.get("threshold_ppm"), 0, _PPM)
    forest = model.get("forest")
    if not isinstance(forest, list) or len(forest) != _TREES:
        raise ValueError("审计模型树数量无效")
    trees = [_load(tree, width, ceil(log2(size))) for tree in forest]
    rows = []
    for key, (point, _) in _samples(samples, width, "score").items():
        score = _score(point, trees, size)
        rows.append({"id": key, "score_ppm": score, "review": score >= cutoff})
    return {
        "version": version,
        "model_digest": model["digest"],
        "threshold_ppm": cutoff,
        "rows": rows,
        "review_count": sum(bool(r["review"]) for r in rows),
    }
