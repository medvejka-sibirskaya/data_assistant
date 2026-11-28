# Тесты этапа 2: SQLite-хранилище, HMAC-идентификация посетителей,
# бэкап/восстановление. Хранилище каждого теста — свой tmp_path (изоляция).
import json
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.session_service import get_client_ip
from app.core.store import EXPECTED_TABLES, USER_VERSION, Store, get_store
from app.core.visitor import visitor_id_for_ip, visitor_secret
from scripts.backup_demo_db import backup_db
import scripts.restore_demo_db as restore_mod
from scripts.restore_demo_db import restore_db


# --- Инициализация ---

def test_store_init_is_idempotent(tmp_path):
    store = Store(tmp_path / "db" / "app.db")
    store.init()
    store.init()  # повторный init не роняет и не портит схему
    user_version = store.conn.execute("PRAGMA user_version").fetchone()[0]
    assert user_version == USER_VERSION == 1
    assert set(EXPECTED_TABLES) <= set(store.table_names())
    store.close()


def test_get_store_returns_singleton():
    assert get_store() is get_store()


# --- Идентификация посетителей (HMAC по IP) ---

def test_visitor_id_ipv4_same_and_different():
    same = visitor_id_for_ip("77.88.55.55") == visitor_id_for_ip("77.88.55.55")
    different = visitor_id_for_ip("77.88.55.55") != visitor_id_for_ip("77.88.55.56")
    assert same and different


def test_visitor_id_ipv6_same_slash_64():
    same_block = visitor_id_for_ip("2001:db8:abcd:12::1") == visitor_id_for_ip(
        "2001:db8:abcd:12:ffff:ffff:ffff:ffff"
    )
    other_block = visitor_id_for_ip("2001:db8:abcd:12::1") != visitor_id_for_ip(
        "2001:db8:abcd:13::1"
    )
    assert same_block and other_block


def test_visitor_id_ipv4_mapped_equals_ipv4():
    assert visitor_id_for_ip("::ffff:1.2.3.4") == visitor_id_for_ip("1.2.3.4")


@pytest.mark.parametrize("garbage", ["not-an-ip", "999.999.1.1", ""])
def test_visitor_id_garbage_raises_value_error(garbage):
    with pytest.raises(ValueError):
        visitor_id_for_ip(garbage)


def test_visitor_secret_fallback_is_random_not_constant(monkeypatch):
    monkeypatch.delenv("DEMO_VISITOR_SECRET", raising=False)
    secret = visitor_secret()
    assert secret != "demo-secret" and len(secret) == 64
    assert all(char in "0123456789abcdef" for char in secret)


def test_visitor_secret_from_env(monkeypatch):
    monkeypatch.setenv("DEMO_VISITOR_SECRET", "stage2-fixed-secret")
    assert visitor_secret() == "stage2-fixed-secret"


# --- Атомарность демо-слота ---

def test_reserve_demo_slot_allows_exactly_one_of_ten(tmp_path):
    store = Store(tmp_path / "atomic.db")
    store.init()
    barrier = threading.Barrier(10)
    results: list[bool] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        barrier.wait()
        outcome = store.reserve_demo_slot("visitor-1", f"session-{index}")
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert results.count(True) == 1
    assert results.count(False) == 9


def test_demo_used_blocks_then_restore_reopens(tmp_path):
    store = Store(tmp_path / "restore.db")
    store.init()
    visitor_id = visitor_id_for_ip("9.9.9.9")

    assert store.reserve_demo_slot(visitor_id, "s1") is True
    assert store.reserve_demo_slot(visitor_id, "s2") is False

    store.restore_admin(visitor_id)
    assert store.reserve_demo_slot(visitor_id, "s3") is True

    # Ревью: restore_admin в той же транзакции переводит демо-сессию в restored.
    assert store.query_one(
        "SELECT status FROM demo_sessions WHERE session_id = 's1'"
    )["status"] == "restored"

    audit = store.query_one("SELECT COUNT(*) AS n FROM admin_audit")
    row = store.query_one(
        "SELECT state, demo_used FROM visitors WHERE visitor_id = ?", (visitor_id,)
    )
    assert audit["n"] == 1
    assert row["state"] == "restored" and row["demo_used"] == 1


def test_release_demo_slot_returns_slot(tmp_path):
    store = Store(tmp_path / "release.db")
    store.init()
    visitor_id = visitor_id_for_ip("9.9.9.8")
    assert store.reserve_demo_slot(visitor_id, "s1") is True
    store.release_demo_slot(visitor_id, "s1")
    assert store.get_visitor(visitor_id)["demo_used"] == 0
    assert store.query_one(
        "SELECT status FROM demo_sessions WHERE session_id = 's1'"
    )["status"] == "finished"


# --- Персистентность ---

def test_demo_used_survives_store_recreation(tmp_path):
    db_path = tmp_path / "persistent.db"
    store = Store(db_path)
    store.init()
    visitor_id = visitor_id_for_ip("5.5.5.5")
    store.reserve_demo_slot(visitor_id, "s1")
    store.close()

    reopened = Store(db_path)
    reopened.init()
    assert reopened.get_visitor(visitor_id)["demo_used"] == 1


# --- Бэкап и восстановление ---

def test_backup_restore_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("DEMO_VISITOR_SECRET", "stage2-backup-secret")
    source = Store(tmp_path / "primary.db")
    source.init()
    visitor_id = visitor_id_for_ip("4.4.4.4")
    source.reserve_demo_slot(visitor_id, "s1")
    source.close()

    backup_file = tmp_path / "backups" / "demo.db"
    passport = backup_db(tmp_path / "primary.db", backup_file)
    assert passport["sha256"]
    passport_file = tmp_path / "backups" / "demo.passport.json"
    assert passport_file.exists()

    restored_path = tmp_path / "restored.db"
    summary = restore_db(backup_file, restored_path, passport)
    assert summary["tables_ok"] is True

    restored = Store(restored_path)
    restored.init()
    assert set(EXPECTED_TABLES) <= set(restored.table_names())
    assert restored.get_visitor(visitor_id)["demo_used"] == 1


def test_restore_rejects_tampered_backup(tmp_path, monkeypatch):
    monkeypatch.setenv("DEMO_VISITOR_SECRET", "stage2-backup-secret")
    db_path = tmp_path / "src.db"
    Store(db_path).init()
    backup_file = tmp_path / "demo.db"
    passport = backup_db(db_path, backup_file)
    backup_file.write_bytes(backup_file.read_bytes() + b"tampered")
    with pytest.raises(ValueError, match="sha256"):
        restore_db(backup_file, tmp_path / "restored.db", passport)


# --- IP за недоверенным клиентом (дополнение к тестам этапа 1) ---

def test_client_ip_untrusted_client_with_xff_ignores_header():
    """Подмена X-Forwarded-For от недоверенного клиента игнорируется."""
    request = SimpleNamespace(
        client=SimpleNamespace(host="203.0.113.99"), headers={"x-forwarded-for": "1.1.1.1"}
    )
    assert get_client_ip(request) == "203.0.113.99"


# --- Гвардии ревью этапа 2 ---

def test_table_names_works_after_close(tmp_path):
    """Было дедлоком (Lock + init() внутри lock); теперь Store переоткрывает БД."""
    store = Store(tmp_path / "reopen.db")
    store.init()
    store.close()
    assert set(EXPECTED_TABLES) <= set(store.table_names())


def test_store_rejects_newer_schema(tmp_path):
    db_path = tmp_path / "future.db"
    ahead = sqlite3.connect(str(db_path))
    ahead.execute("PRAGMA user_version=99")
    ahead.close()
    store = Store(db_path)
    with pytest.raises(RuntimeError, match="user_version"):
        store.init()


def test_reserve_on_busy_db_gives_clear_lock_error(tmp_path):
    """Занятая сторонним соединением БД: BUSY уходит наверх, rollback-guard
    не маскирует причину «no transaction active»."""
    db_path = tmp_path / "busy.db"
    store = Store(db_path)
    store.init()
    blocker = sqlite3.connect(str(db_path), isolation_level=None, timeout=0.1)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            store.reserve_demo_slot("v1", "s1")
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
    # После снятия внешней блокировки хранилище работоспособно.
    assert store.reserve_demo_slot("v1", "s1") is True


def _stage_backup(tmp_path: Path, monkeypatch) -> Path:
    """Готовит полный бэкап с паспортом; возвращает путь файла бэкапа."""
    monkeypatch.setenv("DEMO_VISITOR_SECRET", "stage2-backup-secret")
    db_path = tmp_path / "src.db"
    store = Store(db_path)
    store.init()
    store.close()
    backup_file = tmp_path / "demo.db"
    backup_db(db_path, backup_file)
    return backup_file


def test_restore_requires_passport(tmp_path, monkeypatch):
    backup_file = _stage_backup(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="Паспорт"):
        restore_db(backup_file, tmp_path / "restored.db", {})


def test_restore_rejects_incomplete_or_malformed_passport(tmp_path, monkeypatch):
    backup_file = _stage_backup(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="отсутствуют поля"):
        restore_db(backup_file, tmp_path / "r1.db", {"sha256": "x"})
    with pytest.raises(ValueError, match="sha256"):
        restore_db(backup_file, tmp_path / "r2.db", {"sha256": "zz", "visitor_secret_fingerprint": "sha256:aa"})
    with pytest.raises(ValueError, match="visitor_secret_fingerprint"):
        restore_db(backup_file, tmp_path / "r3.db", {"sha256": "a" * 64, "visitor_secret_fingerprint": "junk"})


def test_restore_refuses_live_wal_and_force_cleans_sidecars(tmp_path, monkeypatch):
    backup_file = _stage_backup(tmp_path, monkeypatch)
    target = tmp_path / "target.db"
    target.write_bytes(b"stale content")
    # «Живое» приложение: у целевой БД остались сателлиты WAL/Shm.
    wal_path = Path(str(target) + "-wal")
    shm_path = Path(str(target) + "-shm")
    wal_path.write_bytes(b"live wal")
    shm_path.write_bytes(b"live shm")

    with pytest.raises(ValueError, match="-wal/-shm"):
        restore_db(backup_file, target, _valid_passport(tmp_path, backup_file))

    # --force: осознанное удаление сателлитов, восстановление проходит.
    summary = restore_db(backup_file, target, _valid_passport(tmp_path, backup_file), force=True)
    assert summary["tables_ok"] is True
    assert not wal_path.exists() and not shm_path.exists()


def _valid_passport(tmp_path: Path, backup_file: Path) -> dict:
    return json.loads((tmp_path / "demo.passport.json").read_text(encoding="utf-8"))


def test_restore_rechecks_sidecars_before_delete(tmp_path, monkeypatch):
    """Ревью H-1: приложение перезапустилось во время стадинга — вторичный отказ."""
    backup_file = _stage_backup(tmp_path, monkeypatch)
    target = tmp_path / "target.db"
    wal_path = Path(str(target) + "-wal")
    passport = _valid_passport(tmp_path, backup_file)

    # «Перезапуск приложения» во время стадинга: WAL появляется между
    # первичной проверкой и моментом удаления (эмуляция в hmac_round_check).
    def simulate_restart_during_staging():
        wal_path.write_bytes(b"restarted")
        return []

    monkeypatch.setattr(restore_mod, "hmac_round_check", simulate_restart_during_staging)
    with pytest.raises(ValueError, match="вторично"):
        restore_db(backup_file, target, passport)

    # Под --force повторная проверка не выполняется — восстановление проходит.
    summary = restore_db(backup_file, target, passport, force=True)
    assert summary["tables_ok"] is True


def test_restore_detects_sidecars_recreated_after_replace(tmp_path, monkeypatch):
    """Ревью H-1: сателлиты пересозданы ПОСЛЕ замены — сообщение, а не тихий выход."""
    backup_file = _stage_backup(tmp_path, monkeypatch)
    target = tmp_path / "target.db"
    wal_path = Path(str(target) + "-wal")
    passport = _valid_passport(tmp_path, backup_file)

    real_replace = restore_mod.os.replace

    def replace_and_recreate_sidecar(source, destination):
        real_replace(source, destination)
        wal_path.write_bytes(b"still alive")

    monkeypatch.setattr(restore_mod.os, "replace", replace_and_recreate_sidecar)
    with pytest.raises(RuntimeError, match="повторите восстановление"):
        restore_db(backup_file, target, passport)


def test_backup_writes_default_passport(tmp_path, monkeypatch):
    """Ревью H-3: паспорт пишется всегда; без явного пути — рядом с бэкапом."""
    monkeypatch.setenv("DEMO_VISITOR_SECRET", "stage2-backup-secret")
    db_path = tmp_path / "src.db"
    Store(db_path).init()
    backup_file = tmp_path / "my_demo.db"
    backup_db(db_path, backup_file)  # passport_path не указан
    assert (tmp_path / "my_demo.passport.json").exists()
