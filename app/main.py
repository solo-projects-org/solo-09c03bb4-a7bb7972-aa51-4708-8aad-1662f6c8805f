"""巡天叠加图重建取图方案服务。

在同一网格上登记原片 / 叠加图及其所含原始曝光的整数权重;
针对"旧图剔除坏曝光"的目标,从当前可读图中做有理数域精确试算,
返回用图图号与精确分数系数;方案签发前复核用图可读性,
任一用图已下线则退回重算,无关图下线不影响签发。
"""
from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from fractions import Fraction

from fastapi import FastAPI, HTTPException, Response

from .db import db_session, init_db
from .schemas import (
    CalibrationCreate,
    CalibrationEntryOut,
    CalibrationOut,
    CalibrationVersionOut,
    CalibrationVersionsOut,
    CalibrationViewOut,
    CovarianceItemOut,
    CovarianceOut,
    CovarianceRequest,
    DifferenceImageRefOut,
    ExposureOut,
    ExposuresCreate,
    ExposuresOut,
    GridCreate,
    GridOut,
    ImageCreate,
    ImageOut,
    ImagesOut,
    MissingVarianceOut,
    PlanOut,
    PlanTermOut,
    ReadabilityUpdate,
    ReconstructionRequest,
    VarianceViewOut,
)
from .covariance import build_difference_image, covariance, exact_decimal
from .noise import (
    apply_calibration,
    current_version,
    format_decimal,
    load_effective_variances,
    parse_decimal,
)
from .solver import solve_combination


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(title="叠加图重建取图方案", version="1.1.0", lifespan=lifespan)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get_grid(conn: sqlite3.Connection, grid_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM grids WHERE id = ?", (grid_id,)).fetchone()
    if row is None:
        raise HTTPException(404, detail={"error": "grid_not_found", "grid_id": grid_id})
    return row


def _get_image(conn: sqlite3.Connection, image_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()
    if row is None:
        raise HTTPException(404, detail={"error": "image_not_found", "image_id": image_id})
    return row


def _image_out(conn: sqlite3.Connection, row: sqlite3.Row) -> ImageOut:
    ws = conn.execute(
        """
        SELECT e.label AS label, w.weight AS weight
        FROM image_weights w JOIN exposures e ON e.id = w.exposure_id
        WHERE w.image_id = ? ORDER BY e.label
        """,
        (row["id"],),
    ).fetchall()
    return ImageOut(
        id=row["id"],
        grid_id=row["grid_id"],
        name=row["name"],
        kind=row["kind"],
        readable=bool(row["readable"]),
        weights={w["label"]: w["weight"] for w in ws},
    )


def _image_weights(conn: sqlite3.Connection, image_id: int) -> dict[int, int]:
    """图的曝光权重,键为曝光ID。"""
    rows = conn.execute(
        "SELECT exposure_id, weight FROM image_weights WHERE image_id = ?",
        (image_id,),
    ).fetchall()
    return {r["exposure_id"]: r["weight"] for r in rows}


def _label_map(conn: sqlite3.Connection, grid_id: int) -> dict[int, str]:
    rows = conn.execute(
        "SELECT id, label FROM exposures WHERE grid_id = ?", (grid_id,)
    ).fetchall()
    return {r["id"]: r["label"] for r in rows}


def _plan_out(conn: sqlite3.Connection, plan_id: int) -> PlanOut:
    plan = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
    if plan is None:
        raise HTTPException(404, detail={"error": "plan_not_found", "plan_id": plan_id})
    old = conn.execute(
        "SELECT name FROM images WHERE id = ?", (plan["old_image_id"],)
    ).fetchone()
    bad = conn.execute(
        """
        SELECT e.label AS label FROM plan_bad_exposures pbe
        JOIN exposures e ON e.id = pbe.exposure_id
        WHERE pbe.plan_id = ? ORDER BY e.label
        """,
        (plan_id,),
    ).fetchall()
    bad_labels = {b["label"] for b in bad}
    old_weights = conn.execute(
        """
        SELECT e.label AS label, w.weight AS weight
        FROM image_weights w JOIN exposures e ON e.id = w.exposure_id
        WHERE w.image_id = ? ORDER BY e.label
        """,
        (plan["old_image_id"],),
    ).fetchall()
    terms = conn.execute(
        """
        SELECT pt.image_id AS image_id, i.name AS name, pt.num AS num, pt.den AS den
        FROM plan_terms pt JOIN images i ON i.id = pt.image_id
        WHERE pt.plan_id = ? ORDER BY pt.image_id
        """,
        (plan_id,),
    ).fetchall()
    return PlanOut(
        id=plan["id"],
        grid_id=plan["grid_id"],
        old_image_id=plan["old_image_id"],
        old_image_name=old["name"],
        status=plan["status"],
        bad_exposures=sorted(bad_labels),
        target_weights={
            w["label"]: w["weight"] for w in old_weights if w["label"] not in bad_labels
        },
        terms=[
            PlanTermOut(
                image_id=t["image_id"],
                image_name=t["name"],
                numerator=t["num"],
                denominator=t["den"],
                coefficient=str(Fraction(t["num"], t["den"])),
            )
            for t in terms
        ],
    )


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


# ---------------------------------------------------------------- 网格与曝光


@app.post("/grids", status_code=201, response_model=GridOut)
def create_grid(body: GridCreate) -> GridOut:
    with db_session() as conn:
        try:
            cur = conn.execute("INSERT INTO grids (name) VALUES (?)", (body.name,))
        except sqlite3.IntegrityError:
            raise HTTPException(
                409, detail={"error": "grid_exists", "name": body.name}
            )
        return GridOut(id=cur.lastrowid, name=body.name)


@app.get("/grids/{grid_id}", response_model=GridOut)
def get_grid(grid_id: int) -> GridOut:
    with db_session() as conn:
        row = _get_grid(conn, grid_id)
        return GridOut(id=row["id"], name=row["name"])


@app.post("/grids/{grid_id}/exposures", status_code=201, response_model=ExposuresOut)
def register_exposures(grid_id: int, body: ExposuresCreate) -> ExposuresOut:
    """登记网格内的原始曝光(幂等:已存在的标签原样返回)。"""
    with db_session() as conn:
        _get_grid(conn, grid_id)
        for label in body.labels:
            conn.execute(
                "INSERT OR IGNORE INTO exposures (grid_id, label) VALUES (?, ?)",
                (grid_id, label),
            )
        marks = ", ".join("?" for _ in body.labels)
        rows = conn.execute(
            f"SELECT id, label FROM exposures WHERE grid_id = ? AND label IN ({marks})"
            " ORDER BY id",
            (grid_id, *body.labels),
        ).fetchall()
        return ExposuresOut(
            grid_id=grid_id,
            exposures=[ExposureOut(id=r["id"], label=r["label"]) for r in rows],
        )


@app.get("/grids/{grid_id}/exposures", response_model=ExposuresOut)
def list_exposures(grid_id: int) -> ExposuresOut:
    with db_session() as conn:
        _get_grid(conn, grid_id)
        rows = conn.execute(
            "SELECT id, label FROM exposures WHERE grid_id = ? ORDER BY id", (grid_id,)
        ).fetchall()
        return ExposuresOut(
            grid_id=grid_id,
            exposures=[ExposureOut(id=r["id"], label=r["label"]) for r in rows],
        )


# -------------------------------------------------------------------- 图登记


@app.post("/grids/{grid_id}/images", status_code=201, response_model=ImageOut)
def register_image(grid_id: int, body: ImageCreate) -> ImageOut:
    """登记原片 / 叠加图,weights 为 {曝光标签: 非零整数权重}。"""
    with db_session() as conn:
        _get_grid(conn, grid_id)
        labels = sorted(body.weights)
        found: dict[str, int] = {}
        if labels:
            marks = ", ".join("?" for _ in labels)
            rows = conn.execute(
                f"SELECT id, label FROM exposures WHERE grid_id = ? AND label IN ({marks})",
                (grid_id, *labels),
            ).fetchall()
            found = {r["label"]: r["id"] for r in rows}
        missing = [label for label in labels if label not in found]
        if missing:
            raise HTTPException(
                422, detail={"error": "unknown_exposures", "labels": missing}
            )
        try:
            cur = conn.execute(
                "INSERT INTO images (grid_id, name, kind, readable) VALUES (?, ?, ?, ?)",
                (grid_id, body.name, body.kind, int(body.readable)),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(
                409, detail={"error": "image_exists", "name": body.name}
            )
        image_id = cur.lastrowid
        for label, weight in body.weights.items():
            conn.execute(
                "INSERT INTO image_weights (image_id, exposure_id, weight)"
                " VALUES (?, ?, ?)",
                (image_id, found[label], weight),
            )
        return _image_out(conn, _get_image(conn, image_id))


@app.get("/grids/{grid_id}/images", response_model=ImagesOut)
def list_images(grid_id: int) -> ImagesOut:
    with db_session() as conn:
        _get_grid(conn, grid_id)
        rows = conn.execute(
            "SELECT * FROM images WHERE grid_id = ? ORDER BY id", (grid_id,)
        ).fetchall()
        return ImagesOut(
            grid_id=grid_id, images=[_image_out(conn, r) for r in rows]
        )


@app.get("/images/{image_id}", response_model=ImageOut)
def get_image(image_id: int) -> ImageOut:
    with db_session() as conn:
        return _image_out(conn, _get_image(conn, image_id))


@app.patch("/images/{image_id}", response_model=ImageOut)
def update_readability(image_id: int, body: ReadabilityUpdate) -> ImageOut:
    """更新可读状态(上线 / 下线)。"""
    with db_session() as conn:
        _get_image(conn, image_id)
        conn.execute(
            "UPDATE images SET readable = ? WHERE id = ?",
            (int(body.readable), image_id),
        )
        return _image_out(conn, _get_image(conn, image_id))


# -------------------------------------------------------------------- 试算


@app.post("/grids/{grid_id}/reconstructions", status_code=201, response_model=PlanOut)
def reconstruct(grid_id: int, body: ReconstructionRequest) -> PlanOut:
    """指定旧图与要剔除的曝光,从本网格可读图中精确试算取图方案。

    目标向量:旧图权重中坏曝光置零;网格内其余曝光(额外曝光)目标为 0。
    候选图:本网格全部可读图(含旧图自身,若仍可读)。系数为精确分数,
    允许负值(减图)。无可行组合时返回 422 no_solution。
    """
    with db_session() as conn:
        _get_grid(conn, grid_id)
        old = conn.execute(
            "SELECT * FROM images WHERE id = ?", (body.old_image_id,)
        ).fetchone()
        if old is None or old["grid_id"] != grid_id:
            raise HTTPException(
                404,
                detail={
                    "error": "old_image_not_in_grid",
                    "old_image_id": body.old_image_id,
                    "grid_id": grid_id,
                },
            )

        bad_labels = list(dict.fromkeys(body.bad_exposures))
        bad_ids: set[int] = set()
        if bad_labels:
            marks = ", ".join("?" for _ in bad_labels)
            rows = conn.execute(
                f"SELECT id, label FROM exposures WHERE grid_id = ? AND label IN ({marks})",
                (grid_id, *bad_labels),
            ).fetchall()
            found = {r["label"]: r["id"] for r in rows}
            missing = [label for label in bad_labels if label not in found]
            if missing:
                raise HTTPException(
                    422, detail={"error": "unknown_exposures", "labels": missing}
                )
            bad_ids = set(found.values())

        exposures = conn.execute(
            "SELECT id FROM exposures WHERE grid_id = ? ORDER BY id", (grid_id,)
        ).fetchall()
        index = {r["id"]: i for i, r in enumerate(exposures)}

        # 目标向量:旧图权重,坏曝光置零
        target = [0] * len(exposures)
        for w in conn.execute(
            "SELECT exposure_id, weight FROM image_weights WHERE image_id = ?",
            (old["id"],),
        ).fetchall():
            if w["exposure_id"] not in bad_ids:
                target[index[w["exposure_id"]]] = w["weight"]

        # 候选图:本网格全部可读图
        candidates = conn.execute(
            "SELECT * FROM images WHERE grid_id = ? AND readable = 1 ORDER BY id",
            (grid_id,),
        ).fetchall()
        columns: list[list[int]] = []
        for cand in candidates:
            col = [0] * len(exposures)
            for w in conn.execute(
                "SELECT exposure_id, weight FROM image_weights WHERE image_id = ?",
                (cand["id"],),
            ).fetchall():
                col[index[w["exposure_id"]]] = w["weight"]
            columns.append(col)

        solution = solve_combination(columns, target)
        if solution is None:
            raise HTTPException(
                422,
                detail={
                    "error": "no_solution",
                    "message": "无法重建:当前可读图无法在不引入坏曝光 / 额外曝光的前提下组合出旧图权重",
                },
            )

        used = [
            (candidates[j], solution[j], columns[j])
            for j in range(len(candidates))
            if solution[j] != 0
        ]

        # 自检:组合结果必须逐曝光等于目标(坏曝光与额外曝光均为 0)
        check = [Fraction(0)] * len(exposures)
        for _, coef, col in used:
            for i, w in enumerate(col):
                if w:
                    check[i] += coef * w
        assert check == [Fraction(t) for t in target], "试算结果自检失败"

        cur = conn.execute(
            "INSERT INTO plans (grid_id, old_image_id, status, created_at)"
            " VALUES (?, ?, 'computed', ?)",
            (grid_id, old["id"], _now()),
        )
        plan_id = cur.lastrowid
        for exposure_id in bad_ids:
            conn.execute(
                "INSERT INTO plan_bad_exposures (plan_id, exposure_id) VALUES (?, ?)",
                (plan_id, exposure_id),
            )
        for cand, coef, _ in used:
            conn.execute(
                "INSERT INTO plan_terms (plan_id, image_id, num, den)"
                " VALUES (?, ?, ?, ?)",
                (plan_id, cand["id"], coef.numerator, coef.denominator),
            )
        return _plan_out(conn, plan_id)


# -------------------------------------------------------------------- 方案


@app.get("/plans/{plan_id}", response_model=PlanOut)
def get_plan(plan_id: int) -> PlanOut:
    with db_session() as conn:
        return _plan_out(conn, plan_id)


@app.post("/plans/{plan_id}/issue", response_model=PlanOut)
def issue_plan(plan_id: int) -> PlanOut:
    """签发试算方案:复核全部用图仍可读。

    任一用图已下线 → 409 stale_plan(退回重算);无关图下线不影响签发。
    """
    with db_session() as conn:
        plan = conn.execute(
            "SELECT * FROM plans WHERE id = ?", (plan_id,)
        ).fetchone()
        if plan is None:
            raise HTTPException(
                404, detail={"error": "plan_not_found", "plan_id": plan_id}
            )
        if plan["status"] == "issued":
            return _plan_out(conn, plan_id)
        used = conn.execute(
            """
            SELECT i.id AS id, i.name AS name, i.readable AS readable
            FROM plan_terms pt JOIN images i ON i.id = pt.image_id
            WHERE pt.plan_id = ? ORDER BY i.id
            """,
            (plan_id,),
        ).fetchall()
        offline = [r for r in used if not r["readable"]]
        if offline:
            raise HTTPException(
                409,
                detail={
                    "error": "stale_plan",
                    "message": "方案用图已下线,退回重算",
                    "offline_images": [
                        {"image_id": r["id"], "name": r["name"]} for r in offline
                    ],
                },
            )
        conn.execute(
            "UPDATE plans SET status = 'issued', issued_at = ? WHERE id = ?",
            (_now(), plan_id),
        )
        return _plan_out(conn, plan_id)


# ------------------------------------------------------- 噪声方差标定与协方差


@app.post(
    "/grids/{grid_id}/calibrations",
    status_code=201,
    response_model=CalibrationOut,
    responses={200: {"model": CalibrationOut, "description": "整批无变化,沿用上版"}},
)
def calibrate_noise(
    grid_id: int, body: CalibrationCreate, response: Response
) -> CalibrationOut:
    """为网格内已登记曝光批量补录 / 更正噪声方差。

    方差以非负十进制字符串提交,整批原子生效:任一项非法则整批被拒
    (422),不落任何改动。仅新增或数值有变化的方差进入新版本;
    若整批没有变化,版本号不变,沿用上版(entries 为空)。
    """
    with db_session() as conn:
        _get_grid(conn, grid_id)
        labels = [e.exposure for e in body.entries]
        marks = ", ".join("?" for _ in labels)
        rows = conn.execute(
            f"SELECT id, label FROM exposures WHERE grid_id = ? AND label IN ({marks})",
            (grid_id, *labels),
        ).fetchall()
        found = {r["label"]: r["id"] for r in rows}
        missing = [label for label in labels if label not in found]
        if missing:
            raise HTTPException(
                422, detail={"error": "unknown_exposures", "labels": missing}
            )
        entries = {
            found[e.exposure]: parse_decimal(e.variance) for e in body.entries
        }
        previous, version, changed = apply_calibration(
            conn, grid_id, entries, _now()
        )
        if not changed:
            # 整批没有任何新增 / 变化:不新建版本,沿用上版
            response.status_code = 200
        label_by_id = _label_map(conn, grid_id)
        ordered = sorted(changed.items(), key=lambda x: label_by_id[x[0]])
        return CalibrationOut(
            grid_id=grid_id,
            version=version,
            previous_version=previous,
            entries=[
                CalibrationEntryOut(
                    exposure=label_by_id[eid],
                    variance=format_decimal(entries[eid]),
                    previous_variance=(None if prev is None else format_decimal(prev)),
                )
                for eid, prev in ordered
            ],
        )


@app.get(
    "/grids/{grid_id}/calibrations",
    response_model=CalibrationVersionsOut,
)
def list_calibration_versions(grid_id: int) -> CalibrationVersionsOut:
    """列该网格的全部标定版本(版本号严格递增,仅变化时新增)。"""
    with db_session() as conn:
        _get_grid(conn, grid_id)
        rows = conn.execute(
            "SELECT version, created_at FROM noise_calibrations"
            " WHERE grid_id = ? ORDER BY version",
            (grid_id,),
        ).fetchall()
        return CalibrationVersionsOut(
            grid_id=grid_id,
            versions=[
                CalibrationVersionOut(
                    grid_id=grid_id, version=r["version"], created_at=r["created_at"]
                )
                for r in rows
            ],
        )


@app.get(
    "/grids/{grid_id}/calibrations/{version}",
    response_model=CalibrationViewOut,
)
def get_calibration(grid_id: int, version: int) -> CalibrationViewOut:
    """查某版本生效的完整方差表(按该版本及更早版本的最新记录汇总)。"""
    with db_session() as conn:
        _get_grid(conn, grid_id)
        if version > 0:
            known = conn.execute(
                "SELECT 1 FROM noise_calibrations WHERE grid_id = ? AND version = ?",
                (grid_id, version),
            ).fetchone()
            if known is None:
                raise HTTPException(
                    404,
                    detail={
                        "error": "calibration_version_not_found",
                        "grid_id": grid_id,
                        "version": version,
                    },
                )
        values = load_effective_variances(conn, grid_id, version)
        label_by_id = _label_map(conn, grid_id)
        return CalibrationViewOut(
            grid_id=grid_id,
            version=version,
            variances=[
                VarianceViewOut(exposure=label_by_id[eid], variance=format_decimal(v))
                for eid, v in sorted(values.items(), key=lambda x: label_by_id[x[0]])
            ],
        )


@app.post(
    "/grids/{grid_id}/covariances",
    response_model=CovarianceOut,
)
def query_covariances(grid_id: int, body: CovarianceRequest) -> CovarianceOut:
    """一次批量查询多项差图协方差(精确十进制)。

    每项由两张差图组成,差图取"前图减后图";两张差图相同时即查该差图的
    方差。各曝光噪声独立,协方差 = Σ 两差图净权重之积 × 方差,只计入两侧
    净权重都非零的曝光。缺方差只把受影响项标为未知并列出缺项,其余项照常
    返回精确值。默认用当前标定并返回版本号;可用 version 按历史版本续查。
    """
    with db_session() as conn:
        _get_grid(conn, grid_id)

        version = current_version(conn, grid_id)
        if body.version is not None and body.version != version:
            # 版本 0 表示尚未标定的基线,始终可查;其余必须真实存在
            if body.version > 0:
                exists = conn.execute(
                    "SELECT 1 FROM noise_calibrations WHERE grid_id = ? AND version = ?",
                    (grid_id, body.version),
                ).fetchone()
                if exists is None:
                    raise HTTPException(
                        422,
                        detail={
                            "error": "unknown_calibration_version",
                            "grid_id": grid_id,
                            "version": body.version,
                            "current_version": version,
                        },
                    )
            version = body.version
        variances = load_effective_variances(conn, grid_id, version)
        label_by_id = _label_map(conn, grid_id)

        # 校验并缓存本网格内各图权重;差图按 (前,后) 去重后构造
        image_cache: dict[int, dict[int, int]] = {}

        def weights_of(image_id: int) -> dict[int, int]:
            if image_id not in image_cache:
                row = conn.execute(
                    "SELECT grid_id FROM images WHERE id = ?", (image_id,)
                ).fetchone()
                if row is None or row["grid_id"] != grid_id:
                    raise HTTPException(
                        404,
                        detail={
                            "error": "image_not_in_grid",
                            "image_id": image_id,
                            "grid_id": grid_id,
                        },
                    )
                image_cache[image_id] = _image_weights(conn, image_id)
            return image_cache[image_id]

        diff_cache: dict[tuple[int, int], object] = {}

        def diff_of(ref) -> object:
            key = ref.key
            if key not in diff_cache:
                diff_cache[key] = build_difference_image(
                    weights_of(ref.front_image_id),
                    weights_of(ref.back_image_id),
                )
            return diff_cache[key]

        items: list[CovarianceItemOut] = []
        missing_map: dict[int, list[int]] = {}
        unknown: list[int] = []
        for index, item in enumerate(body.items):
            first, second = item.resolved()
            first_diff, second_diff = diff_of(first), diff_of(second)
            result = covariance(first_diff, second_diff, variances)
            if not result.known:
                unknown.append(index)
                for eid in result.missing:
                    missing_map.setdefault(eid, []).append(index)
            items.append(
                CovarianceItemOut(
                    index=index,
                    first=DifferenceImageRefOut(
                        front_image_id=first.front_image_id,
                        back_image_id=first.back_image_id,
                    ),
                    second=DifferenceImageRefOut(
                        front_image_id=second.front_image_id,
                        back_image_id=second.back_image_id,
                    ),
                    kind=(
                        "variance"
                        if first_diff.net_weights == second_diff.net_weights
                        else "covariance"
                    ),
                    value=(
                        None if result.value is None else exact_decimal(result.value)
                    ),
                    known=result.known,
                    contributing_exposures=(
                        None
                        if result.contributing is None
                        else [label_by_id[eid] for eid in result.contributing]
                    ),
                )
            )
        return CovarianceOut(
            grid_id=grid_id,
            version=version,
            items=items,
            unknown_items=unknown,
            missing_variances=[
                MissingVarianceOut(
                    exposure=label_by_id[eid],
                    needed_for=sorted(set(items_idx)),
                )
                for eid, items_idx in sorted(
                    missing_map.items(), key=lambda x: label_by_id[x[0]]
                )
            ],
        )