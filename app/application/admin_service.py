"""Admin authorization: environment admins (immutable) plus DB-managed admins."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from app.application.errors import NotFoundError, ValidationError
from app.application.events import EventLogger
from app.config import Settings
from app.domain.enums import EventType
from app.domain.timeutils import utcnow
from app.infrastructure.db import repositories as repo


@dataclass(frozen=True)
class AdminInfo:
    chat_id: int
    source: str  # "env" (primary, from ADMIN_CHAT_IDS) or "db"


class AdminService:
    def __init__(
        self, env: Settings, session_factory: sessionmaker[Session], events: EventLogger
    ) -> None:
        self._env = env
        self._session_factory = session_factory
        self._events = events

    def env_admin_ids(self) -> list[int]:
        return list(self._env.admin_ids)

    def is_admin(self, chat_id: int | None, user_id: int | None = None) -> bool:
        """Admins are recognised by chat id or user id, from ENV or the DB table."""
        candidates = {int(value) for value in (chat_id, user_id) if value is not None}
        if not candidates:
            return False
        if candidates & set(self.env_admin_ids()):
            return True
        with self._session_factory() as session:
            for candidate in candidates:
                if repo.get_db_admin(session, candidate) is not None:
                    return True
        return False

    def all_admin_ids(self) -> list[int]:
        """Every admin chat id (ENV + DB), de-duplicated, for notifications."""
        with self._session_factory() as session:
            db_ids = [admin.chat_id for admin in repo.list_db_admins(session)]
        return list(dict.fromkeys([*self.env_admin_ids(), *db_ids]))

    def list_admins(self) -> list[AdminInfo]:
        with self._session_factory() as session:
            db_ids = [admin.chat_id for admin in repo.list_db_admins(session)]
        env_set = set(self.env_admin_ids())
        infos = [AdminInfo(chat_id=cid, source="env") for cid in self.env_admin_ids()]
        infos.extend(AdminInfo(chat_id=cid, source="db") for cid in db_ids if cid not in env_set)
        return infos

    def add_admin(self, chat_id: int, *, actor: int | str) -> None:
        if chat_id in set(self.env_admin_ids()):
            raise ValidationError("این شناسه از قبل به‌عنوان ادمین اصلی (ENV) تعریف شده است.")
        with self._session_factory() as session:
            if repo.get_db_admin(session, chat_id) is not None:
                raise ValidationError("این کاربر از قبل ادمین است.")
            now = utcnow()
            repo.add_db_admin(session, chat_id, actor if isinstance(actor, int) else None, now)
            repo.record_event(
                session,
                event_type=EventType.ADMIN_ADDED.value,
                message=f"ادمین جدید اضافه شد: {chat_id}",
                actor=str(actor),
                payload={"chat_id": chat_id},
                created_at=now,
            )
            session.commit()
        self._events.log(EventType.ADMIN_ADDED.value, f"admin added: {chat_id}", actor=actor)

    def remove_admin(self, chat_id: int, *, actor: int | str) -> None:
        if chat_id in set(self.env_admin_ids()):
            raise ValidationError("ادمین اصلی (تعریف‌شده در ENV) قابل حذف نیست.")
        with self._session_factory() as session:
            admin = repo.get_db_admin(session, chat_id)
            if admin is None:
                raise NotFoundError("این کاربر در فهرست ادمین‌ها نیست.")
            session.delete(admin)
            now = utcnow()
            repo.record_event(
                session,
                event_type=EventType.ADMIN_REMOVED.value,
                message=f"ادمین حذف شد: {chat_id}",
                actor=str(actor),
                payload={"chat_id": chat_id},
                created_at=now,
            )
            session.commit()
        self._events.log(EventType.ADMIN_REMOVED.value, f"admin removed: {chat_id}", actor=actor)
