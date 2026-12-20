from dataclasses import dataclass
from pathlib import Path
import hashlib
import shutil
import sqlite3
import tomllib

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT_DIR / "config"
INPUT_DIR = ROOT_DIR / "input"
VOID_SRCPKGS = INPUT_DIR / "void" / "void-packages" / "srcpkgs"
BUILD_DIR = ROOT_DIR / "build"
CACHE_DIR = ROOT_DIR / "cache"
DIST_DIR = ROOT_DIR / "dist"

DEFAULT_DISTRO = "void"
DEFAULT_CATALOG = "void-official"

SEARX_CACHE_FILE = CACHE_DIR / "searx_cache.jsonl"


@dataclass(frozen=True)
class CatalogPaths:
    distro: str
    catalog: str
    input_tsv: Path
    build_dir: Path
    db_01_raw: Path
    db_02_classified: Path
    db_03_auto_tagged: Path
    db_04_ai_tagged: Path
    config_dir: Path
    rules_toml: Path
    taxonomy_toml: Path
    ai_cache_file: Path
    searx_cache_file: Path
    dist_tsv: Path


def resolve_catalog_paths(
    distro: str = DEFAULT_DISTRO,
    catalog: str = DEFAULT_CATALOG,
) -> CatalogPaths:
    build_dir = BUILD_DIR / distro / catalog
    config_dir = CONFIG_DIR / distro
    return CatalogPaths(
        distro=distro,
        catalog=catalog,
        input_tsv=INPUT_DIR / distro / f"{catalog}.tsv",
        build_dir=build_dir,
        db_01_raw=build_dir / "01_raw.db",
        db_02_classified=build_dir / "02_classified.db",
        db_03_auto_tagged=build_dir / "03_auto_tagged.db",
        db_04_ai_tagged=build_dir / "04_ai_tagged.db",
        config_dir=config_dir,
        rules_toml=config_dir / "rules.toml",
        taxonomy_toml=CONFIG_DIR / "taxonomy.toml",
        ai_cache_file=CACHE_DIR / distro / f"ai_tags.{catalog}.jsonl",
        searx_cache_file=SEARX_CACHE_FILE,
        dist_tsv=DIST_DIR / distro / f"{catalog}.tsv",
    )


PROFILES_CATALOG_DIR = ROOT_DIR.parent / "pnix-profiles" / "catalog"
DEFAULT_LANG = "vi"
OVERLAY_SEARX_CACHE_FILE = CACHE_DIR / "overlay_desc_searx.jsonl"


@dataclass(frozen=True)
class OverlayPaths:
    distro: str
    lang: str
    config_toml: Path
    profiles_dir: Path
    override_file: Path
    db_file: Path
    cache_file: Path
    searx_cache_file: Path
    dist_file: Path


def resolve_overlay_paths(distro: str = DEFAULT_DISTRO, lang: str = DEFAULT_LANG) -> OverlayPaths:
    name = f"{distro}-desc-override.tsv"
    profiles_dir = PROFILES_CATALOG_DIR / distro
    return OverlayPaths(
        distro=distro,
        lang=lang,
        config_toml=CONFIG_DIR / "overlay_desc" / f"{lang}.toml",
        profiles_dir=profiles_dir,
        override_file=profiles_dir / "lang" / lang / name,
        db_file=BUILD_DIR / distro / lang / "06_overlay_desc.db",
        cache_file=CACHE_DIR / distro / lang / "overlay_desc.jsonl",
        searx_cache_file=OVERLAY_SEARX_CACHE_FILE,
        dist_file=DIST_DIR / distro / lang / name,
    )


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
            pkg                   TEXT NOT NULL,
            repo_id               TEXT NOT NULL DEFAULT 'void',
            repo_url              TEXT NOT NULL DEFAULT '',
            base_pkg              TEXT NOT NULL,
            is_subpkg             INTEGER NOT NULL,
            short_desc            TEXT NOT NULL DEFAULT '',
            long_desc             TEXT NOT NULL DEFAULT '',
            homepage              TEXT NOT NULL DEFAULT '',
            build_style           TEXT NOT NULL DEFAULT '',
            depends               TEXT NOT NULL DEFAULT '',
            makedepends           TEXT NOT NULL DEFAULT '',
            depends_ref_count     INTEGER NOT NULL DEFAULT 0,
            makedepends_ref_count INTEGER NOT NULL DEFAULT 0,
            sibling_dep_by        TEXT NOT NULL DEFAULT '',
            desc_hash             TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (pkg, repo_id)
        );
        CREATE INDEX idx_packages_base ON packages(base_pkg);
        """
    )


def load_toml(path_or_name: str | Path) -> dict:
    path = Path(path_or_name)
    if not path.is_absolute():
        path = CONFIG_DIR / path
    with path.open("rb") as f:
        return tomllib.load(f)


def hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
