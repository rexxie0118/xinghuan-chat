"""Backfill KB chunk vectors with the configured embedding model.

Production usage:
    python -m kb.backfill_embeddings --all

The command is resumable: only chunks without the target model/dimension are
embedded. PostgreSQL's 256-dimensional column is migrated by the database owner
once; old mock vectors are cleared because they have no semantic value.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from .config import load_config
from .db import connect
from .providers import build_provider
from .vectors import KIND_CHUNK, put_vectors


def _owner_dsn(path: Path) -> str:
    """Read an owner URL from env or a 0600 deployment file without logging it."""
    value = os.getenv("XINGHUAN_DB_OWNER_URL", "").strip()
    if not value:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise RuntimeError(f"无法读取 owner DSN 文件：{path}（{exc.__class__.__name__}）") from exc
        value = os.getenv("XINGHUAN_DB_OWNER_URL", "").strip()
        for line in text.splitlines():
            name, sep, candidate = line.strip().partition("=")
            if name == "XINGHUAN_DB_OWNER_URL" and sep:
                value = candidate.strip().strip("'\"")
                break
    if not value:
        raise RuntimeError("XINGHUAN_DB_OWNER_URL 未设置")
    return value


def _pg_vector_definition(owner_conn: Any) -> str:
    row = owner_conn.execute(
        "SELECT format_type(a.atttypid, a.atttypmod) AS definition "
        "FROM pg_attribute a WHERE a.attrelid='vectors'::regclass "
        "AND a.attname='vec' AND NOT a.attisdropped"
    ).fetchone()
    if row is None:
        raise RuntimeError("PostgreSQL vectors 表缺少 vec 列")
    return str(row[0] if not hasattr(row, "keys") else row["definition"])


def migrate_postgres_owner(owner_conn: Any, *, target_dim: int, model: str) -> dict[str, Any]:
    """Clear old vectors and resize the pgvector column; owner DDL only."""
    current = _pg_vector_definition(owner_conn)
    result = {
        "previous_type": current,
        "migrated": False,
        "cleared": True,
    }
    if current == f"vector({target_dim})":
        result["cleared"] = False
        return result
    owner_conn.execute("DROP INDEX IF EXISTS idx_vectors_vec_hnsw")
    owner_conn.execute("DELETE FROM vectors")
    owner_conn.execute(
        f"ALTER TABLE vectors ALTER COLUMN vec TYPE vector({target_dim})"
    )
    owner_conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_vectors_vec_hnsw "
        "ON vectors USING hnsw (vec vector_cosine_ops)"
    )
    result["migrated"] = True
    return result


def _load_runtime_env() -> None:
    """Reuse the deployed launchd environment without exposing any values."""
    try:
        from webchat.evals_v2 import apply_launchd_runtime_env
    except ImportError:
        return
    apply_launchd_runtime_env()


def _pg_kb_ids(app_dsn: str, owner_dsn: str) -> list[str]:
    import psycopg

    with psycopg.connect(owner_dsn) as conn:
        rows = conn.execute(
            "SELECT DISTINCT kb_id FROM chunks WHERE kb_id <> '' ORDER BY kb_id"
        ).fetchall()
    return [str(row[0]) for row in rows]


def _missing_batch(
    conn: Any,
    *,
    model: str,
    dim: int,
    after_id: str | None,
    batch_size: int,
) -> list[Any]:
    params: list[Any] = [model, dim]
    keyset = ""
    if after_id is not None:
        keyset = " AND c.id > ?"
        params.append(after_id)
    params.append(batch_size)
    return conn.execute(
        "SELECT c.id, d.title, c.text "
        "FROM chunks c JOIN documents d ON d.id=c.doc_id "
        "LEFT JOIN vectors v ON v.owner_kind='chunk' AND v.owner_id=c.id "
        "AND v.model=? AND v.dim=? "
        "WHERE v.owner_id IS NULL" + keyset +
        " ORDER BY c.id LIMIT ?",
        params,
    ).fetchall()


def _total_chunks(conn: Any) -> int:
    row = conn.execute("SELECT COUNT(*) AS c FROM chunks").fetchone()
    return int(row["c"] if isinstance(row, dict) else row[0])


def _upsert_meta(conn: Any, provider: Any) -> None:
    from .db import meta_set

    meta_set(conn, "embedding_model", provider.embedding_model)
    meta_set(conn, "embedding_dim", str(provider.dim or ""))
    meta_set(conn, "provider_kind", provider.kind)


def _embed_rows(provider: Any, rows: Sequence[Any]) -> np.ndarray:
    titles = [str(row["title"] or "") for row in rows]
    texts = [str(row["text"] or "") for row in rows]
    return provider.embedder.embed([f"{title}\n{text}" for title, text in zip(titles, texts)])


def backfill_all(
    config_path: str | None,
    *,
    provider: str | None,
    db_path: str | None,
    batch_size: int,
    limit: int,
) -> dict[str, Any]:
    """Backfill all KB scopes reachable by the configured PostgreSQL app role."""
    cfg = load_config(config_path, provider=provider, db_path=db_path)
    built = build_provider(cfg)
    if built.embedding_model == "mock-hash-256":
        raise RuntimeError("回填拒绝使用 mock 模型：请切换 embedding_kind=local-fastembed")
    if int(built.dim or 0) <= 0:
        raise RuntimeError("embedding 模型未声明维度")
    target_dim = int(built.dim)
    app_dsn = os.getenv("WEBCHAT_KB_DB_URL") or os.getenv("WEBCHAT_DB_URL") or ""
    owner_file = Path(
        os.getenv("XINGHUAN_DB_OWNER_DSN_FILE", "~/.config/xinghuan/pg-a1.dsn")
    ).expanduser()
    owner_dsn = _owner_dsn(owner_file) if app_dsn else ""
    if app_dsn:
        owner_migration = _migrate_pg(owner_dsn, target_dim)
        kb_ids = _pg_kb_ids(app_dsn, owner_dsn)
    else:
        owner_migration = None
        kb_ids = ["default"]
        sqlite_path = cfg.get("db_path")
        if not sqlite_path or not Path(str(sqlite_path)).exists():
            raise RuntimeError(f"SQLite KB 不存在：{sqlite_path}")

    started = time.monotonic()
    by_kb: dict[str, dict[str, int]] = {}
    backfilled = 0
    batches = 0
    for kb_id in kb_ids:
        conn = connect(
            str(cfg.get("db_path") or "data/kb.sqlite3"), kb_id=kb_id, dsn=app_dsn or None
        )
        before = _missing_count(conn, model=built.embedding_model, dim=target_dim)
        total = _total_chunks(conn)
        processed = 0
        after_id: str | None = None
        try:
            conn.execute(
                "DELETE FROM vectors WHERE owner_kind=? AND (model<>? OR dim<>?)",
                (KIND_CHUNK, built.embedding_model, target_dim),
            )
            while True:
                rows = _missing_batch(
                    conn,
                    model=built.embedding_model,
                    dim=target_dim,
                    after_id=after_id,
                    batch_size=batch_size,
                )
                if not rows:
                    break
                matrix = _embed_rows(built, rows)
                put_vectors(
                    conn,
                    KIND_CHUNK,
                    built.embedding_model,
                    [str(row["id"]) for row in rows],
                    matrix,
                )
                after_id = str(rows[-1]["id"])
                processed += len(rows)
                batches += 1
                backfilled += len(rows)
                elapsed = time.monotonic() - started
                print(
                    f"[backfill] kb={kb_id} {processed}/{total} "
                    f"batch={batches} elapsed={elapsed:.1f}s",
                    file=sys.stderr,
                    flush=True,
                )
                if limit and backfilled >= limit:
                    break
            _upsert_meta(conn, built)
            after = _missing_count(conn, model=built.embedding_model, dim=target_dim)
            by_kb[kb_id] = {
                "chunks": total,
                "backfilled": processed,
                "missing_before": before,
                "missing_after": after,
            }
        finally:
            conn.close()
        if limit and backfilled >= limit:
            break

    return {
        "model": built.embedding_model,
        "dim": target_dim,
        "batch_size": batch_size,
        "kb_count": len(by_kb),
        "chunk_count": sum(row["chunks"] for row in by_kb.values()),
        "target_vector_count": sum(
            row["chunks"] - row["missing_after"] for row in by_kb.values()
        ),
        "backfilled": backfilled,
        "batches": batches,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "postgres_migration": owner_migration,
        "by_kb": dict(sorted(by_kb.items())),
    }


def _migrate_pg(owner_dsn: str, target_dim: int) -> dict[str, Any]:
    import psycopg

    with psycopg.connect(owner_dsn) as conn:
        result = migrate_postgres_owner(conn, target_dim=target_dim, model="unused")
        conn.commit()
    return result


def _missing_count(conn: Any, *, model: str, dim: int) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM chunks c LEFT JOIN vectors v "
        "ON v.owner_kind='chunk' AND v.owner_id=c.id AND v.model=? AND v.dim=? "
        "WHERE v.owner_id IS NULL",
        (model, dim),
    ).fetchone()
    return int(row["c"] if isinstance(row, dict) else row[0])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all", action="store_true", required=True)
    parser.add_argument("--config")
    parser.add_argument("--provider")
    parser.add_argument("--db")
    parser.add_argument("--batch-size", type=int, default=32)
    parser.add_argument("--limit", type=int, default=0, help="test hook; embed at most N chunks")
    args = parser.parse_args(argv)
    _load_runtime_env()
    config_path = args.config or os.getenv("WEBCHAT_KB_CONFIG")
    if not config_path and Path("webchat/kb.config.local.json").exists():
        config_path = "webchat/kb.config.local.json"
    result = backfill_all(
        config_path,
        provider=args.provider,
        db_path=args.db,
        batch_size=max(1, args.batch_size),
        limit=max(0, args.limit),
    )
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
