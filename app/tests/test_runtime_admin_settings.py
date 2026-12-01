from datetime import timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import Base, BotSetting, Payment, User, UserAdState, utc_now


async def _memory_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


@pytest.mark.asyncio
async def test_first_purchase_bonus_uses_admin_runtime_setting():
    from app.services import apply_successful_payment, describe_purchase_bonuses

    engine, Session = await _memory_session()
    async with Session() as session:
        user = User(telegram_id=87001, balance=Decimal("0"))
        session.add(user)
        await session.flush()
        session.add_all([
            BotSetting(key="first_purchase_daily_bonus", value="27.5"),
            Payment(
                user_id=user.id,
                payload="runtime_bonus_test",
                stars_amount=1,
                coins_amount=Decimal("5"),
                status="pending",
            ),
        ])
        await session.commit()

        _, credited = await apply_successful_payment(session, "runtime_bonus_test")
        assert credited == Decimal("32.50")
        assert await describe_purchase_bonuses(session, 5, 1.0, True) == (
            " Бонус: +27.5 за первую покупку дня. Итого ≈ 32 монет."
        )

    await engine.dispose()


@pytest.mark.asyncio
async def test_low_balance_hint_uses_admin_threshold_and_interval_settings():
    from app.services import should_show_low_balance_hint

    engine, Session = await _memory_session()
    async with Session() as session:
        user = User(telegram_id=87002, balance=Decimal("50"))
        session.add(user)
        await session.flush()
        session.add_all([
            BotSetting(key="smart_ad_low_balance_threshold", value="100"),
            BotSetting(key="smart_ad_low_balance_hint_interval", value="10"),
            UserAdState(
                user_id=user.id,
                last_low_balance_hint_at=utc_now() - timedelta(minutes=5),
            ),
        ])
        await session.commit()

        # Balance 50 is low relative to the configured threshold 100, but only
        # five minutes have elapsed, so a ten-minute interval suppresses it.
        assert await should_show_low_balance_hint(session, user) is False

        interval = await session.get(BotSetting, "smart_ad_low_balance_hint_interval")
        interval.value = "1"
        await session.commit()
        assert await should_show_low_balance_hint(session, user) is True

    await engine.dispose()


def test_admin_settings_explain_values_and_validate_inputs():
    from app.admin_handlers import (
        _ADMIN_SETTING_GUIDES,
        _parse_admin_setting_value,
        _setting_guide,
    )

    import re
    from pathlib import Path

    source = Path(__file__).parents[1].joinpath("admin_handlers.py").read_text()
    editable_keys = set(re.findall(r'settings_edit:([A-Za-z0-9_]+)', source))
    assert editable_keys <= set(_ADMIN_SETTING_GUIDES)

    label, explanation, example = _setting_guide("vip_price_rub")
    assert label == "Цена VIP за рубли"
    assert "30 дней" in explanation
    assert example == "375"

    assert _parse_admin_setting_value("rub_to_coins_rate", "0,25") == ("0.25", None)
    assert _parse_admin_setting_value("vip_price_rub", "500") == ("500", None)
    assert _parse_admin_setting_value("vip_price_rub", "500.5") == (None, "integer")
    assert _parse_admin_setting_value("smart_ad_video_chance", "1.1") == (None, "range")
    assert _parse_admin_setting_value("daily_bonus_cap", "0") == ("0", None)


@pytest.mark.asyncio
async def test_lottery_draw_wait_uses_imported_seconds_per_ball(monkeypatch):
    import app.main as main
    from app.config import LOTTERY_SECONDS_PER_BALL

    sleep = AsyncMock()
    monkeypatch.setattr(main.asyncio, "sleep", sleep)
    monkeypatch.setattr(main, "draw_next_lottery_number", AsyncMock(return_value=None))
    monkeypatch.setattr(main, "settle_lottery_round", AsyncMock(return_value={"tickets": 0}))
    monkeypatch.setattr(main, "notify_lottery_results", AsyncMock())

    round_obj = SimpleNamespace(drawn_numbers="1", numbers_per_ticket=2, id=100)
    result = await main._finish_lottery_draw(
        None, None, round_obj, main.asyncio.Event(), realtime=True
    )

    assert result is True
    sleep.assert_awaited_once_with(LOTTERY_SECONDS_PER_BALL)
