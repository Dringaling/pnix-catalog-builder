from pathlib import Path
import hashlib
import shutil
import sqlite3
import tomllib

ROOT_DIR = Path(__file__).resolve().parent.parent
VOID_SRCPKGS = ROOT_DIR / "void-packages" / "srcpkgs"
CONFIG_DIR = ROOT_DIR / "config"
BUILD_DIR = ROOT_DIR / "build"
CACHE_DIR = ROOT_DIR / "cache"
DIST_DIR = ROOT_DIR / "dist"

DB_01_RAW = BUILD_DIR / "01_raw.db"
DB_02_CLASSIFIED = BUILD_DIR / "02_classified.db"
DB_03_AUTO_TAGGED = BUILD_DIR / "03_auto_tagged.db"
DB_04_AI_TAGGED = BUILD_DIR / "04_ai_tagged.db"


def connect_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def clone_db(src: Path, dst: Path) -> sqlite3.Connection:
    if not src.exists():
        raise FileNotFoundError(f"Thiếu file DB đầu vào: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return connect_db(dst)


def init_raw_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        DROP TABLE IF EXISTS packages;
        CREATE TABLE packages (
            pkg                   TEXT PRIMARY KEY,
            base_pkg              TEXT NOT NULL,
            is_subpkg             INTEGER NOT NULL,
            short_desc            TEXT NOT NULL DEFAULT '',
            homepage              TEXT NOT NULL DEFAULT '',
            build_style           TEXT NOT NULL DEFAULT '',
            depends               TEXT NOT NULL DEFAULT '',
            makedepends           TEXT NOT NULL DEFAULT '',
            depends_ref_count     INTEGER NOT NULL DEFAULT 0,
            makedepends_ref_count INTEGER NOT NULL DEFAULT 0,
            sibling_dep_by        TEXT NOT NULL DEFAULT '',
            desc_hash             TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX idx_packages_base ON packages(base_pkg);
        """
    )


def load_toml(filename: str) -> dict:
    path = CONFIG_DIR / filename
    with path.open("rb") as f:
        return tomllib.load(f)


def hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
