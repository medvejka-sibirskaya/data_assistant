# Общий setup тестов: переменные окружения задаются ДО первого импорта app.
import os
import shutil
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

_TMP = Path(__file__).resolve().parent / "tmp_storage"
os.environ["UPLOAD_DIR"] = str(_TMP / "uploads")
os.environ["OUTPUT_DIR"] = str(_TMP / "outputs")
os.environ["DB_PATH"] = str(_TMP / "db" / "app.db")
os.environ["OPENAI_API_KEY"] = ""
# Фоновая очистка этапа 3 не должна трогать реальное хранилище из тестов;
# run_cleanup проверяется в тестах этапа 3 напрямую.
os.environ["CLEANUP_ENABLED"] = "0"
# БД тестов не должна переживать сессию pytest (персистентность проверяется на tmp_path).
# Сателлиты WAL/Shm тоже: осиротевший -wal восстановился бы поверх новой БД.
for _suffix in ("", "-wal", "-shm"):
    _db_file = os.environ["DB_PATH"] + _suffix
    if os.path.exists(_db_file):
        os.remove(_db_file)


@pytest.fixture(autouse=True)
def _storage_dirs():
    """Чистое хранилище на каждый тест (загруженные файлы и артефакты)."""
    for sub in ("uploads", "outputs"):
        target = _TMP / sub
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        target.mkdir(parents=True, exist_ok=True)
    yield
