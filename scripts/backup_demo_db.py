"""Бэкап демо-БД (этап 2): sqlite3 backup API + файл-паспорт с sha256.

Запуск (там, где лежит БД — локально или на проде внутри контейнера):
    python scripts/backup_demo_db.py <файл-бэкапа.db> [--db <путь-к-БД>] [--passport <паспорт.json>]

Паспорт (JSON рядом с бэкапом) хранит sha256 файла бэкапа и sha256-отпечаток
DEMO_VISITOR_SECRET — сам секрет НЕ пишется. Отпечаток нужен восстановителю,
чтобы проверить: если секрет не тот, visitor_id (и демо-лимиты) не воспроизведутся.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.store import default_db_path  # noqa: E402

_RESTORE_HINT = (
    "Восстановление: python scripts/restore_demo_db.py <файл-бэкапа> "
    "--db <путь-к-целевой-БД> --passport <паспорт.json>\n"
    "Перед восстановлением остановите приложение (иначе файлы WAL разъедутся с копией).\n"
    "Проверьте, что sha256(DEMO_VISITOR_SECRET) совпадает с "
    "passport['visitor_secret_fingerprint']; иначе visitor_id посетителей не сойдутся."
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def secret_fingerprint() -> str:
    """sha256-отпечаток DEMO_VISITOR_SECRET (значение секрета не раскрывается)."""
    secret = os.getenv("DEMO_VISITOR_SECRET", "")
    if not secret:
        return (
            "NOT_SET: секрет не задан (временный секрет процесса) — "
            "visitor_id при восстановлении не воспроизведутся"
        )
    return "sha256:" + hashlib.sha256(secret.encode("utf-8")).hexdigest()


def backup_db(db_path: Path, target: Path, passport_path: Path | None = None) -> dict:
    """Копирует БД через backup API и пишет файл-паспорт (всегда). Возвращает паспорт.

    passport_path=None → паспорт пишется рядом с бэкапом: target.passport.json —
    именно это место по умолчанию ждёт restore_demo_db.py.

    Отказывает при отсутствии исходной БД: пустой файл с «валидным»
    паспортом — ловушка для восстановителя.
    """
    if not db_path.exists():
        raise ValueError(f"Исходная БД не найдена: {db_path} — бэкап не создавался.")
    target.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(str(db_path))
    destination = sqlite3.connect(str(target))
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()

    check = sqlite3.connect(str(target))
    user_version = check.execute("PRAGMA user_version").fetchone()[0]
    check.close()

    passport = {
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_db": str(db_path),
        "backup_file": str(target),
        "sha256": sha256_file(target),
        "size_bytes": target.stat().st_size,
        "user_version": user_version,
        "visitor_secret_fingerprint": secret_fingerprint(),
    }
    passport_file = passport_path or target.with_suffix(".passport.json")
    passport_file.write_text(
        json.dumps(passport, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return passport


def main() -> int:
    parser = argparse.ArgumentParser(description="Бэкап демо-БД + паспорт sha256.")
    parser.add_argument("target", help="путь к файлу бэкапа (.db)")
    parser.add_argument("--db", default="", help="путь к исходной БД (по умолчанию DB_PATH/storage/db/app.db)")
    parser.add_argument("--passport", default="", help="путь паспорта (по умолчанию рядом с бэкапом)")
    args = parser.parse_args()

    db_path = Path(args.db) if args.db else default_db_path()
    if not db_path.exists():
        print(f"БД не найдена: {db_path}")
        return 1
    passport = backup_db(db_path, Path(args.target), Path(args.passport) if args.passport else None)
    print(json.dumps(passport, ensure_ascii=False, indent=2))
    print(_RESTORE_HINT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
