"""噪声方差标定:精确十进制解析 / 格式化,以及按版本存档的方差存取。

方差一律以非负十进制字符串对外交互,内部用 ``Fraction`` 精确表示,
不使用二进制浮点,避免 0.1 一类的误差。版本档案只记录新增 / 变化的
曝光方差,某版本下的有效方差 = 该版本及更早版本中最新的一条记录。
"""
from __future__ import annotations

import re
import sqlite3
from fractions import Fraction

# 宽松的非负十进制:整数或带小数,不接受正负号、指数、空串。
_DECIMAL_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")

MAX_DECIMAL_LENGTH = 200
MAX_DECIMAL_SCALE = 100


class DecimalFormatError(ValueError):
    """方差字符串不符合非负十进制格式,或超出精度上限。"""


def parse_decimal(raw: str) -> Fraction:
    """把非负十进制字符串解析为精确的 ``Fraction``。

    拒绝负数、正号、指数记法、空串与超长 / 超精度输入。
    """
    if not isinstance(raw, str):
        raise DecimalFormatError("方差必须以十进制字符串提交")
    if not raw:
        raise DecimalFormatError("方差不能为空字符串")
    if len(raw) > MAX_DECIMAL_LENGTH:
        raise DecimalFormatError(
            f"方差字符串过长(上限 {MAX_DECIMAL_LENGTH} 个字符)"
        )
    if _DECIMAL_RE.fullmatch(raw) is None:
        raise DecimalFormatError(
            f"方差必须为非负十进制字符串(如 \"1.5\"、\"0\"、\"0.125\"): {raw!r}"
        )
    integer, _, fraction = raw.partition(".")
    if len(fraction) > MAX_DECIMAL_SCALE:
        raise DecimalFormatError(
            f"小数位过多(上限 {MAX_DECIMAL_SCALE} 位)"
        )
    value = Fraction(int(integer + fraction or "0"), 10 ** len(fraction))
    if value < 0:  # 防御性:正则已排除负号
        raise DecimalFormatError("方差不能为负")
    return value


def format_decimal(value: Fraction) -> str:
    """把 ``Fraction`` 还原为精确十进制字符串(去掉末尾多余的 0)。

    只接受有限小数;方差由十进制字符串与整数权重运算而来,必然有限。
    """
    value = Fraction(value)
    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    numerator, denominator = abs(value).numerator, abs(value).denominator
    twos = fives = 0
    rest = denominator
    while rest % 2 == 0:
        rest //= 2
        twos += 1
    while rest % 5 == 0:
        rest //= 5
        fives += 1
    if rest != 1:
        raise DecimalFormatError(
            f"结果不是有限小数,无法用十进制精确表示: {value}"
        )
    scale = max(twos, fives)
    scaled = numerator * 10 ** scale // denominator  # 精确整除
    digits = str(scaled).rjust(scale + 1, "0")
    if scale:
        whole, frac = digits[:-scale], digits[-scale:]
        frac = frac.rstrip("0")
        rendered = whole + ("." + frac if frac else "")
    else:
        rendered = digits
    return sign + rendered


# ------------------------------------------------------------- 版本与方差存取


def current_version(conn: sqlite3.Connection, grid_id: int) -> int:
    """当前标定版本;从未标定为 0。"""
    row = conn.execute(
        "SELECT MAX(version) AS version FROM noise_calibrations WHERE grid_id = ?",
        (grid_id,),
    ).fetchone()
    return int(row["version"]) if row and row["version"] is not None else 0


def load_effective_variances(
    conn: sqlite3.Connection, grid_id: int, version: int
) -> dict[int, Fraction]:
    """读取指定版本生效的全部方差(每个曝光取 <= 该版本的最新记录)。"""
    if version <= 0:
        return {}
    rows = conn.execute(
        """
        SELECT e.exposure_id AS exposure_id, e.variance AS variance
        FROM noise_calibration_entries e
        JOIN (
            SELECT exposure_id, MAX(version) AS latest
            FROM noise_calibration_entries
            WHERE grid_id = ? AND version <= ?
            GROUP BY exposure_id
        ) m ON m.exposure_id = e.exposure_id AND m.latest = e.version
        WHERE e.grid_id = ?
        """,
        (grid_id, version, grid_id),
    ).fetchall()
    return {r["exposure_id"]: parse_decimal(r["variance"]) for r in rows}


def apply_calibration(
    conn: sqlite3.Connection,
    grid_id: int,
    entries: dict[int, Fraction],
    created_at: str,
) -> tuple[int, int, dict[int, Fraction | None]]:
    """批量补录 / 更正方差,整批原子生效。

    仅当至少一项方差为新增或数值变化时才创建新版本,且新版本只存档
    这些新增 / 变化的项;无变化时版本号不变(沿用上版)。

    返回 ``(旧版本, 新版本, 变化项 {曝光ID: 旧值或 None})``。
    """
    previous = current_version(conn, grid_id)
    old = load_effective_variances(conn, grid_id, previous)
    changed = {eid: value for eid, value in entries.items() if old.get(eid) != value}
    if not changed:
        return previous, previous, {}

    new_version = previous + 1
    conn.execute(
        "INSERT INTO noise_calibrations (grid_id, version, created_at) VALUES (?, ?, ?)",
        (grid_id, new_version, created_at),
    )
    conn.executemany(
        "INSERT INTO noise_calibration_entries (grid_id, version, exposure_id, variance)"
        " VALUES (?, ?, ?, ?)",
        [
            (grid_id, new_version, exposure_id, format_decimal(value))
            for exposure_id, value in sorted(changed.items())
        ],
    )
    return (
        previous,
        new_version,
        {eid: old.get(eid) for eid in changed},
    )
