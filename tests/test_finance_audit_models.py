"""本地审计模型的回放、标签隔离、反馈和评估。"""

from __future__ import annotations

import json
from copy import deepcopy

import pytest

from warden_agent.finance.anomaly import Point, _scores
from warden_agent.finance.audit_models import Data, _sha, _threshold, score_model, train_model


def _config() -> Data:
    return {
        "version": 1,
        "features": ["amount_fen"],
        "train": [{"id": f"t{i}", "values": [i * 100]} for i in range(24)],
        "calibration": [
            {"id": "c1", "values": [900], "label": False},
            {"id": "c2", "values": [100000], "label": True},
        ],
        "validation": [
            {"id": "v1", "values": [1010], "label": False},
            {"id": "v2", "values": [80000], "label": True},
        ],
    }


def test_training_roundtrip_and_offline_scoring() -> None:
    config = _config()
    original = deepcopy(config)
    model = train_model(config)
    assert config == original
    for split in ("train", "calibration", "validation"):
        config[split].reverse()
    assert model == train_model(config)
    persisted = json.loads(json.dumps(model, sort_keys=True, allow_nan=False))
    assert persisted == model and "train" not in persisted
    result = score_model(persisted, [{"id": "N", "values": [995]}, {"id": "A", "values": [50000]}])
    assert result["version"] == 1
    assert result["model_digest"] == model["digest"]
    assert result["threshold_ppm"] == model["threshold_ppm"]
    assert result["review_count"] == 1
    assert [r["id"] for r in result["rows"]] == ["N", "A"]
    assert [r["review"] for r in result["rows"]] == [False, True]
    assert model["metrics"]["accuracy_ppm"] == 1_000_000


def test_same_scores_as_existing_isolation_forest() -> None:
    config = _config()
    train: list[Point] = [(i % 37 - 12, i % 7) for i in range(200)]
    targets: list[Point] = [(-10, 0), (60, 9), (300, -20), (11, 3), (11, 3)]
    config["features"] = ["delta", "days"]
    config["train"] = [{"id": f"t{i}", "values": list(p)} for i, p in enumerate(train)]
    for split in ("calibration", "validation"):
        for row in config[split]:
            row["values"].append(2)
    model = train_model(config)
    assert model["sample_size"] == 128
    report = score_model(model, [{"id": str(i), "values": list(p)} for i, p in enumerate(targets)])
    expected = _scores(train, targets)
    assert [r["score_ppm"] for r in report["rows"]] == [
        round(expected[p] * 1_000_000) for p in targets
    ]


def test_validation_errors_do_not_tune_threshold() -> None:
    config = _config()
    base = train_model(config)
    config["validation"].extend(
        [
            {"id": "v3", "values": [80000], "label": False},
            {"id": "v4", "values": [1010], "label": True},
            {"id": "v5", "values": [1010], "label": True},
        ]
    )
    model = train_model(config)
    assert model["metrics"] == {
        "count": 5,
        "tp": 1,
        "fn": 2,
        "fp": 1,
        "tn": 1,
        "accuracy_ppm": 400000,
        "balanced_accuracy_ppm": 416667,
        "false_positive_rate_ppm": 500000,
        "false_negative_rate_ppm": 666667,
    }
    for key in ("calibration_metrics", "threshold_ppm", "forest"):
        assert model[key] == base[key]
    assert model["digest"] != base["digest"]


def test_threshold_treats_ties_together_and_prefers_recall() -> None:
    assert _threshold([(100, True), (100, False), (80, True), (1, False)]) == 80
    assert _threshold([(60, True), (70, False), (90, True), (50, False)]) == 60
    assert _threshold([(90, True), (70, False), (80, True), (80, False), (10, False)]) == 80


def test_feedback_changes_only_training_baseline() -> None:
    config = _config()
    v1 = train_model(config)
    config["version"] = 2
    config["feedback"] = [{"id": "t23", "label": True}]
    v2 = train_model(config)
    assert v2["feedback_count"] == 1 and v2["train_count"] == 24
    assert v2["baseline_count"] == 23 and v2["forest"] != v1["forest"]
    config["train"][-1]["label"] = True
    config["feedback"] = []
    assert train_model(config)["forest"] == v2["forest"]
    config["feedback"] = [{"id": "t23", "label": False}]
    assert train_model(config)["forest"] == v1["forest"]


@pytest.mark.parametrize(
    "changes",
    [
        {"version": True},
        {"version": 0},
        {"features": ["same", "same"]},
        {"feedback": [{"id": "v1", "label": True}]},
        {"feedback": [{"id": "t1", "label": True}, {"id": "t1", "label": False}]},
        {"feedback": [{"id": "t2", "label": 1}]},
        {"validation": [{"id": "A", "values": [1], "label": True}]},
        {"train": [{"id": str(i), "values": [i]} for i in range(15)]},
        {"train": [{"id": str(i), "values": [9]} for i in range(16)]},
        {"train": [{"id": str(i), "values": [i], "label": i == 3} for i in range(16)]},
        {"bad": True},
    ],
)
def test_reject_bad_config(changes: Data) -> None:
    with pytest.raises(ValueError):
        train_model({**_config(), **changes})


@pytest.mark.parametrize(
    "split,key",
    [("calibration", "t2"), ("validation", "t1"), ("validation", "c2"), ("train", "t3")],
)
def test_split_leakage(split: str, key: str) -> None:
    config = _config()
    config[split][0]["id"] = key
    with pytest.raises(ValueError, match="重复"):
        train_model(config)


@pytest.mark.parametrize(
    "changes",
    [
        {"values": [True]},
        {"values": [1.0]},
        {"values": [2**63]},
        {"values": [1, 2]},
        {"values": []},
        {"id": " "},
        {"label": False},
    ],
)
def test_reject_bad_scoring_samples(changes: Data) -> None:
    with pytest.raises(ValueError):
        score_model(train_model(_config()), [{"id": "n", "values": [1], **changes}])


def test_inconsistent_digest_and_corrupt_model() -> None:
    model = train_model(_config())
    row = [{"id": "new", "values": [5]}]
    with pytest.raises(ValueError, match="摘要"):
        score_model({**model, "threshold_ppm": 0}, row)
    del model["digest"]
    for bad in ([20, 0, 1, 2], "nan", "0x1.0p+1600", [1.1], None):
        model["forest"][0] = bad
        with pytest.raises(ValueError):
            score_model({**model, "digest": _sha(model)}, row)
