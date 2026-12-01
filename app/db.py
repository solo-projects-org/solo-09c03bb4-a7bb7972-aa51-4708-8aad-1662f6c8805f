"""SQLite 存取层:连接管理与建表。"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS grids (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS exposures (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    grid_id INTEGER NOT NULL REFERENCES grids (id),
    label   TEXT NOT NULL,
    UNIQUE (grid_id, label)
);

CREATE TABLE IF NOT EXISTS images (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    grid_id  INTEGER NOT NULL REFERENCES grids (id),
    name     TEXT NOT NULL,
    kind     TEXT NOT NULL CHECK (kind IN ('original', 'stack')),
    readable INTEGER NOT NULL DEFAULT 1,
    UNIQUE (grid_id, name)
);

CREATE TABLE IF NOT EXISTS image_weights (
    image_id    INTEGER NOT NULL REFERENCES images (id) ON DELETE CASCADE,
    exposure_id INTEGER NOT NULL REFERENCES exposures (id),
    weight      INTEGER NOT NULL CHECK (weight != 0),
    PRIMARY KEY (image_id, exposure_id)
);

CREATE TABLE IF NOT EXISTS plans (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    grid_id      INTEGER NOT NULL REFERENCES grids (id),
    old_image_id INTEGER NOT NULL REFERENCES images (id),
    status       TEXT NOT NULL DEFAULT 'computed' CHECK (status IN ('computed', 'issued')),
    created_at   TEXT NOT NULL,
    issued_at    TEXT
);

CREATE TABLE IF NOT EXISTS plan_bad_exposures (
    plan_id     INTEGER NOT NULL REFERENCES plans (id) ON DELETE CASCADE,
    exposure_id INTEGER NOT NULL REFERENCES exposures (id),
    PRIMARY KEY (plan_id, exposure_id)
);

CREATE TABLE IF NOT EXISTS plan_terms (
    plan_id  INTEGER NOT NULL REFERENCES plans (id) ON DELETE CASCADE,
    image_id INTEGER NOT NULL REFERENCES images (id),
    num      INTEGER NOT NULL,
    den      INTEGER NOT NULL CHECK (den > 0),
    PRIMARY KEY (plan_id, image_id)
);

-- 噪声标定版本:每个网格独立编号,从 1 开始;仅当方差有新增或变化时才建新版本。
CREATE TABLE IF NOT EXISTS noise_calibrations (
    grid_id    INTEGER NOT NULL REFERENCES grids (id),
    version    INTEGER NOT NULL CHECK (version > 0),
    created_at TEXT NOT NULL,
    PRIMARY KEY (grid_id, version)
);

-- 方差增量档案:每个版本只记录该次新增 / 变化的曝光方差(不存全量快照)。
-- 某版本下某曝光的有效方差 = version <= 该版本的最新一条记录。
CREATE TABLE IF NOT EXISTS noise_calibration_entries (
    grid_id     INTEGER NOT NULL REFERENCES grids (id),
    version     INTEGER NOT NULL CHECK (version > 0),
    exposure_id INTEGER NOT NULL REFERENCES exposures (id),
    variance    TEXT NOT NULL,
    PRIMARY KEY (grid_id, version, exposure_id),
    FOREIGN KEY (grid_id, version)
        REFERENCES noise_calibrations (grid_id, version) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_noise_entries_latest
    ON noise_calibration_entries (grid_id, exposure_id, version);
"""


def database_path() -> str:
    return os.environ.get("DATABASE_PATH", "app.db")


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(database_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def db_session() -> Iterator[sqlite3.Connection]:
    """事务性会话:正常退出提交,异常回滚,始终关闭连接。"""
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    path = database_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with db_session() as conn:
        conn.executescript(SCHEMA)
