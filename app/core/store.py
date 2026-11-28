"""Постоянное SQLite-хранилище демо-сервиса (этапы 2–3): WAL, один коннект,
блокировка на каждую операцию — конкурентность внутри процесса безопасна.

Схема — минимум по плану этапа 2; запись в таблицы идёт только через методы
Store (этап 3: ensure_document_slot/reserve_ai_request/release_ai_request).
Время — через injectable now_fn (тесты подменяют clock)."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from app.core.config import get_settings

logger = logging.getLogger(__name__)

USER_VERSION = 1

# Список таблиц нужен проверке схемы в scripts/restore_demo_db.py.
EXPECTED_TABLES = (
    "visitors",
    "demo_sessions",
    "api_usage",
    "events",
    "leads",
    "budget_counters",
    "kv_settings",
    "admin_audit",
)

# meta в events — только метаданные (категория/тип/прочее); содержимое
# документов и запросов посетителей сюда не попадает.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS visitors (
    visitor_id  TEXT PRIMARY KEY,
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL,
    demo_used   INTEGER NOT NULL DEFAULT 0,
    state       TEXT NOT NULL DEFAULT 'available',
    restored_at TEXT
);
CREATE TABLE IF NOT EXISTS demo_sessions (
    session_id    TEXT PRIMARY KEY,
    visitor_id    TEXT,
    status        TEXT NOT NULL DEFAULT 'started'
                  CHECK (status IN ('started','document_loaded','processing',
                                    'limit_reached','finished','blocked','restored')),
    document_id   TEXT,
    requests_used INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT,
    expires_at    TEXT,
    finished_at   TEXT
);
CREATE TABLE IF NOT EXISTS api_usage (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc        TEXT,
    visitor_id    TEXT,
    session_id    TEXT,
    model         TEXT,
    op_type       TEXT,
    input_tokens  INTEGER,
    output_tokens INTEGER,
    cost_currency TEXT,
    cost_amount   REAL,
    duration_ms   INTEGER,
    result        TEXT,
    error_kind    TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc     TEXT,
    ts_local   TEXT,
    category   TEXT,
    name       TEXT,
    visitor_id TEXT,
    session_id TEXT,
    meta_json  TEXT
);
CREATE TABLE IF NOT EXISTS leads (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc      TEXT,
    type        TEXT CHECK (type IN ('extended','implementation')),
    contact     TEXT,
    comment     TEXT,
    page_source TEXT,
    status      TEXT NOT NULL DEFAULT 'new',
    admin_note  TEXT
);
-- Этап 7 (ревью GLM-7 п.10): индекс дубль-SELECT'а и агрегатов заявок.
CREATE INDEX IF NOT EXISTS idx_leads_type_ts ON leads(type, ts_utc);
CREATE TABLE IF NOT EXISTS budget_counters (
    day               TEXT PRIMARY KEY,
    used_calls        INTEGER,
    est_cost_amount   REAL,
    est_cost_currency TEXT
);
CREATE TABLE IF NOT EXISTS kv_settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS admin_audit (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    at      TEXT,
    actor   TEXT,
    action  TEXT,
    details TEXT
);
-- Этап 5 (раунд 3): индекс дедупов воронки — visit/outbound-дедуп и агрегаты
-- событий ищут по (category, name, session_id, ts_utc); лендинг без него
-- деградировал бы в full scan на каждый GET /.
CREATE INDEX IF NOT EXISTS idx_events_funnel
    ON events(category, name, session_id, ts_utc);
"""


def default_db_path() -> Path:
    """Путь к БД: env DB_PATH, иначе storage/db/app.db (внутри тома storage)."""
    env_path = os.getenv("DB_PATH", "")
    if env_path:
        return Path(env_path)
    return get_settings().storage_dir / "db" / "app.db"


def _rollback_guard(conn: sqlite3.Connection) -> None:
    """Откат только при живой транзакции: BUSY на BEGIN IMMEDIATE уходит
    наверх в первозданном виде, а не маскируется «no transaction active»."""
    if conn.in_transaction:
        conn.execute("ROLLBACK")


def _iso(dt: datetime) -> str:
    """Канонический ISO-формат меток в БД (секунды)."""
    return dt.isoformat(timespec="seconds")


def _as_utc(dt: datetime) -> datetime:
    """Наивное время трактуется как UTC (защита против наивного now_fn в тестах)."""
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def parse_iso(raw: str | None) -> datetime | None:
    """Разбор метки из БД в aware-UTC; None для пустых/битых значений.

    Ревью этапа 3 (fail-closed): None НЕ считается «не истёкшим» — проверяйте
    метки только через row_is_expired(), которая трактует None как истёкшее.
    """
    if not raw:
        return None
    try:
        return _as_utc(datetime.fromisoformat(raw))
    except ValueError:
        return None


def row_is_expired(row: sqlite3.Row | dict, now: datetime) -> bool:
    """Fail-closed проверка истечения: битая/отсутствующая expires_at трактуется
    как истёкшая (доступ не оживляется из-за повреждённой метки)."""
    expired_at = parse_iso(row["expires_at"] if not isinstance(row, dict) else row.get("expires_at"))
    return expired_at is None or expired_at < now


def load_document_ids(raw: str | None) -> list[str]:
    """demo_sessions.document_id хранит JSON-список file_id загруженных документов."""
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return [str(item) for item in data] if isinstance(data, list) else []
    except ValueError:
        return []


# Этап 7: заявки. Лимит попыток на visitor_id в час и окно дубля (contact+type).
# Окна НЕ связаны между собой (ревью GLM-7 п.1: смена одного окна не должна
# молча менять поведение другого).
LEAD_RATE_LIMIT_PER_HOUR = 3
LEAD_RATE_WINDOW_HOURS = 1
LEAD_DUPLICATE_WINDOW_HOURS = 1

_LEAD_TYPES_ALLOWED = ("extended", "implementation")


class Store:
    """SQLite-хранилище: идемпотентный init, атомарный резерв демо-слота."""

    def __init__(
        self,
        db_path: Path | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.db_path = db_path or default_db_path()
        #.Injectable-время (этап 3): тесты подменяют clock, не двигая реальные файлы.
        self.now_fn: Callable[[], datetime] = now_fn or (lambda: datetime.now(timezone.utc))
        self._conn: sqlite3.Connection | None = None
        # RLock обязателен: методы под lock вызывают init()/conn (на Lock — дедлок,
        # найден ревью: table_names() после close()).
        self._lock = threading.RLock()
        # Этап 4: in-flight вызовы модели (см. begin_ai_concurrent).
        self._ai_inflight = 0

    def now(self) -> datetime:
        return _as_utc(self.now_fn())

    def init(self) -> None:
        """Создаёт каталог, коннект и схему при их отсутствии (безопасно звать повторно)."""
        with self._lock:
            if self._conn is not None:
                return
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self.db_path),
                check_same_thread=False,
                isolation_level=None,
                timeout=2,  # BUSY быстро уходит наверх, не копится очередь ожидания
            )
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                # Ревью (раунд 3 #4): записи api_usage идут из threadpool-потока
                # параллельно с записями на loop — явный busy_timeout удерживает
                # короткие WRLOCK-конфликты от немедленного 'database is locked'
                # (sqlite3.connect(timeout=2) задаёт то же значение; дубль ради
                # явности и на случай смены коннекта).
                conn.execute("PRAGMA busy_timeout=2000")
                current = conn.execute("PRAGMA user_version").fetchone()[0]
                if current > USER_VERSION:
                    raise RuntimeError(
                        f"Схема БД новее приложения (user_version={current} > "
                        f"{USER_VERSION}) — обновите приложение; откат версии БД не выполняется."
                    )
                # Метка версии только ПОСЛЕ зафиксированной схемы executescript.
                conn.executescript(_SCHEMA)
                # Этап 4 (ревью #4): БД, развёрнутая на этапе 2/3, могла не иметь
                # колонок учёта стоимости — добавляем при отсутствии (user_version
                # остаётся 1, таблицы из _SCHEMA не менялись).
                Store._ensure_stage4_columns(conn)
                if current == 0:
                    conn.execute(f"PRAGMA user_version={USER_VERSION}")
            except Exception:
                conn.close()
                raise
            self._conn = conn
            logger.info("SQLite-хранилище готово: %s", self.db_path)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @property
    def conn(self) -> sqlite3.Connection:
        """Коннект для чтения (тесты, скрипты); запись — только через методы Store."""
        if self._conn is None:
            self.init()
        return self._conn  # type: ignore[return-value]

    def table_names(self) -> list[str]:
        self.init()
        with self._lock:
            rows = self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        return [row["name"] for row in rows]

    # --- Этап 4: миграция колонок учёта стоимости (ревью #4) ---

    _STAGE4_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
        "budget_counters": (
            ("est_cost_amount", "REAL"),
            ("est_cost_currency", "TEXT"),
        ),
        "api_usage": (
            ("input_tokens", "INTEGER"),
            ("output_tokens", "INTEGER"),
            ("cost_currency", "TEXT"),
            ("cost_amount", "REAL"),
            ("duration_ms", "INTEGER"),
            ("result", "TEXT"),
            ("error_kind", "TEXT"),
        ),
    }

    @staticmethod
    def _ensure_stage4_columns(conn: sqlite3.Connection) -> None:
        '''Добавляет колонки api_usage/budget_counters, которых нет в развёрнутой
        ранее БД (создана на этапе 2/3 — схема тогда не умела деньги).
        Таблицы на этот момент уже существуют (executescript с IF NOT EXISTS).
        user_version не меняется: колонкам не нужен запрет нисходящей совместимости.
        '''
        added: list[str] = []
        for table, columns in Store._STAGE4_COLUMNS.items():
            existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            for name, kind in columns:
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
                    added.append(f"{table}.{name}")
        if added:
            logger.info("Схема дополнена колонками этапа 4: %s", ", ".join(added))

    # --- Демо-слот: атомарность ---

    def reserve_demo_slot(self, visitor_id: str, session_id: str, ttl_hours: int = 24) -> bool:
        """Резервирует единственный демо-слот посетителя.

        BEGIN IMMEDIATE + UPDATE ... WHERE demo_used=0: из любого числа
        конкурентных вызовов ровно один получает True, остальные False.
        """
        now = _iso(self.now())
        expires = _iso(self.now() + timedelta(hours=max(1, ttl_hours)))
        self.init()
        with self._lock:
            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT OR IGNORE INTO visitors(visitor_id, first_seen, last_seen) "
                    "VALUES(?, ?, ?)",
                    (visitor_id, now, now),
                )
                cursor = conn.execute(
                    "UPDATE visitors SET demo_used = 1, last_seen = ? "
                    "WHERE visitor_id = ? AND demo_used = 0",
                    (now, visitor_id),
                )
                reserved = cursor.rowcount == 1
                if reserved:
                    conn.execute(
                        "INSERT INTO demo_sessions"
                        "(session_id, visitor_id, status, created_at, expires_at) "
                        "VALUES(?, ?, 'started', ?, ?)",
                        (session_id, visitor_id, now, expires),
                    )
                else:
                    conn.execute(
                        "UPDATE visitors SET last_seen = ? WHERE visitor_id = ?",
                        (now, visitor_id),
                    )
                conn.execute("COMMIT")
                return reserved
            except Exception:
                _rollback_guard(conn)
                raise

    def release_demo_slot(self, visitor_id: str, session_id: str | None = None) -> None:
        """Отдаёт слот обратно (например, модельный запрос не состоялся)."""
        now = _iso(self.now())
        self.init()
        with self._lock:
            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE visitors SET demo_used = 0 WHERE visitor_id = ? AND demo_used = 1",
                    (visitor_id,),
                )
                if session_id:
                    conn.execute(
                        "UPDATE demo_sessions SET status = 'finished', finished_at = ? "
                        "WHERE session_id = ?",
                        (now, session_id),
                    )
                conn.execute("COMMIT")
            except Exception:
                _rollback_guard(conn)
                raise

    def restore_admin(self, visitor_id: str, actor: str = "admin", ttl_hours: int = 24) -> None:
        """Ручной сброс демо-слота администратором (с записью в admin_audit).

        Ревью (раунд 3, п. 4): restored-сессиям выставляется свежий expires_at
        (TTL админ-гранта) — восстановленный доступ не бессрочен; при первом же
        резерве/загрузке переоткрытие обновит TTL ещё раз, requests_used сброс.
        """
        now_dt = self.now()
        now = _iso(now_dt)
        expires = _iso(now_dt + timedelta(hours=max(1, ttl_hours)))
        self.init()
        with self._lock:
            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE visitors SET demo_used = 0, state = 'restored', restored_at = ? "
                    "WHERE visitor_id = ?",
                    (now, visitor_id),
                )
                conn.execute(
                    "INSERT INTO admin_audit(at, actor, action, details) VALUES(?, ?, ?, ?)",
                    (now, actor, "restore_demo_slot", visitor_id),
                )
                conn.execute(
                    "UPDATE demo_sessions SET status = 'restored', finished_at = ?, "
                    "expires_at = ?, requests_used = 0 "
                    "WHERE visitor_id = ? AND status != 'finished'",
                    (now, expires, visitor_id),
                )
                conn.execute("COMMIT")
            except Exception:
                _rollback_guard(conn)
                raise

    # --- Демо-кворум этапа 3: документ, запросы ИИ, истечение ---

    def ensure_document_slot(
        self,
        visitor_id: str,
        session_id: str,
        ttl_hours: int = 24,
        max_documents: int = 1,
        document_id: str | None = None,
    ) -> str:
        """Выдаёт документ-кворум демо-доступа (вызов строго ПОСЛЕ валидации файла —
        ошибка валидации не расходует кворум).

        Возвращает:
          ``created``/``ok`` — слот выдан или уже действует для этой сессии;
          ``expired`` — демо-сессия истекла (лимиты не возобновляются);
          ``refused`` — кворум уже израсходован этим visitor или другой сессией.

        demo_sessions.document_id хранит JSON-список file_id (max_documents > 1).
        """
        now = self.now()
        now_s = _iso(now)
        expires = _iso(now + timedelta(hours=max(1, ttl_hours)))
        self.init()
        with self._lock:
            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT OR IGNORE INTO visitors(visitor_id, first_seen, last_seen) "
                    "VALUES(?, ?, ?)",
                    (visitor_id, now_s, now_s),
                )
                row = conn.execute(
                    "SELECT * FROM demo_sessions WHERE session_id = ?", (session_id,)
                ).fetchone()
                verdict = self._ensure_document_slot_locked(
                    conn, now, row, visitor_id, session_id, ttl_hours, max_documents, document_id
                )
                conn.execute(
                    "UPDATE visitors SET last_seen = ? WHERE visitor_id = ?", (now_s, visitor_id)
                )
                conn.execute("COMMIT")
                return verdict
            except Exception:
                _rollback_guard(conn)
                raise

    def _ensure_document_slot_locked(
        self,
        conn: sqlite3.Connection,
        now: datetime,
        row: sqlite3.Row | None,
        visitor_id: str,
        session_id: str,
        ttl_hours: int,
        max_documents: int,
        document_id: str | None,
    ) -> str:
        """Тело ensure_document_slot внутри уже открытой транзакции."""
        if row is not None and row["visitor_id"] != visitor_id:
            return "refused"

        if row is not None:
            if row["status"] == "restored":
                # Ревью (GLM #3): восстановление админом должно работать и для
                # ТОЙ ЖЕ cookie — переоткрытие ДО проверки истечения, иначе
                # restored+expired застревал в «expired» навсегда.
                return self._reopen_or_refuse_locked(conn, now, row, visitor_id, session_id, ttl_hours, document_id)
            if row_is_expired(row, now):
                return "expired"
            if row["status"] in ("finished", "blocked"):
                # Terminal-статусы статус НЕ перезаписывают (ревью GLM #4):
                # закрытая/заблокированная сессия не оживёт новой загрузкой.
                return "refused"
            docs = load_document_ids(row["document_id"])
            if len(docs) >= max(1, max_documents):
                return "refused"
            if document_id:
                docs.append(document_id)
            # Ревью (GLM #4): document_id добавляется БЕЗ перезаписи terminal
            # статусов; живые статусы переводятся в document_loaded.
            conn.execute(
                "UPDATE demo_sessions SET document_id = ?, "
                "status = CASE WHEN status IN ('started','document_loaded','processing') "
                "THEN 'document_loaded' ELSE status END WHERE session_id = ?",
                (json.dumps(docs), session_id),
            )
            return "ok"

        # demo_sessions для этой cookie-сессии нет: нужен свободный слот visitorа.
        return self._open_new_document_session_locked(
            conn, now, visitor_id, session_id, ttl_hours, document_id
        )

    def _reopen_or_refuse_locked(
        self,
        conn: sqlite3.Connection,
        now: datetime,
        row: sqlite3.Row,
        visitor_id: str,
        session_id: str,
        ttl_hours: int,
        document_id: str | None,
    ) -> str:
        """Переоткрывает restored демо-сессию при свободном слоте visitorа.

        Скидывается всё: requests_used=0, document_id — новый список, свежие
        created_at/expires_at (файлы restored-сессии могли уже удалиться очисткой).
        """
        cursor = conn.execute(
            "UPDATE visitors SET demo_used = 1, last_seen = ? WHERE visitor_id = ? AND demo_used = 0",
            (_iso(now), visitor_id),
        )
        if cursor.rowcount == 1:
            conn.execute(
                "UPDATE demo_sessions SET status = 'document_loaded', created_at = ?, "
                "expires_at = ?, document_id = ?, requests_used = 0, finished_at = NULL "
                "WHERE session_id = ?",
                (_iso(now), _iso(now + timedelta(hours=max(1, ttl_hours))),
                 json.dumps([document_id] if document_id else []), session_id),
            )
            return "ok"
        return "refused"

    def _open_new_document_session_locked(
        self,
        conn: sqlite3.Connection,
        now: datetime,
        visitor_id: str,
        session_id: str,
        ttl_hours: int,
        document_id: str | None,
    ) -> str:
        cursor = conn.execute(
            "UPDATE visitors SET demo_used = 1, last_seen = ? WHERE visitor_id = ? AND demo_used = 0",
            (_iso(now), visitor_id),
        )
        if cursor.rowcount != 1:
            conn.execute("UPDATE visitors SET last_seen = ? WHERE visitor_id = ?", (_iso(now), visitor_id))
            # Ревью (DS #1): истёкшая последняя демо-сессия visitor'а — «expired»,
            # а не «refused»: сообщение должно быть о времени, а не о кворуме документа.
            last = conn.execute(
                "SELECT * FROM demo_sessions WHERE visitor_id = ? ORDER BY rowid DESC LIMIT 1",
                (visitor_id,),
            ).fetchone()
            if last is not None and row_is_expired(last, now):
                return "expired"
            return "refused"
        conn.execute(
            "INSERT INTO demo_sessions"
            "(session_id, visitor_id, status, document_id, created_at, expires_at) "
            "VALUES(?, ?, 'document_loaded', ?, ?, ?)",
            (session_id, visitor_id, json.dumps([document_id] if document_id else []),
             _iso(now), _iso(now + timedelta(hours=max(1, ttl_hours)))),
        )
        return "created"

    def reserve_ai_request(
        self,
        visitor_id: str,
        session_id: str,
        limit: int = 5,
        ttl_hours: int = 24,
        daily_budget: int | None = None,
        monthly_budget: int | None = None,
        *,
        demo_exempt: bool = False,
    ) -> str:
        """Атомарно списывает один запрос ИИ (вызов строго ДО plan_response).

        Транзакция (BEGIN IMMEDIATE): у параллельных вызовов ровно ``limit``
        успешных, остальным уходит отказ. Возвращает:
          ``ok``      — списано, модель можно вызывать;
          ``limit``   — бесплатные запросы исчерпаны (финальный текст ТЗ);
          ``expired`` — демо-сессия истекла (лимиты не возобновляются);
          ``budget``  — глобальный суточный бюджет сервиса (DEMO_MODEL_DAILY_BUDGET)
                        исчерпан — стоп-кран расходов;
          ``budget_month`` — месячный стоп-кран (DEMO_MODEL_MONTHLY_BUDGET, этап 4)
                        исчерпан: месячный счётчик = COUNT(api_usage) за текущий
                        месяц ('YYYY-MM') — фактические записи вызовов.

        limit <= 0 — безлимит (кворум по сессиям не считается, но глобальные
        стоп-краны остаются рабочими — они нужнее всего именно здесь).
        daily_budget — глобальный суточный стоп-кран на все visitor'а
        (ревью GLM #6; раунд 3, п. 1: budget работает и при limit <= 0).
        monthly_budget — месячный стоп-кран, тот же принцип (этап 4); считается
        по записям api_usage — попытки, дошедшие до API, в месяце засчитываются.

        Восстановление лимитов невозможно: истёкшая/исчерпанная сессия не
        «перезаряжается» новой cookie-сессией — проверяется demo_used visitorа.
        Исключение — 'restored': ревью (GLM #3), админ вернул доступ — сессия
        переоткрывается (requests_used=0, новый TTL) до других проверок.
        """
        now = self.now()
        now_s = _iso(now)
        expires = _iso(now + timedelta(hours=max(1, ttl_hours)))
        self.init()
        with self._lock:
            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT OR IGNORE INTO visitors(visitor_id, first_seen, last_seen) "
                    "VALUES(?, ?, ?)",
                    (visitor_id, now_s, now_s),
                )
                row = conn.execute(
                    "SELECT * FROM demo_sessions WHERE session_id = ?", (session_id,)
                ).fetchone()
                verdict = self._reserve_ai_locked(
                    conn, now, row, visitor_id, session_id, limit, ttl_hours, expires,
                    daily_budget, monthly_budget, demo_exempt,
                )
                conn.execute(
                    "UPDATE visitors SET last_seen = ? WHERE visitor_id = ?", (now_s, visitor_id)
                )
                conn.execute("COMMIT")
                return verdict
            except Exception:
                _rollback_guard(conn)
                raise

    def _reserve_ai_locked(
        self,
        conn: sqlite3.Connection,
        now: datetime,
        row: sqlite3.Row | None,
        visitor_id: str,
        session_id: str,
        limit: int,
        ttl_hours: int,
        expires: str,
        daily_budget: int | None,
        monthly_budget: int | None,
        demo_exempt: bool,
    ) -> str:
        """Тело reserve_ai_request внутри уже открытой транзакции."""
        if not demo_exempt:
            if row is not None and row["visitor_id"] != visitor_id:
                return "limit"

            if row is not None and row["status"] == "restored":
                # Ревью (GLM #3): restore той же cookie — переоткрытие ДО expired-проверки.
                # Admin-restore = свежее демо: документ-кворум тоже обнуляется
                # (файлы restored-сессии могли уже удалиться очисткой).
                cursor = conn.execute(
                    "UPDATE visitors SET demo_used = 1, last_seen = ? WHERE visitor_id = ? AND demo_used = 0",
                    (_iso(now), visitor_id),
                )
                if cursor.rowcount != 1:
                    return "limit"
                conn.execute(
                    "UPDATE demo_sessions SET requests_used = 0, created_at = ?, expires_at = ?, "
                    "document_id = '[]', status = 'started', finished_at = NULL WHERE session_id = ?",
                    (_iso(now), expires, session_id),
                )
                row = conn.execute(
                    "SELECT * FROM demo_sessions WHERE session_id = ?", (session_id,)
                ).fetchone()

            if row is None:
                # Чат без документа (AI-запрос до первой загрузки) открывает
                # демо-сессию этим же вызовом — но только при свободном слоте.
                cursor = conn.execute(
                    "UPDATE visitors SET demo_used = 1, last_seen = ? WHERE visitor_id = ? AND demo_used = 0",
                    (_iso(now), visitor_id),
                )
                if cursor.rowcount == 1:
                    conn.execute(
                        "INSERT INTO demo_sessions"
                        "(session_id, visitor_id, status, created_at, expires_at) "
                        "VALUES(?, ?, 'started', ?, ?)",
                        (session_id, visitor_id, _iso(now), expires),
                    )
                else:
                    # visitor уже использовал демо в другой session_id (cookie удалена):
                    # смотрим на его последнюю демо-сессию — истекла или исчерпана.
                    last = conn.execute(
                        "SELECT * FROM demo_sessions WHERE visitor_id = ? ORDER BY rowid DESC LIMIT 1",
                        (visitor_id,),
                    ).fetchone()
                    if last is not None and row_is_expired(last, now):
                        return "expired"
                    return "limit"
            else:
                if row_is_expired(row, now):
                    return "expired"
                if row["status"] in ("limit_reached", "finished", "blocked"):
                    return "limit"

        # Активная сессия: стоп-краны до списания (работают и при limit <= 0 —
        # ревью раунда 3, п. 1: безлимит по сессиям не отключает бюджет).
        day_key = now.date().isoformat()
        if daily_budget and daily_budget > 0:
            budget_row = conn.execute(
                "SELECT used_calls FROM budget_counters WHERE day = ?",
                (day_key,),
            ).fetchone()
            if budget_row is not None and (budget_row["used_calls"] or 0) >= daily_budget:
                return "budget"
        # Месячный стоп-кран (этап 4): COUNT по api_usage в той же транзакции —
        # схема БД не меняется (user_version=1 сохранён).
        if monthly_budget and monthly_budget > 0:
            month_key = f"{now.year:04d}-{now.month:02d}%"
            month_row = conn.execute(
                "SELECT COUNT(*) AS used FROM api_usage WHERE ts_utc LIKE ?",
                (month_key,),
            ).fetchone()
            if (month_row["used"] or 0) >= monthly_budget:
                return "budget_month"

        if limit > 0 and not demo_exempt:
            cursor = conn.execute(
                "UPDATE demo_sessions SET requests_used = requests_used + 1 "
                "WHERE session_id = ? AND requests_used < ?",
                (session_id, limit),
            )
            if cursor.rowcount != 1:
                return "limit"
            conn.execute(
                "UPDATE demo_sessions SET status = 'limit_reached' "
                "WHERE session_id = ? AND requests_used >= ?",
                (session_id, limit),
            )
        if daily_budget and daily_budget > 0:
            conn.execute(
                "INSERT INTO budget_counters(day, used_calls) VALUES(?, 1) "
                "ON CONFLICT(day) DO UPDATE SET used_calls = used_calls + 1",
                (day_key,),
            )
        return "ok"

    def release_ai_request(self, visitor_id: str, session_id: str, *, demo_exempt: bool = False) -> None:
        """Возвращает списанный запрос: конфигурационный сбой ДО вызова API —
        это наш сбой, а не попытка посетителя (не расход кворума и бюджета).

        Суточный счётчик (budget_counters) возвращается вместе со слотом.
        Месячный счётчик (COUNT по api_usage) НЕ возвращается: записи api_usage
        появляются только для попыток, дошедших до API (usage от ответа), а
        конфигурационный сбой строки не создаёт — недосчитываться нечего.
        """
        self.init()
        with self._lock:
            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                if not demo_exempt:
                    conn.execute(
                        "UPDATE demo_sessions SET requests_used = MAX(requests_used - 1, 0), "
                        "status = CASE WHEN status = 'limit_reached' THEN 'started' ELSE status END "
                        "WHERE session_id = ?",
                        (session_id,),
                    )
                # Бюджет возвращается вместе со слотом (запрос не состоялся).
                conn.execute(
                    "UPDATE budget_counters SET used_calls = MAX(used_calls - 1, 0) WHERE day = ?",
                    (self.now().date().isoformat(),),
                )
                conn.execute(
                    "UPDATE visitors SET last_seen = ? WHERE visitor_id = ?",
                    (_iso(self.now()), visitor_id),
                )
                conn.execute("COMMIT")
            except Exception:
                _rollback_guard(conn)
                raise

    def record_ai_usage(
        self,
        *,
        visitor_id: str,
        session_id: str,
        model: str,
        op_type: str,
        input_tokens: int | None,
        output_tokens: int | None,
        cost_currency: str | None,
        cost_amount: float | None,
        duration_ms: int,
        result: str,
        error_kind: str | None = None,
    ) -> None:
        """Пишет строку api_usage (этап 4) и добирает стоимость в budget_counters.

        Вызывается ПОСЛЕ фактической попытки вызова модели (успех или ошибка
        запроса к API): monthly-стоп-кран (COUNT по api_usage) считает эти
        записи. Конфигурационный сбой строки НЕ создаёт — модель не вызывалась.

        Токены (input/output) — фактически полученный usage от Responses API;
        если ProxyAPI usage не вернул — NULL (стоимость тогда None/0).

        budget_counters.est_cost_amount добирается upsert'ом за день попытки:
        строку дня создаём и при неиспользованном суточном лимите
        (daily_budget=0), чтобы суммарная стоимость вела учёт всегда.
        """
        now = self.now()
        now_s = _iso(now)
        day_key = now.date().isoformat()
        self.init()
        with self._lock:
            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO api_usage(ts_utc, visitor_id, session_id, model, op_type, "
                    "input_tokens, output_tokens, cost_currency, cost_amount, duration_ms, "
                    "result, error_kind) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (now_s, visitor_id, session_id, model, op_type, input_tokens,
                     output_tokens, cost_currency, cost_amount, duration_ms,
                     result, error_kind),
                )
                # Ревью (DS): 0.0 также должен попадать в учёт стоимости.
                if cost_amount is not None:
                    conn.execute(
                        "INSERT INTO budget_counters(day, used_calls, est_cost_amount, "
                        "est_cost_currency) VALUES(?, 0, ?, ?) "
                        "ON CONFLICT(day) DO UPDATE SET "
                        "est_cost_amount = COALESCE(est_cost_amount, 0) + ?, "
                        "est_cost_currency = ?",
                        (day_key, cost_amount, cost_currency, cost_amount, cost_currency),
                    )
                conn.execute("COMMIT")
            except Exception:
                _rollback_guard(conn)
                raise

    def begin_ai_concurrent(self, limit: int) -> bool:
        """Счётчик одновременных вызовов модели (этап 4). True — в-flight-слот
        получен; False — лимит DEMO_MAX_CONCURRENT_AI исчерпан (квота демо не
        списывается — вызов пока не начат).

        Счётчик — в памяти процесса под тем же RLock (проще kv-строки): процесс
        всегда один (uvicorn без workers), а рестарт корректно «забывает»
        застрявшие in-flight запросы — зависший счётчик не переживает краха,
        self-healing без ручной очистки.
        """
        if limit <= 0:
            return True
        self.init()
        with self._lock:
            if self._ai_inflight >= limit:
                return False
            self._ai_inflight += 1
            return True

    def end_ai_concurrent(self) -> None:
        """Отдаёт in-flight-слот (обязательно в finally, включая ранние return)."""
        with self._lock:
            self._ai_inflight = max(self._ai_inflight - 1, 0)

    def get_demo_session(self, session_id: str) -> sqlite3.Row | None:
        self.init()
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM demo_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()

    def is_session_expired(self, session_id: str) -> bool:
        """Истина, если демо-сессия существует и истекла (fail-closed, ревью #12:
        битая метка считается истёкшей).

        'restored' НЕ исключается: restore_admin выставляет свежий expires_at
        (админ-грант не бессрочен), переоткрытие при первом резерве обновит TTL.
        """
        row = self.get_demo_session(session_id)
        if row is None:
            return False
        return row_is_expired(row, self.now())

    def finish_expired_sessions(self) -> int:
        """Помечает истёкшие демо-сессии finished (реестр visitors НЕ трогается).

        Ревью #15: 'blocked' помечается вместе с живыми статусами — сессия всё
        равно умирает по TTL, блокировка админа остаётся фактом о visitor'е
        (audit/events), а не о живой сессии; limit_reached НЕ меняется — факт
        исчерпания квоты сохраняется навсегда. Вызывается очисткой (run_cleanup);
        удаление файлов/чатов demo_used не восстанавливает — бесплатный доступ
        не возвращается.
        """
        now_s = _iso(self.now())
        self.init()
        with self._lock:
            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                cursor = conn.execute(
                    "UPDATE demo_sessions SET status = 'finished', finished_at = ? "
                    "WHERE expires_at IS NOT NULL AND expires_at < ? "
                    "AND status IN ('started','document_loaded','processing','blocked')",
                    (now_s, now_s),
                )
                conn.execute("COMMIT")
                return cursor.rowcount
            except Exception:
                _rollback_guard(conn)
                raise

    # --- Чтение ---

    def get_visitor(self, visitor_id: str) -> sqlite3.Row | None:
        self.init()
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM visitors WHERE visitor_id = ?", (visitor_id,)
            ).fetchone()

    def query_one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        """Точечное чтение для тестов и админ-скриптов."""
        self.init()
        with self._lock:
            return self.conn.execute(sql, params).fetchone()

    def query_all(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        """Чтение нескольких строк (аналитика этапа 5, тесты, админ-скрипты)."""
        self.init()
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    # --- Этап 5: события и ретеншн аналитики ---

    def insert_event(
        self,
        *,
        ts_utc: str,
        ts_local: str,
        category: str,
        name: str,
        visitor_id: str | None,
        session_id: str | None,
        meta_json: str | None,
    ) -> None:
        """Пишет строку events (запись в таблицы — только через методы Store).

        Без явного BEGIN (ревью этапа 5 #9): одиночный INSERT при
        isolation_level=None атомарен сам по себе (автокоммит), а BEGIN
        IMMEDIATE внутри чужой открытой транзакции того же коннекта падал бы
        («cannot start a transaction»). Если вызов случится ВНУТРИ чужой
        транзакции — INSERT войдёт в неё и закоммитится её COMMIT'ом; откат
        той транзакции откатит и событие, что корректно.
        """
        self.init()
        with self._lock:
            self.conn.execute(
                "INSERT INTO events(ts_utc, ts_local, category, name, visitor_id, "
                "session_id, meta_json) VALUES(?, ?, ?, ?, ?, ?, ?)",
                (ts_utc, ts_local, category, name, visitor_id, session_id, meta_json),
            )

    def purge_analytics(self, ts_cutoff: str) -> dict[str, int]:
        """Ретеншн аналитики (этап 5): удаляет events и api_usage старше метки
        (ISO, лексикографическое сравнение со строками _iso формата корректно).

        Демонстрационные лимиты НЕ восстанавливаются: кворумы живут в
        visitors.demo_used/demo_sessions (не тронуты), суточные счётчики — в
        budget_counters (не тронут, история стоимостей), месячный счётчик
        (COUNT по api_usage текущего месяца) защищён РАУНД 3: clamp ВНУТРИ
        метода — cutoff зажимается до не моложе now-31 дней (месяц длится до
        31 дня; произвольный короткий cutoff через прямой вызов или будущий
        админ-скрипт больше не удалит записи живого месяца). 31 — нижняя
        граница и в cleanup_service.run_cleanup: clamp здесь — вторая линия
        обороны, не замена clamp'а в сервисе.
        """
        cutoff_dt = parse_iso(ts_cutoff)
        if cutoff_dt is None:
            raise ValueError(f"purge_analytics: некорректная метка cutoff: {ts_cutoff!r}")
        clamp_floor = self.now() - timedelta(days=31)
        effective_cut = min(cutoff_dt, clamp_floor).isoformat(timespec="seconds")
        self.init()
        with self._lock:
            conn = self.conn
            outer = conn.in_transaction
            if outer:
                # Ревью #9: вызов внутри чужой транзакции — SAVEPOINT вместо
                # BEGIN IMMEDIATE; атомарность пары DELETE сохраняется.
                conn.execute("SAVEPOINT purge_analytics_sp")
            else:
                conn.execute("BEGIN IMMEDIATE")
            try:
                deleted_events = conn.execute(
                    "DELETE FROM events WHERE ts_utc < ?", (effective_cut,)
                ).rowcount
                deleted_usage = conn.execute(
                    "DELETE FROM api_usage WHERE ts_utc < ?", (effective_cut,)
                ).rowcount
                if outer:
                    conn.execute("RELEASE SAVEPOINT purge_analytics_sp")
                else:
                    conn.execute("COMMIT")
            except Exception:
                if outer:
                    conn.execute("ROLLBACK TO SAVEPOINT purge_analytics_sp")
                    conn.execute("RELEASE SAVEPOINT purge_analytics_sp")
                else:
                    _rollback_guard(conn)
                raise
        return {"events": deleted_events, "api_usage": deleted_usage}


    # --- Этап 7: заявки (leads) ---

    def insert_lead(
        self,
        *,
        lead_type: str,
        contact: str,
        comment: str = "",
        page_source: str = "landing",
        visitor_id: str,
    ) -> str:
        """Пишет одну заявку в leads; возвращает вердикт для роута:
        "inserted" — записана; "duplicate" — тот же contact+type за окно
        LEAD_DUPLICATE_WINDOW_HOURS уже есть (тихий дубликат, ничего
        не пишется); "rate_limited" — превышен лимит
        LEAD_RATE_LIMIT_PER_HOUR попыток за окно LEAD_RATE_WINDOW_HOURS
        на visitor_id (окна НЕ связаны: смена дубль-окна не меняет лимит —
        ревью GLM-7 п.1).

        visitor_id ОБЯЗАТЕЛЕН (ревью GLM-7 п.2): без идентичности лимит
        бессилен — заявка отклоняется ValueError'ом; роут обязан вычислить
        visitor_id до вызова и сам показать отказ посетителю. lead_type
        проверяется на enum (ревью п.6) — CHECK-constraint ловит недобросовестный
        вызов, ValueError ловит его раньше с понятной ошибкой.

        Всё — в одной транзакции по конвенции Store (BEGIN IMMEDIATE /
        SAVEPOINT при чужой внешней, rollback-guard, ревью п.3): счётчик
        kv и INSERT не могут «висеть» в открытой транзакции при сбое.
        Счётчик попыток — kv_settings
        ("lead_attempts:<visitor_id>", JSON-список меток ISO под окно):
        проще отдельной таблицы, visitor_id — HMAC-псевдоним (ПД нет);
        счётчик инкрементируется на КАЖДУЮ попытку, прошедшую проверку
        лимита (включая дубли); опустошённый prune'ом список удаляется
        (не копит «[]»-мусор, ревью п.9).
        """
        if lead_type not in _LEAD_TYPES_ALLOWED:
            raise ValueError(f"insert_lead: недопустимый тип заявки: {lead_type!r}")
        if not visitor_id or not visitor_id.strip():
            raise ValueError("insert_lead: visitor_id обязателен — без identity лимит бессилен.")
        contact = contact.strip()  # ревью п.8: до валидации/дедупа
        self.init()
        with self._lock:
            conn = self.conn
            outer = conn.in_transaction
            if outer:
                # Ревью п.3: как purge_analytics — SAVEPOINT вместо BEGIN,
                # чужая внешняя транзакция не нарушается.
                conn.execute("SAVEPOINT insert_lead_sp")
                commit = lambda: conn.execute("RELEASE SAVEPOINT insert_lead_sp")  # noqa: E731
                rollback = lambda: (  # noqa: E731
                    conn.execute("ROLLBACK TO SAVEPOINT insert_lead_sp"),
                    conn.execute("RELEASE SAVEPOINT insert_lead_sp"),
                )
            else:
                conn.execute("BEGIN IMMEDIATE")
                commit = lambda: conn.execute("COMMIT")  # noqa: E731
                rollback = lambda: _rollback_guard(conn)  # noqa: E731
            now_dt = self.now()
            now_s = now_dt.isoformat(timespec="seconds")
            rate_cutoff = (
                now_dt - timedelta(hours=LEAD_RATE_WINDOW_HOURS)
            ).isoformat(timespec="seconds")
            duplicate_cutoff = (
                now_dt - timedelta(hours=LEAD_DUPLICATE_WINDOW_HOURS)
            ).isoformat(timespec="seconds")
            try:
                # Лимит попыток: prune до своего окна, проверка, инкремент.
                key = "lead_attempts:" + visitor_id
                raw = conn.execute(
                    "SELECT value FROM kv_settings WHERE key = ?", (key,)
                ).fetchone()
                try:
                    attempts = json.loads(raw["value"]) if raw else []
                except (ValueError, TypeError):  # ревью п.7
                    attempts = []  # повреждённое значение — счётчик заново
                if not isinstance(attempts, list):
                    attempts = []
                attempts = [t for t in attempts if isinstance(t, str) and t >= rate_cutoff]
                if len(attempts) >= LEAD_RATE_LIMIT_PER_HOUR:
                    commit()
                    return "rate_limited"
                if not attempts:
                    conn.execute("DELETE FROM kv_settings WHERE key = ?", (key,))
                attempts.append(now_s)
                conn.execute(
                    "INSERT INTO kv_settings(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, json.dumps(attempts)),
                )
                # Дубль: тот же contact+type за своё окно.
                duplicate = conn.execute(
                    "SELECT 1 FROM leads WHERE type = ? AND lower(contact) = lower(?) "
                    "AND ts_utc >= ? LIMIT 1",
                    (lead_type, contact, duplicate_cutoff),
                ).fetchone()
                if duplicate:
                    commit()
                    return "duplicate"
                conn.execute(
                    "INSERT INTO leads(ts_utc, type, contact, comment, page_source, status) "
                    "VALUES(?, ?, ?, ?, ?, 'new')",
                    (now_s, lead_type, contact, comment, page_source),
                )
            except Exception:
                rollback()
                raise
            commit()
            return "inserted"

    # --- Этап 9: админ-панель ---

    ADMIN_LEAD_STATUSES = ("new", "in_progress", "done")

    def update_lead_admin(
        self,
        lead_id: int,
        *,
        status: str,
        admin_note: str = "",
        actor: str = "admin",
    ) -> bool:
        """Меняет статус/admin_note заявки с записью в admin_audit.

        status — enum ADMIN_LEAD_STATUSES (ValueError раньше CHECK-таблицы);
        возвращает False, если заявки с таким id нет (аудит тогда не пишется).
        """
        if status not in Store.ADMIN_LEAD_STATUSES:
            raise ValueError(f"update_lead_admin: недопустимый статус: {status!r}")
        now_s = _iso(self.now())
        self.init()
        with self._lock:
            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                cursor = conn.execute(
                    "UPDATE leads SET status = ?, admin_note = ? WHERE id = ?",
                    (status, admin_note, lead_id),
                )
                found = cursor.rowcount == 1
                if found:
                    conn.execute(
                        "INSERT INTO admin_audit(at, actor, action, details) "
                        "VALUES(?, ?, ?, ?)",
                        (now_s, actor, "lead_status", f"lead_id={lead_id} status={status}"),
                    )
                conn.execute("COMMIT")
                return found
            except Exception:
                _rollback_guard(conn)
                raise

    def admin_auth_gate(
        self,
        ip: str,
        *,
        record_failure: bool,
        max_attempts: int,
        window_hours: int = 1,
    ) -> int:
        """Атомарный гейт перебора админки (этап 9, финальный раунд ревью).

        За одну транзакцию (BEGIN IMMEDIATE): чистит устаревшие ключи перебора
        (все метки старше 2 ч — kv не растёт бесконечно от спуфинга), считает
        неудачи за окно и, при record_failure=True, дописывает неудачу в ЭТОЙ
        ЖЕ транзакции — check+append атомарны, workers>1 безопасны.
        Ключ — sha256(ip): адрес не пишется в kv (политика «IP не хранится»),
        хранить его не нужен и после 2 ч записи всё равно удаляются.

        Возвращает число неудач после возможной записи.
        """
        now_dt = self.now()
        now_s = _iso(now_dt)
        window_cutoff = _iso(now_dt - timedelta(hours=max(1, window_hours)))
        stale_cutoff = _iso(now_dt - timedelta(hours=2))
        key = "admin_auth_fail:" + hashlib.sha256((ip or "?").encode("utf-8")).hexdigest()
        self.init()
        with self._lock:
            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                # Чистка устаревших записей (ревью, низкая: против роста kv).
                for stale in conn.execute(
                    "SELECT key, value FROM kv_settings WHERE key LIKE 'admin_auth_fail:%'"
                ).fetchall():
                    try:
                        attempts = json.loads(stale["value"])
                    except (ValueError, TypeError):
                        attempts = []
                    if not isinstance(attempts, list):
                        attempts = []
                    alive = [t for t in attempts if isinstance(t, str) and t >= stale_cutoff]
                    if not alive:
                        conn.execute("DELETE FROM kv_settings WHERE key = ?", (stale["key"],))
                    elif len(alive) != len(attempts):
                        conn.execute(
                            "INSERT INTO kv_settings(key, value) VALUES(?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                            (stale["key"], json.dumps(alive)),
                        )
                # Нынешний счётчик + возможная запись — атомарно.
                raw = conn.execute(
                    "SELECT value FROM kv_settings WHERE key = ?", (key,)
                ).fetchone()
                try:
                    attempts = json.loads(raw["value"]) if raw else []
                except (ValueError, TypeError):
                    attempts = []
                if not isinstance(attempts, list):
                    attempts = []
                attempts = [t for t in attempts if isinstance(t, str) and t >= window_cutoff]
                count = len(attempts)
                if record_failure and count < max_attempts:
                    attempts.append(now_s)
                    conn.execute(
                        "INSERT INTO kv_settings(key, value) VALUES(?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, json.dumps(attempts)),
                    )
                    count += 1
                conn.execute("COMMIT")
                return count
            except Exception:
                _rollback_guard(conn)
                raise

    def clear_admin_auth_failures(self, ip: str) -> None:
        """Сбрасывает счётчик неудач админ-логина (успешный вход); ключ — sha256(ip)."""
        key = "admin_auth_fail:" + hashlib.sha256((ip or "?").encode("utf-8")).hexdigest()
        self.init()
        with self._lock:
            self.conn.execute("DELETE FROM kv_settings WHERE key = ?", (key,))


_store: Store | None = None


def get_store() -> Store:
    """Модульный синглтон приложения (аналогично session_secret)."""
    global _store
    if _store is None:
        _store = Store()
        _store.init()
    return _store
