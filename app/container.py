"""Dependency wiring: builds all services and the bot router from Settings."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.application.admin_service import AdminService
from app.application.alert_service import AlertService
from app.application.events import EventLogger
from app.application.notification_service import NotificationService
from app.application.price_service import PriceService
from app.application.settings_service import SettingsService
from app.config import Settings
from app.domain.timeutils import utcnow
from app.infrastructure.bale.client import BaleClient
from app.infrastructure.db.session import make_engine, make_session_factory
from app.infrastructure.price_sources.base import PriceSource
from app.infrastructure.price_sources.registry import build_sources
from app.interfaces.bot.router import BotRouter
from app.interfaces.bot.templates import TemplateMessageBuilder


@dataclass
class Container:
    env: Settings
    engine: Engine
    session_factory: sessionmaker[Session]
    events: EventLogger
    settings: SettingsService
    admins: AdminService
    bale: BaleClient
    notifier: NotificationService
    sources: dict[str, PriceSource]
    prices: PriceService
    alerts: AlertService
    router: BotRouter
    clock: object = utcnow

    def now(self) -> datetime:
        return self.clock()  # type: ignore[operator]


def build_container(
    env: Settings,
    *,
    engine: Engine | None = None,
    bale: BaleClient | None = None,
    sources: dict[str, PriceSource] | None = None,
    clock=utcnow,
    monotonic=None,
    sleeper=None,
) -> Container:
    """Wire everything together. Tests may inject fake Bale client / price sources."""
    engine = engine or make_engine(env.database_url)
    session_factory = make_session_factory(engine)
    events = EventLogger(session_factory)
    settings_service = SettingsService(env, session_factory, events)
    admin_service = AdminService(env, session_factory, events)
    bale_client = bale or BaleClient(env.bale_bot_token, env.bale_api_base_url)
    notifier = NotificationService(
        session_factory,
        bale_client,
        events,
        settings_service,
        admin_service,
        clock=clock,
        claim_timeout_sec=env.outbox_claim_timeout_sec,
    )
    price_sources = sources if sources is not None else build_sources(env)
    price_kwargs = {"notifier": notifier, "clock": clock}
    if sleeper is not None:
        price_kwargs["sleeper"] = sleeper
    prices = PriceService(
        price_sources, env, settings_service, session_factory, events, **price_kwargs
    )
    alerts = AlertService(
        session_factory,
        env,
        settings_service,
        events,
        prices,
        notifier,
        TemplateMessageBuilder(),
        clock=clock,
    )
    router = BotRouter(
        bale=bale_client,
        alert_service=alerts,
        price_service=prices,
        settings_service=settings_service,
        admin_service=admin_service,
        events=events,
        session_factory=session_factory,
        env=env,
        conversation_timeout_sec=env.conversation_timeout_sec,
        clock=clock,
        monotonic=monotonic,
        notifier=notifier,
    )
    return Container(
        env=env,
        engine=engine,
        session_factory=session_factory,
        events=events,
        settings=settings_service,
        admins=admin_service,
        bale=bale_client,
        notifier=notifier,
        sources=price_sources,
        prices=prices,
        alerts=alerts,
        router=router,
        clock=clock,
    )
