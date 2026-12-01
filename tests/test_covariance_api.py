"""标定 / 协方差 API 端到端测试。

覆盖:批量补录与更正、非负十进制、整批原子性、仅变化项留档、沿用上版、
两差图相减语义、同图号即方差、各曝光独立、同曝光双侧非零才参与、
缺方差只标受影响项为未知、默认当前版本与按版本续查、服务重启后复算。
"""
import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch, db_path):
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def db_path(tmp_path):
    return tmp_path / "api.db"


def make_grid(client, name="field-1"):
    r = client.post("/grids", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def add_exposures(client, grid_id, labels):
    r = client.post(f"/grids/{grid_id}/exposures", json={"labels": labels})
    assert r.status_code == 201, r.text
    return {e["label"]: e["id"] for e in r.json()["exposures"]}


def add_image(client, grid_id, name, weights, readable=True):
    r = client.post(
        f"/grids/{grid_id}/images",
        json={"name": name, "kind": "stack", "weights": weights, "readable": readable},
    )
    assert r.status_code == 201, r.text
    return r.json()


def calibrate(client, grid_id, entries, expect=201):
    r = client.post(f"/grids/{grid_id}/calibrations", json={"entries": entries})
    assert r.status_code == expect, r.text
    return r.json()


def cov(client, grid_id, items, version=None):
    body = {"items": items}
    if version is not None:
        body["version"] = version
    r = client.post(f"/grids/{grid_id}/covariances", json=body)
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------- 标定登记


def test_calibrate_records_decimal_exactly(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2", "E3"])
    out = calibrate(
        client,
        gid,
        [
            {"exposure": "E1", "variance": "0.25"},
            {"exposure": "E2", "variance": "1.50"},
        ],
    )
    assert out["version"] == 1
    assert out["previous_version"] == 0
    assert out["entries"] == [
        {"exposure": "E1", "variance": "0.25", "previous_variance": None},
        {"exposure": "E2", "variance": "1.5", "previous_variance": None},
    ]
    # 版本视图:全量有效方差
    view = client.get(f"/grids/{gid}/calibrations/1").json()
    assert view["variances"] == [
        {"exposure": "E1", "variance": "0.25"},
        {"exposure": "E2", "variance": "1.5"},
    ]


def test_calibrate_rejects_invalid_decimal_strings(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1"])
    for bad in ["-1", "1e-3", "abc", "", "1.", ".5", "+1"]:
        r = client.post(
            f"/grids/{gid}/calibrations",
            json={"entries": [{"exposure": "E1", "variance": bad}]},
        )
        assert r.status_code == 422, (bad, r.text)
    # 数值型而非字符串也拒绝(不接受浮点/implicit 转换)
    r = client.post(
        f"/grids/{gid}/calibrations",
        json={"entries": [{"exposure": "E1", "variance": 1.5}]},
    )
    assert r.status_code == 422


def test_calibrate_batch_is_atomic(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    # 一项合法一项非法 → 整批拒绝,合法项也不生效
    r = client.post(
        f"/grids/{gid}/calibrations",
        json={
            "entries": [
                {"exposure": "E1", "variance": "2"},
                {"exposure": "E2", "variance": "-3"},
            ]
        },
    )
    assert r.status_code == 422
    assert client.get(f"/grids/{gid}/calibrations").json()["versions"] == []
    assert client.get(f"/grids/{gid}/calibrations/0").json()["variances"] == []


def test_calibrate_unknown_exposure_rejects_whole_batch(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1"])
    r = client.post(
        f"/grids/{gid}/calibrations",
        json={
            "entries": [
                {"exposure": "E1", "variance": "1"},
                {"exposure": "NOPE", "variance": "2"},
            ]
        },
    )
    assert r.status_code == 422
    assert r.json()["detail"]["error"] == "unknown_exposures"
    assert client.get(f"/grids/{gid}/calibrations").json()["versions"] == []


def test_calibrate_duplicate_exposure_in_batch_rejected(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1"])
    r = client.post(
        f"/grids/{gid}/calibrations",
        json={
            "entries": [
                {"exposure": "E1", "variance": "1"},
                {"exposure": "E1", "variance": "2"},
            ]
        },
    )
    assert r.status_code == 422


def test_calibrate_correction_only_archives_changes(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    calibrate(
        client, gid, [{"exposure": "E1", "variance": "1"},
                      {"exposure": "E2", "variance": "2"}]
    )
    out = calibrate(
        client,
        gid,
        [
            # E1 未变,E2 更正为 3
            {"exposure": "E1", "variance": "1"},
            {"exposure": "E2", "variance": "3"},
        ],
    )
    assert out["version"] == 2
    assert out["previous_version"] == 1
    assert out["entries"] == [
        {"exposure": "E2", "variance": "3", "previous_variance": "2"}
    ]
    # 版本 1 保持旧值;版本 2 汇总为 E1=1, E2=3
    assert client.get(f"/grids/{gid}/calibrations/1").json()["variances"] == [
        {"exposure": "E1", "variance": "1"},
        {"exposure": "E2", "variance": "2"},
    ]
    assert client.get(f"/grids/{gid}/calibrations/2").json()["variances"] == [
        {"exposure": "E1", "variance": "1"},
        {"exposure": "E2", "variance": "3"},
    ]


def test_calibrate_rejected_batch_keeps_prior_version(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    calibrate(client, gid, [{"exposure": "E1", "variance": "1"}])  # v1
    r = client.post(
        f"/grids/{gid}/calibrations",
        json={
            "entries": [
                {"exposure": "E1", "variance": "9"},   # 本应变化
                {"exposure": "E2", "variance": "-1"},  # 非法 → 整批退回
            ]
        },
    )
    assert r.status_code == 422
    # 整批退回:版本仍为 1,E1 仍为旧值
    versions = client.get(f"/grids/{gid}/calibrations").json()["versions"]
    assert [v["version"] for v in versions] == [1]
    assert client.get(f"/grids/{gid}/calibrations/1").json()["variances"] == [
        {"exposure": "E1", "variance": "1"}
    ]


def test_calibrate_no_change_keeps_previous_version(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1"])
    calibrate(client, gid, [{"exposure": "E1", "variance": "1.0"}])
    out = calibrate(
        client, gid, [{"exposure": "E1", "variance": "1"}], expect=200
    )
    assert out["version"] == 1
    assert out["previous_version"] == 1
    assert out["entries"] == []
    # 没有多出版本
    versions = client.get(f"/grids/{gid}/calibrations").json()["versions"]
    assert [v["version"] for v in versions] == [1]


# -------------------------------------------------------------- 协方差查询


def _setup_diffs(client, gid):
    """登记三张图素材并构造差图(均为“前图减后图”):

    A={E1:2,E2:1}, B={E1:1}, C={E2:1}
    ab = A - B: E1 净 1, E2 净 1
    ac = A - C: E1 净 2, E2 净 0
    aa = A - A: 零图(E1 净 0, E2 净 0)
    """
    ex = add_exposures(client, gid, ["E1", "E2"])
    a = add_image(client, gid, "A", {"E1": 2, "E2": 1})
    b = add_image(client, gid, "B", {"E1": 1})
    c = add_image(client, gid, "C", {"E2": 1})
    ref_ab = {"front_image_id": a["id"], "back_image_id": b["id"]}
    ref_ac = {"front_image_id": a["id"], "back_image_id": c["id"]}
    ref_aa = {"front_image_id": a["id"], "back_image_id": a["id"]}
    return ex, {"ab": ref_ab, "ac": ref_ac, "aa": ref_aa, "a": a, "b": b}


def test_covariance_uses_front_minus_back_and_exact_decimals(client):
    gid = make_grid(client)
    _, refs = _setup_diffs(client, gid)
    calibrate(
        client,
        gid,
        [{"exposure": "E1", "variance": "0.25"},
         {"exposure": "E2", "variance": "1.5"}],
    )
    out = cov(
        client,
        gid,
        [
            {"first": refs["ab"], "second": refs["ab"]},  # Var(A-B)
            {"first": refs["ab"], "second": refs["ac"]},  # Cov(A-B, A-C)
            {"first": refs["aa"], "second": refs["aa"]},  # 零图方差
        ],
        version=1,
    )
    assert out["version"] == 1
    assert out["unknown_items"] == []
    # Var(A-B): E1 净 1, E2 净 1 → 1·0.25 + 1·1.5 = 1.75
    assert out["items"][0]["kind"] == "variance"
    assert out["items"][0]["value"] == "1.75"
    # Cov(A-B, A-C): E1 1·2·0.25 = 0.5;E2 净 0 不参与
    assert out["items"][1]["kind"] == "covariance"
    assert out["items"][1]["value"] == "0.5"
    assert out["items"][1]["contributing_exposures"] == ["E1"]
    # 前图与后图相同 → 零图,方差为 0,不依赖任何标定
    assert out["items"][2]["kind"] == "variance"
    assert out["items"][2]["value"] == "0"


def test_covariance_zero_net_weight_skips_uncalibrated_exposure(client):
    # E2 全程未标定,但在差图 A-C 的 E2 净权重为 0 → 不阻碍查询
    gid = make_grid(client)
    _, refs = _setup_diffs(client, gid)
    calibrate(client, gid, [{"exposure": "E1", "variance": "0.5"}], expect=201)
    out = cov(client, gid, [{"first": refs["ab"], "second": refs["ac"]}])
    # A-B 的 E2 净 1、A-C 的 E2 净 0:只计 E1 → 1·2·0.5 = 1
    assert out["unknown_items"] == []
    assert out["items"][0]["value"] == "1"


def test_covariance_missing_variance_marks_only_affected_items(client):
    gid = make_grid(client)
    _, refs = _setup_diffs(client, gid)
    calibrate(client, gid, [{"exposure": "E1", "variance": "0.5"}])  # 缺 E2
    out = cov(
        client,
        gid,
        [
            {"first": refs["ab"], "second": refs["ab"]},  # 需 E2 → 未知
            {"first": refs["ac"], "second": refs["ac"]},  # E2 净 0 → 已知
            {"first": refs["ab"], "second": refs["ac"]},  # E2 净 0 → 已知
        ],
    )
    assert out["unknown_items"] == [0]
    assert out["items"][0]["known"] is False
    assert out["items"][0]["value"] is None
    # 其余项仍给出精确值
    assert out["items"][1]["known"] is True
    # Var(A-C): E1 净 2 → 4·0.5 = 2
    assert out["items"][1]["value"] == "2"
    # Cov(A-B, A-C): 1·2·0.5 = 1
    assert out["items"][2]["value"] == "1"
    # 缺项清单只列受影响的曝光与项号
    assert out["missing_variances"] == [{"exposure": "E2", "needed_for": [0]}]


def test_covariance_defaults_to_current_version(client):
    gid = make_grid(client)
    _, refs = _setup_diffs(client, gid)
    calibrate(client, gid, [{"exposure": "E1", "variance": "1"}])  # v1
    calibrate(client, gid, [{"exposure": "E1", "variance": "2"}])  # v2
    out = cov(client, gid, [{"first": refs["ac"], "second": refs["ac"]}])
    assert out["version"] == 2
    # Var(A-C): 4·2 = 8
    assert out["items"][0]["value"] == "8"


def test_covariance_pinned_to_earlier_version(client):
    gid = make_grid(client)
    _, refs = _setup_diffs(client, gid)
    calibrate(client, gid, [{"exposure": "E1", "variance": "1"}])  # v1
    calibrate(client, gid, [{"exposure": "E1", "variance": "4"}])  # v2
    first = cov(client, gid, [{"first": refs["ac"], "second": refs["ac"]}])
    assert first["version"] == 2 and first["items"][0]["value"] == "16"
    # 按返回的旧版本续查:Var = 4·1 = 4
    old = cov(
        client,
        gid,
        [{"first": refs["ac"], "second": refs["ac"]}],
        version=1,
    )
    assert old["version"] == 1
    assert old["items"][0]["value"] == "4"
    # 不存在的版本
    r = client.post(
        f"/grids/{gid}/covariances",
        json={"items": [{"first": refs["ac"], "second": refs["ac"]}], "version": 9},
    )
    assert r.status_code == 422
    assert r.json()["detail"]["error"] == "unknown_calibration_version"


def test_covariance_reproducible_after_restart(client, tmp_path, monkeypatch, db_path):
    gid = make_grid(client)
    _, refs = _setup_diffs(client, gid)
    calibrate(client, gid, [{"exposure": "E1", "variance": "0.125"}])
    before = cov(
        client,
        gid,
        [{"first": refs["ac"], "second": refs["ac"]}],
        version=1,
    )
    # Var(A-C) = 4·0.125 = 0.5
    assert before["items"][0]["value"] == "0.5"
    # 模拟服务重启:新建 TestClient,复用同一库文件
    with TestClient(app) as c2:
        after = cov(
            c2,
            gid,
            [{"first": refs["ac"], "second": refs["ac"]}],
            version=1,
        )
    assert after["version"] == 1
    assert after["items"][0]["value"] == "0.5"


def test_covariance_flat_form_queries_difference_image_variance(client):
    gid = make_grid(client)
    _, refs = _setup_diffs(client, gid)
    calibrate(client, gid, [{"exposure": "E1", "variance": "0.25"},
                            {"exposure": "E2", "variance": "1.5"}])
    # 扁平写法 = 两张差图都取 A - B,即查 Var(A-B)
    out = cov(
        client,
        gid,
        [{"front_image_id": refs["a"]["id"], "back_image_id": refs["b"]["id"]}],
    )
    assert out["items"][0]["kind"] == "variance"
    assert out["items"][0]["value"] == "1.75"


def test_covariance_validation(client):
    gid = make_grid(client)
    _, refs = _setup_diffs(client, gid)
    # 空 items
    r = client.post(f"/grids/{gid}/covariances", json={"items": []})
    assert r.status_code == 422
    # 混用两种写法
    r = client.post(
        f"/grids/{gid}/covariances",
        json={"items": [{"first": refs["aa"], "front_image_id": 1, "back_image_id": 1}]},
    )
    assert r.status_code == 422
    # 扁平写法缺一图号
    r = client.post(
        f"/grids/{gid}/covariances",
        json={"items": [{"front_image_id": 1}]},
    )
    assert r.status_code == 422
    # 仅给 second
    r = client.post(
        f"/grids/{gid}/covariances",
        json={"items": [{"second": refs["aa"]}]},
    )
    assert r.status_code == 422
    # 跨网格 / 不存在的图号
    r = client.post(
        f"/grids/{gid}/covariances",
        json={"items": [{"first": {"front_image_id": 1, "back_image_id": 999},
                         "second": refs["aa"]}]},
    )
    assert r.status_code == 404
    assert r.json()["detail"]["error"] == "image_not_in_grid"


def test_covariance_grid_not_found(client):
    assert client.post(
        "/grids/9999/covariances",
        json={"items": [{"front_image_id": 1, "back_image_id": 1}]},
    ).status_code == 404


def test_covariance_exact_decimal_no_float_error(client):
    # 0.1 一类的二进制误差最容易在浮点里暴露:三个曝光各 0.1、权重 1 → 精确 0.3
    gid = make_grid(client)
    add_exposures(client, gid, ["A", "B", "C"])
    img = add_image(client, gid, "I", {"A": 1, "B": 1, "C": 1})
    empty = add_image(client, gid, "EMPTY", {})
    calibrate(
        client,
        gid,
        [{"exposure": "A", "variance": "0.1"},
         {"exposure": "B", "variance": "0.1"},
         {"exposure": "C", "variance": "0.1"}],
    )
    # 差图 D = I - 空图 = {A:1,B:1,C:1};Var(D, D) = 0.1×3 = 0.3
    d = {"front_image_id": img["id"], "back_image_id": empty["id"]}
    out = cov(client, gid, [{"first": d, "second": d}])
    assert out["items"][0]["kind"] == "variance"
    assert out["items"][0]["value"] == "0.3"


def test_covariance_equal_net_weights_is_variance_kind(client):
    # 两张“不同”的差图净权重相同 → 值等于方差,kind 为 variance
    gid = make_grid(client)
    add_exposures(client, gid, ["E1"])
    i1 = add_image(client, gid, "I1", {"E1": 2})
    i2 = add_image(client, gid, "I2", {"E1": 3})
    i3 = add_image(client, gid, "I3", {"E1": 1})
    calibrate(client, gid, [{"exposure": "E1", "variance": "0.5"}])
    # I1 - I3 净 1;I2 - I1 净 1,两者净权重相同
    d1 = {"front_image_id": i1["id"], "back_image_id": i3["id"]}
    d2 = {"front_image_id": i2["id"], "back_image_id": i1["id"]}
    out = cov(client, gid, [{"first": d1, "second": d2}])
    assert out["items"][0]["kind"] == "variance"
    assert out["items"][0]["value"] == "0.5"


def test_covariance_version_zero_baseline(client):
    # 未标定基线:任何参与项均缺方差 → 未知;但双侧净权重为 0 的项仍为 0
    gid = make_grid(client)
    add_exposures(client, gid, ["E1"])
    i1 = add_image(client, gid, "I1", {"E1": 2})
    out = cov(
        client,
        gid,
        [{"front_image_id": i1["id"], "back_image_id": i1["id"]}],
        version=0,
    )
    assert out["version"] == 0
    # 零图,不依赖任何方差
    assert out["items"][0]["value"] == "0"
    assert out["unknown_items"] == []


def test_covariance_future_version_rejected(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1"])
    i1 = add_image(client, gid, "I1", {"E1": 1})
    calibrate(client, gid, [{"exposure": "E1", "variance": "1"}])
    r = client.post(
        f"/grids/{gid}/covariances",
        json={"items": [{"front_image_id": i1["id"], "back_image_id": i1["id"]}],
              "version": 5},
    )
    assert r.status_code == 422
    assert r.json()["detail"]["error"] == "unknown_calibration_version"
