"""Восстановление демо-БД из бэкапа (этап 2): проверка sha256, схема, круговая HMAC.

Запуск:
    python scripts/restore_demo_db.py <файл-бэкапа.db> --db <путь-к-целевой-БД> --passport <паспорт.json> [--force]

ОБЯЗАТЕЛЬНО остановите приложение до восстановления: SQLite держит файл открытым,
записи в осиротевший inode теряются, а оставшийся WAL может «налезть» на новую БД.
Скрипт сам отказывается работать, если у целевой БД есть живые файлы -wal/-shm
(--force снимает отказ и удаляет их до os.replace, осознанное решение оператора).

Шаги: сверка sha256 с паспортом (паспорт обязателен; backup пишет его всегда) ->
копия бэкапа на место целевой БД (атомарно, через временный файл) -> проверка
схемы (user_version, все таблицы) -> круговая проверка HMAC: 3 тестовых IP
прогоняются через visitor_id_for_ip и сверяются с независимым расчётом тем же
секретом. Секрет берётся из окружения (DEMO_VISITOR_SECRET) — перед
восстановлением задайте тот же, что был при бэкапе.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.store import EXPECTED_TABLES, USER_VERSION  # noqa: E402
from app.core.visitor import _normalize_ip, visitor_id_for_ip, visitor_secret  # noqa: E402

# IP для круговой проверки HMAC: IPv4, IPv6 /64 и IPv4-mapped.
_HMAC_TEST_IPS = ("203.0.113.7", "2001:db8:abcd:12::5", "::ffff:203.0.113.7")

# Обязательные поля паспорта: без них бэкап не считается проверяемым.
_REQUIRED_PASSPORT_KEYS = ("sha256", "visitor_secret_fingerprint")
_HEX = set("0123456789abcdef")

_STOP_APP_WARNING = (
    "ВНИМАНИЕ: остановите приложение до восстановления — SQLite держит файл "
    "открытым; записи в осиротевший inode теряются, оставшийся WAL может "
    "перезаписать новую БД."
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_passport(passport: dict) -> None:
    """Паспорт обязателен; sha256 — 64 hex; отпечаток секрета — в ожидаемом формате."""
    if not passport:
        raise ValueError(
            "Паспорт бэкапа не передан. Восстановление невозможно: сверка sha256 "
            "и отпечатка секрета обязательна (паспорт пишет scripts/backup_demo_db.py)."
        )
    missing = [key for key in _REQUIRED_PASSPORT_KEYS if not passport.get(key)]
    if missing:
        raise ValueError(f"В паспорте отсутствуют поля: {missing}")
    digest = passport["sha256"]
    if len(digest) != 64 or set(digest.lower()) - _HEX:
        raise ValueError("Поле sha256 в паспорте не проходит по формату (ожидалось 64 hex).")
    fingerprint = passport["visitor_secret_fingerprint"]
    if not (fingerprint.startswith("sha256:") or fingerprint.startswith("NOT_SET")):
        raise ValueError(
            "Поле visitor_secret_fingerprint в паспорте не узнано "
            "(ожидается 'sha256:…' или 'NOT_SET…')."
        )


def _target_sidecars(target_db: Path) -> tuple[Path, Path]:
    """Живые сателлиты WAL целевой БД (их наличие = приложение ещё работает)."""
    return (
        target_db.with_name(target_db.name + "-wal"),
        target_db.with_name(target_db.name + "-shm"),
    )


def verify_schema(conn: sqlite3.Connection) -> None:
    """user_version == 1 и все таблицы этапа 2 на месте."""
    user_version = conn.execute("PRAGMA user_version").fetchone()[0]
    if user_version != USER_VERSION:
        raise ValueError(f"user_version = {user_version}, ожидалось {USER_VERSION}")
    present = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    missing = set(EXPECTED_TABLES) - present
    if missing:
        raise ValueError(f"В бэкапе отсутствуют таблицы: {sorted(missing)}")


def hmac_round_check() -> list[str]:
    """visitor_id_for_ip для 3 IP совпадает с независимым HMAC тем же секретом."""
    secret = visitor_secret().encode("utf-8")
    ids = []
    for ip in _HMAC_TEST_IPS:
        expected = hmac.new(
            secret, _normalize_ip(ip).encode("utf-8"), hashlib.sha256
        ).hexdigest()[:32]
        actual = visitor_id_for_ip(ip)
        if actual != expected:
            raise ValueError(f"HMAC-проверка не сошлась для {ip}: {actual} != {expected}")
        ids.append(actual)
    return ids


def restore_db(backup_file: Path, target_db: Path, passport: dict, force: bool = False) -> dict:
    """Копирует проверенный бэкап на место целевой БД. Возвращает сводку проверки.

    Отказ:
    - без паспорта или с неполным паспортом;
    - при живых -wal/-shm у целевой БД (если не задано force);
    - если -wal/-shm появились ПОВТОРНО перед удалением (приложение
      перезапустилось за время стадинга; при force повторная проверка перед
      удалением не выполняется — осознанное решение оператора).
    После замены отдельно проверяется, что сателлиты не пересоздались.
    """
    _validate_passport(passport)
    digest = sha256_file(backup_file)
    if passport["sha256"].lower() != digest:
        raise ValueError(
            f"sha256 бэкапа не совпал с паспортом: {digest} != {passport['sha256']}"
        )

    wal_path, shm_path = _target_sidecars(target_db)
    if not force and (wal_path.exists() or shm_path.exists()):
        raise ValueError(
            "Восстановление отклонено: у целевой БД есть живые -wal/-shm "
            f"({wal_path.name}, {shm_path.name}) — приложение, вероятно, ещё работает. "
            "Остановите его и повторите; повторный запуск с --force удалит эти файлы "
            "(осознанное решение оператора: риск потери данных, не долившихся из WAL; "
            "под --force повторная проверка перед удалением не выполняется)"
        )

    target_db.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(target_db.parent)) as tmp_dir:
        staged = Path(tmp_dir) / "restored.db"
        shutil.copyfile(backup_file, staged)
        conn = sqlite3.connect(str(staged))
        try:
            verify_schema(conn)
        finally:
            conn.close()
        hmac_round_check()
        # Перепроверка непосредственно перед удалением: приложение могло
        # перезапуститься за время стадинга (окно в десятки секунд) —
        # удалять ЖИВЫЕ файлы нельзя (гвардия ревью H-1).
        if not force and (wal_path.exists() or shm_path.exists()):
            raise ValueError(
                "Восстановление отклонено вторично: -wal/-shm у целевой БД "
                "появились во время подготовки — приложение, вероятно, "
                "перезапустилось. Остановите его и повторите."
            )
        # Старые сателлиты WAL/Shm осиротели бы поверх новой БД — снять вместе с заменой.
        wal_path.unlink(missing_ok=True)
        shm_path.unlink(missing_ok=True)
        os.replace(staged, target_db)

    # Сателлиты пересозданы уже ПОСЛЕ замены: приложение продолжает работать
    # с БД — восстановление нужно повторить после его остановки.
    if wal_path.exists() or shm_path.exists():
        raise RuntimeError(
            "После замены БД появились новые -wal/-shm — приложение продолжает "
            "работать и пишет в БД. Остановите его и повторите восстановление."
        )

    return {
        "target_db": str(target_db),
        "sha256": digest,
        "user_version": USER_VERSION,
        "tables_ok": True,
        "hmac_check_ips": list(_HMAC_TEST_IPS),
        "visitor_id_fingerprint_note": "сверьте отпечаток секрета с паспортом бэкапа",
    }


def _load_passport(passport_file: Path) -> dict:
    """Читает паспорт: JSON-объект, иначе понятное сообщение вместо трейсбека."""
    if not passport_file.exists():
        raise ValueError(f"Файл паспорта не найден: {passport_file}")
    try:
        passport = json.loads(passport_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Паспорт не читается как JSON: {passport_file} ({exc})")
    if not isinstance(passport, dict):
        raise ValueError(f"Паспорт должен быть JSON-объектом (dict), получено: {type(passport).__name__}")
    return passport


def main() -> int:
    parser = argparse.ArgumentParser(description="Восстановление демо-БД с проверками.")
    parser.add_argument("backup", help="путь к файлу бэкапа (.db)")
    parser.add_argument("--db", required=True, help="путь к целевой БД (будет перезаписана)")
    parser.add_argument(
        "--passport", required=True, help="путь паспорта бэкапа (.json) — обязателен"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="удалить живые -wal/-shm целевой БД и продолжить (приложение должно быть остановлено)",
    )
    args = parser.parse_args()

    backup_file = Path(args.backup)
    if not backup_file.exists():
        print(f"Файл бэкапа не найден: {backup_file}")
        return 1

    print(_STOP_APP_WARNING)

    passport = _load_passport(Path(args.passport))

    secret_fingerprint = hashlib.sha256(visitor_secret().encode("utf-8")).hexdigest()
    fingerprint = passport.get("visitor_secret_fingerprint", "")
    if fingerprint.startswith("sha256:") and fingerprint != "sha256:" + secret_fingerprint:
        print(
            "ВНИМАНИЕ: отпечаток DEMO_VISITOR_SECRET не совпал с паспортом — "
            "visitor_id посетителей на восстановленной БД со старыми записями не сойдутся."
        )
        return 1
    if fingerprint.startswith("NOT_SET"):
        print(
            "Паспорт записан без заданного секрета (NOT_SET): visitor_id в бэкапе "
            "не воспроизводимы; БД восстановится, но демо-лимиты начнутся заново."
        )

    summary = restore_db(backup_file, Path(args.db), passport, force=args.force)
    print(f"Восстановление прошли проверки: {json.dumps(summary, ensure_ascii=False)}")
    print(
        "Проверки: sha256 и схема — ок; круговой HMAC (3 IP) — ок; "
        f"отпечаток секрета: {fingerprint}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
