"""Автоматическая очистка пользовательских данных старше CLEANUP_TTL_HOURS (этап 3).

Удаляет uploads/<file_id>(_*).json + метаданные, outputs/{file_id}__* и
storage/chats/*.json по меткам времени; истёкшие демо-сессии помечаются
finished. Реестр (visitors.demo_used, записи demo_sessions) не восстанавливается:
бесплатный доступ не возвращается.

Правило SQLite (зафиксировано в САММАРИ): восстановление БД — ТОЛЬКО при
остановленном приложении; очистка работает поверх живого Store (lock) и файлов —
идемпотентно, безопасна при перезапуске.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from app.core.store import Store, parse_iso

logger = logging.getLogger(__name__)


@dataclass
class CleanupStats:
    """Сколько удалено за прогон (для INFO-лога и тестов)."""
    uploads: int = 0
    outputs: int = 0
    chats: int = 0
    sessions_finished: int = 0
    # Этап 5: ретеншн аналитики (events/api_usage старше 90 дней).
    events_deleted: int = 0
    api_usage_deleted: int = 0

    @property
    def total(self) -> int:
        return self.uploads + self.outputs + self.chats


def _file_mtime(path: Path, now: datetime) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=now.tzinfo)
    except OSError:
        return None


def _is_file_fresh(path: Path, now: datetime, threshold: datetime) -> bool:
    """Свежий mtime: файл пишется прямо сейчас — не трогаем (защита активных операций)."""
    mtime = _file_mtime(path, now)
    return mtime is not None and mtime > threshold


def _safe_unlink(path: Path) -> bool:
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError:
        logger.warning("Очистка: не удалось удалить %s", path, exc_info=True)
        return False


def _metadata_timestamp(meta_path: Path) -> datetime | None:
    """created_at/uploaded метаданных; битый JSON — None (решает mtime)."""
    try:
        payload = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(payload, dict):
        return parse_iso(payload.get("created_at", ""))
    return None


def _metadata_field(meta_path: Path, field: str) -> str | None:
    """Поле метаданных; битый JSON — None."""
    try:
        payload = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(payload, dict):
        value = payload.get(field)
        return str(value) if value else None
    return None


def _chat_timestamp(chat_path: Path) -> datetime | None:
    try:
        payload = json.loads(chat_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(payload, dict):
        return parse_iso(payload.get("updated_at", ""))
    return None


def _looks_like_file_id(stem: str) -> bool:
    return len(stem) == 32 and all(c in "0123456789abcdef" for c in stem)


def _payload_candidates(upload_dir: Path, file_id: str, saved_name: str | None) -> list[Path]:
    """Кандидаты payload: saved_name из метаданных с проверкой (ревью #8 —
    без path traversal и только внутрь upload_dir), плюс glob по file_id."""
    candidates: list[Path] = []
    if saved_name:
        if (
            saved_name.startswith(f"{file_id}_")
            and Path(saved_name).name == saved_name
            and "/" not in saved_name
            and "\\" not in saved_name
            and saved_name not in (".", "..")
        ):
            candidate = upload_dir / saved_name
            if candidate.resolve().parent == upload_dir.resolve():
                candidates.append(candidate)
    candidates += list(upload_dir.glob(f"{file_id}_*"))
    return candidates


def _clean_uploads(
    upload_dir: Path,
    output_dir: Path,
    now: datetime,
    threshold: datetime,
) -> tuple[int, int]:
    """Удаляет старые загрузки; возвращает (удалено payload+meta, удалено outputs)."""
    removed, removed_outputs = 0, 0
    if not upload_dir.exists():
        return removed, removed_outputs
    for meta_path in sorted(upload_dir.glob("*.json")):
        file_id = meta_path.stem
        if not _looks_like_file_id(file_id):
            continue  # не метаданные (например, payload пользователя *.json)
        created = _metadata_timestamp(meta_path)
        mtime = _file_mtime(meta_path, now)
        marker = created or mtime
        if marker is None or marker > threshold:
            continue  # не старше порога — не трогаем
        saved_name = _metadata_field(meta_path, "saved_name")
        candidates = _payload_candidates(upload_dir, file_id, saved_name)
        artifacts = list(output_dir.glob(f"{file_id}__*")) if output_dir.exists() else []
        # Защита записи: свежее mtime любого файла набора — пропустить целиком.
        if any(_is_file_fresh(p, now, threshold) for p in [meta_path, *candidates, *artifacts]):
            continue
        removed_file = False
        if _safe_unlink(meta_path):
            removed_file = True
        for candidate in candidates:
            if candidate.exists() and _safe_unlink(candidate):
                removed_file = True
        if removed_file:
            removed += 1
        for artifact in artifacts:
            if _safe_unlink(artifact):
                removed_outputs += 1
    return removed, removed_outputs


def _clean_orphans(
    upload_dir: Path,
    output_dir: Path,
    now: datetime,
    threshold: datetime,
) -> tuple[int, int]:
    """Осиротевшие файлы (ревью #10): payload "{32hex}_*" без метаданных и
    артефакты "{32hex}__*" без метаданных — по старому mtime. Возвращает
    (удалено payload, удалено artifact)."""
    removed_payload, removed_outputs = 0, 0
    upload_exists, output_exists = upload_dir.exists(), output_dir.exists()
    if not upload_exists and not output_exists:
        return 0, 0
    if upload_exists:
        for path in sorted(upload_dir.iterdir()):
            if not path.is_file():
                continue
            base = path.stem.split("_", 1)[0]
            if not _looks_like_file_id(base):
                continue
            # Ревью (раунд 3, п. 6): осиротевший payload "{32hex}_*.json" —
            # файл пользователя (мета удалена), а не метаданные; мета —
            # стем ровно file_id, её ведёт основной проход.
            if path.suffix == ".json" and _looks_like_file_id(path.stem):
                continue
            if (upload_dir / f"{base}.json").exists():
                continue  # метаданные живы — их ведёт основной проход
            mtime = _file_mtime(path, now)
            if mtime is None or mtime > threshold:
                continue
            if _safe_unlink(path):
                removed_payload += 1
    if output_exists:
        for artifact in sorted(output_dir.iterdir()):
            if not artifact.is_file():
                continue
            stem = artifact.name.split("__", 1)[0]
            if not _looks_like_file_id(stem) or "__" not in artifact.name:
                continue
            if (upload_dir / f"{stem}.json").exists():
                continue
            mtime = _file_mtime(artifact, now)
            if mtime is None or mtime > threshold:
                continue
            if _safe_unlink(artifact):
                removed_outputs += 1
    return removed_payload, removed_outputs


def _clean_chats(chat_dir: Path, now: datetime, threshold: datetime) -> int:
    """Удаляет чаты с updated_at старше порога; свежий mtime — пропустить."""
    removed = 0
    if not chat_dir.exists():
        return removed
    for chat_path in sorted(chat_dir.glob("*.json")):
        if len(chat_path.stem) != 32:
            continue
        if _is_file_fresh(chat_path, now, threshold):
            continue
        stamp = _chat_timestamp(chat_path)
        mtime = _file_mtime(chat_path, now)
        marker = stamp or mtime
        if marker is None or marker > threshold:
            continue
        if _safe_unlink(chat_path):
            removed += 1
    return removed


def run_cleanup(
    store: Store,
    upload_dir: Path,
    output_dir: Path,
    chat_dir: Path,
    ttl_hours: int,
    analytics_retention_days: int = 90,
) -> CleanupStats:
    """Один идемпотентный прогон очистки; время — единый инъекционный clock Store.

    Этап 5: ретеншн внутренней аналитики — events и api_usage старше
    ANALYTICS_RETENTION_DAYS=90 дней удаляются; budget_counters (история
    стоимостей) и кворумы (visitors/demo_sessions) НЕ трогаются — очистка не
    восстанавливает демо-лимиты. analytics_retention_days <= 0 — ретеншн выключен.

    Критично (ревью этапа 5 #1): месячный стоп-кран = COUNT(api_usage) за месяц,
    месяц длится до 31 дня — ретеншн МЕНЬШЕ 31 дня удалял бы записи живого месяца
    и разрешал новые вызовы (лимит «восстанавливался» бы очисткой). Поэтому
    effective = max(31, retention_days): значение в настройках не пересчитывается,
    зажимается на границе прогона очистки.
    """
    now: datetime = store.now()
    ttl_hours = max(1, int(ttl_hours))
    threshold = now - timedelta(hours=ttl_hours)
    stats = CleanupStats()
    # Свежий mtime — защита записи: файл, тронутый позже порога, не удаляется
    # даже если метка времени старше (конкурентная запись не пострадает).
    stats.uploads, stats.outputs = _clean_uploads(upload_dir, output_dir, now, threshold)
    orphan_payload, orphan_outputs = _clean_orphans(upload_dir, output_dir, now, threshold)
    stats.uploads += orphan_payload
    stats.outputs += orphan_outputs
    stats.chats = _clean_chats(chat_dir, now, threshold)
    stats.sessions_finished = store.finish_expired_sessions()
    retention_days = int(analytics_retention_days)
    if retention_days > 0:
        # Clamp снизу (ревью #1): 1..30 дней вели бы себя как 31.
        retention_days = max(31, retention_days)
        cutoff = (now - timedelta(days=retention_days)).isoformat(timespec="seconds")
        purged = store.purge_analytics(cutoff)
        stats.events_deleted = purged["events"]
        stats.api_usage_deleted = purged["api_usage"]
    if stats.total or stats.sessions_finished:
        logger.info(
            "Очистка данных (TTL %d ч): удалено uploads=%d (осиротевших=%d) outputs=%d "
            "(осиротевших=%d) chats=%d, истёкших сессий помечено finished=%d",
            ttl_hours,
            stats.uploads,
            orphan_payload,
            stats.outputs,
            orphan_outputs,
            stats.chats,
            stats.sessions_finished,
        )
    if retention_days > 0 and (stats.events_deleted or stats.api_usage_deleted):
        logger.info(
            "Ретеншн аналитики (%d дней): удалено events=%d api_usage=%d "
            "(budget_counters/visitors/demo_sessions не тронуты — лимиты не восстанавливаются)",
            retention_days,
            stats.events_deleted,
            stats.api_usage_deleted,
        )
    return stats
