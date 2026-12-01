"""噪声方差标定与差图协方差的单元测试:精确十进制、版本档案、协方差语义。"""
from fractions import Fraction

import pytest

from app.covariance import build_difference_image, covariance
from app.db import db_session, init_db
from app.noise import (
    DecimalFormatError,
    apply_calibration,
    format_decimal,
    parse_decimal,
)


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "noise.db"))
    init_db()
    with db_session() as c:
        c.execute("INSERT INTO grids (id, name) VALUES (1, 'g')")
        c.execute("INSERT INTO exposures (id, grid_id, label) VALUES (10, 1, 'E10')")
        c.execute("INSERT INTO exposures (id, grid_id, label) VALUES (11, 1, 'E11')")
        yield c


# --------------------------------------------------------------- 十进制解析


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0", Fraction(0)),
        ("1", Fraction(1)),
        ("1.5", Fraction(3, 2)),
        ("0.25", Fraction(1, 4)),
        ("2.50", Fraction(5, 2)),
        ("0.125", Fraction(1, 8)),
        ("10.0625", Fraction(161, 16)),
    ],
)
def test_parse_decimal_exact(raw, expected):
    assert parse_decimal(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["", "-1", "+1", "1e3", "1.", ".5", " 1", "1 ", "abc", "1.2.3", "0x10"],
)
def test_parse_decimal_rejects_malformed(raw):
    with pytest.raises(DecimalFormatError):
        parse_decimal(raw)


def test_parse_decimal_rejects_overflow_scale():
    with pytest.raises(DecimalFormatError):
        parse_decimal("1." + "0" * 101)
    with pytest.raises(DecimalFormatError):
        parse_decimal("1" * 201)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Fraction(0), "0"),
        (Fraction(3, 2), "1.5"),
        (Fraction(-3, 2), "-1.5"),
        (Fraction(161, 16), "10.0625"),
        (Fraction(1, 8), "0.125"),
        (Fraction(5, 2), "2.5"),
        (Fraction(2), "2"),
        (Fraction(1, 3), None),  # 非有限小数,拒绝
    ],
)
def test_format_decimal(value, expected):
    if expected is None:
        with pytest.raises(DecimalFormatError):
            format_decimal(value)
    else:
        assert format_decimal(value) == expected
        if not expected.startswith("-"):
            # 非负值应可被 parse_decimal 原样解析回原值
            assert parse_decimal(format_decimal(value)) == value
        else:
            # 负值(仅协方差值可能出现)可用其绝对值往返
            assert -parse_decimal(format_decimal(value)[1:]) == value


# ------------------------------------------------------------- 差图与协方差


def _diff(front: dict[int, int], back: dict[int, int]):
    return build_difference_image(front, back)


def test_build_difference_image_is_front_minus_back():
    diff = _diff({1: 2, 2: 3}, {1: 1, 2: 3, 3: 5})
    # E1: 2-1=1;E2: 3-3=0 被丢;E3: 0-5=-5
    assert diff.net_weights == {1: 1, 3: -5}


def test_covariance_diagonal_is_variance():
    d = _diff({1: 2, 2: 1}, {})
    result = covariance(d, d, {1: Fraction(1, 4), 2: Fraction(9, 4)})
    assert result.known
    # 2²·1/4 + 1²·9/4 = 1 + 9/4 = 13/4
    assert result.value == Fraction(13, 4)
    assert result.contributing == [1, 2]


def test_covariance_cross_uses_product_of_net_weights():
    a = _diff({1: 3, 2: 2}, {})
    b = _diff({1: 1}, {2: 1})  # E2 net = -1
    result = covariance(a, b, {1: Fraction(1, 2), 2: Fraction(5)})
    assert result.known
    # E1: 3·1·1/2 = 3/2;E2: 2·(-1)·5 = -10 → -17/2
    assert result.value == Fraction(-17, 2)


def test_covariance_skips_exposures_with_zero_net_weight_on_either_side():
    a = _diff({1: 2}, {})
    b = _diff({2: 1}, {})
    # 没有共同非零曝光,结果恰为 0,且不需要任何方差
    result = covariance(a, b, {})
    assert result.known and result.value == Fraction(0)
    assert result.contributing == []


def test_covariance_missing_variance_marks_unknown_without_partial_value():
    d1 = _diff({1: 1, 2: 1}, {})
    d2 = _diff({1: 1, 2: 1}, {})
    # 有 E1 方差,缺 E2 方差 → 整项未知,不返回部分和
    result = covariance(d1, d2, {1: Fraction(1, 4)})
    assert not result.known
    assert result.value is None
    assert result.missing == [2]


def test_covariance_unneeded_missing_variance_does_not_block():
    # 两张差图里该曝光都非零,但若某曝光只在一侧非零就不需要它的方差:
    # A−B 含 E1(1) 与 E2(1);A−A 为方差图,含 E1(1) 与 E2(1)。
    # 这里构造 B 的内含使 E2 在第二张差图中相减归零。
    a = _diff({1: 1, 2: 1}, {})
    b = _diff({1: 1}, {2: 1})
    # 令 a 的 E2 净权重为 0:E2 在 a 中两侧相消
    a = _diff({1: 1, 2: 1}, {2: 1})
    result = covariance(a, b, {1: Fraction(1)})
    assert result.known
    assert result.value == Fraction(1)
    assert result.contributing == [1]  # E2 在 a 中净权重为 0,不参与


# ------------------------------------------------------------- 版本档案


def test_apply_calibration_versions_and_delta_archive(conn):
    changed = apply_calibration(
        conn, 1, {10: Fraction(1), 11: Fraction(2)}, "t0"
    )
    assert changed == (0, 1, {10: None, 11: None})

    # 只更正 E10:新版本只存 E10 的增量,不重复 E11
    _, version, delta = apply_calibration(conn, 1, {10: Fraction(3)}, "t1")
    assert version == 2
    assert delta == {10: Fraction(1)}
    rows = conn.execute(
        "SELECT version, exposure_id, variance FROM noise_calibration_entries"
        " WHERE grid_id = 1 ORDER BY version, exposure_id"
    ).fetchall()
    assert [(r["version"], r["exposure_id"], r["variance"]) for r in rows] == [
        (1, 10, "1"),
        (1, 11, "2"),
        (2, 10, "3"),
    ]


def test_apply_calibration_no_change_keeps_version(conn):
    apply_calibration(conn, 1, {10: Fraction(1)}, "t0")
    previous, version, delta = apply_calibration(
        conn, 1, {10: Fraction(2, 2)}, "t1"  # 等价数值,不算变化
    )
    assert (previous, version, delta) == (1, 1, {})
