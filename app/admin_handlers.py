from app.i18n import current_language, t
from app.models import utc_now
import os
import asyncio
import contextlib
import json
from datetime import datetime, timezone, timedelta
from html import escape
from decimal import Decimal

from aiogram import Router, F
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import Command, CommandStart, CommandObject
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    Message, CallbackQuery,
    InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile
)
from sqlalchemy import select, func, text


from app.config import (
    ENABLE_AUTO_MODERATION,
    IS_SERVERLESS,
    REPORT_TIMEOUT_SECONDS,
)
from app.db import async_session
from app.models import (
    Base,
    User, Video, TrustedUploader, Event, ActiveSale,
    VideoReport, Offer,
    AdminPoll, AdminPollResponse, utc_now,
)
from app.services import (
    get_user, get_or_create_user, get_user_by_id, get_user_by_username, resolve_user_identifier,
    get_user_dossier, count_pending_videos, count_approved_videos, count_rejected_videos,
    get_next_pending_video, get_video_by_id, get_rejected_video, restore_rejected_video,
    approve_video, reject_video,
    get_admin_extended_stats, get_display_name, get_styled_display_name,
    get_recent_feedback, get_active_sale,
    approve_all_pending,
    get_pending_reports, dismiss_report, REPORT_REASONS,
    get_offer_moderation_counts, get_offers_for_admin, get_offer_by_id,
    moderate_offer, set_offer_active, get_offer_expires_at, offer_budget_remaining, to_decimal,
    normalize_telegram_url,
    adjust_balance_by_admin, AdminBalanceError, change_balance_atomic,
)
from app.keyboards import (
    admin_main_keyboard, moderation_keyboard,
    rejection_reason_keyboard, admin_after_action_keyboard,
    admin_db_keyboard, poll_answer_keyboard,
)
from app.logger import get_logger, log_info, log_warning
from app.reports import (
    ReportLimitError,
    ReportTimeoutError,
    build_all_users_reports_pdf,
    build_bot_report_pdf,
    build_user_report_pdf,
)
from app.utils.admin import check_admin, is_super_admin, _safe_edit

logger = get_logger(__name__)

router = Router()


def admin_panel_text() -> str:
    """Текст главной админ-панели с легендой разделов.

    Легенда дублирует группировку кнопок в `admin_main_keyboard`
    (модерация -> аудитория -> монетизация -> система), чтобы длинный
    список инлайн-кнопок читался как понятная структура, а не как свалка.
    """
    return t(
        '⚙️ <b>Панель администратора</b>\n\n'
        '🛡 <b>Контент</b> — очередь модерации, жалобы, доверенные авторы\n'
        '👥 <b>Аудитория</b> — пользователи, рассылки, опросы, обращения\n'
        '💰 <b>Деньги</b> — платежи, акции, офферы, события\n'
        '📈 <b>Система</b> — статистика, настройки, база данных\n\n'
        'Выбери раздел 👇'
    )

@router.message(Command("cancel"))
async def cmd_cancel_admin(message: Message, state: FSMContext):
    await state.clear()
    from app.keyboards import main_menu
    from app.services import get_user
    from app.user_handlers import is_any_admin
    from app.i18n import get_user_language, t
    async with async_session() as session:
        user = await get_user(session, message.from_user.id)
        admin_flag = is_any_admin(message.from_user.id, user)
        lang = get_user_language(user)
    await message.answer(
        t(lang, "cancel.aborted"),
        reply_markup=main_menu(is_admin=admin_flag, lang=lang),
    )


@router.message(CommandStart())
async def cmd_start_admin(message: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    from app.user_handlers import cmd_start
    await cmd_start(message, command, state)


# =========================
# STATES
# =========================
class AdminUserState(StatesGroup):
    waiting_user_id = State()
    waiting_coins_amount = State()
    waiting_card_rub = State()
    waiting_card_confirm = State()
    waiting_message_text = State()
    waiting_dossier_id = State()
    waiting_new_nickname = State()
    waiting_user_search = State()


class ModerationRejectState(StatesGroup):
    waiting_comment = State()


class AdminVideoSearchState(StatesGroup):
    waiting_video_id = State()


class AdminManageState(StatesGroup):
    waiting_new_admin = State()
    waiting_remove_admin = State()


class CuratorAssignState(StatesGroup):
    waiting_identifier = State()


class AdminBroadcastState(StatesGroup):
    waiting_text = State()


class AdminNicknameState(StatesGroup):
    waiting_user_id = State()
    waiting_new_nick = State()


class AdminOfferCreateState(StatesGroup):
    waiting_title = State()
    waiting_description = State()
    waiting_url = State()
    waiting_reward_preview = State()
    waiting_reward_final = State()
    waiting_penalty = State()
    waiting_duration = State()


class TrustedUploaderState(StatesGroup):
    waiting_add = State()
    waiting_remove = State()


class SaleState(StatesGroup):
    waiting_percent = State()
    waiting_scope = State()
    waiting_duration = State()
    waiting_text = State()


class EventCreationState(StatesGroup):
    waiting_name = State()
    waiting_description = State()
    waiting_discount = State()
    waiting_duration = State()
    waiting_start = State()      # «сейчас» или дата старта (ДД.ММ[.ГГГГ])
    waiting_applies = State()
    waiting_image = State()      # опциональная картинка
    confirm = State()


class PromoRotationState(StatesGroup):
    """Редактирование пула авто-ротации промо-рассылок («📋 Авто-рассылки»)."""
    waiting_add_title = State()
    waiting_add_text = State()
    waiting_edit_title = State()
    waiting_edit_text = State()


class CardManualState(StatesGroup):
    """Начисление за перевод на карту через конвертер (RUB -> монеты)."""
    waiting_user = State()
    waiting_amount = State()
    waiting_confirm = State()


# Совместимость со старым именем (DonationAlerts удалён).
DAManualState = CardManualState


class AdminPollCreationState(StatesGroup):
    """Пошаговое создание опроса с фиксированной наградой."""
    waiting_question = State()
    waiting_options = State()


# =========================
# ADMIN PANEL
# =========================
@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext | None = None):
    if state:
        await state.clear()
    if not await check_admin(message.from_user.id):
        return
    sa = is_super_admin(message.from_user.id)
    await message.answer(
        admin_panel_text(),
        parse_mode="HTML",
        reply_markup=admin_main_keyboard(is_super=sa)
    )


@router.callback_query(F.data == "admin_center")
async def admin_center(callback: CallbackQuery, state: FSMContext | None = None):
    if state:
        await state.clear()
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    sa = is_super_admin(callback.from_user.id)
    await _safe_edit(
        callback,
        admin_panel_text(),
        parse_mode="HTML",
        reply_markup=admin_main_keyboard(is_super=sa)
    )
    await callback.answer()


@router.callback_query(F.data == "admin_back")
async def admin_back(callback: CallbackQuery):
    await admin_center(callback)


@router.callback_query(F.data == "admin_feedback_menu")
async def admin_feedback_menu(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return

    async with async_session() as session:
        feedback_items = await get_recent_feedback(session, limit=15)

    if not feedback_items:
        await callback.message.answer(
            t('💬 Обращений пока нет.'),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_center")]
            ]),
        )
        await callback.answer()
        return

    kind_name = {"bug": t('🐞 Баг'), "suggestion": t('💡 Идея'), "praise": t('❤️ Благодарность')}
    text_out = t('💬 <b>Последние обращения</b>\n\n')
    for item in feedback_items:
        preview = (item.text or "").strip().replace("\n", " ")[:140]
        text_out += f"#{item.id} {kind_name.get(item.kind, item.kind)}\nuser_id={item.user_id} | {item.created_at.strftime('%d.%m %H:%M')}\n{preview}\n\n"

    await callback.message.answer(text_out, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('🔄 Обновить'), callback_data="admin_feedback_menu")],
        [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_center")],
    ]))
    await callback.answer()


@router.callback_query(F.data == "admin_db_menu")
async def admin_db_menu(callback: CallbackQuery):
    if not is_super_admin(callback.from_user.id):
        await callback.answer()
        return
    table_labels = {"users": t('Пользователи'), "videos": t('Контент'), "offers": t('Офферы'), "events": t('События'), "balance_logs": t('Лог баланса')}
    all_tables = sorted(Base.metadata.tables.keys())
    tables = [(tbl, table_labels.get(tbl, tbl)) for tbl in all_tables]
    await _safe_edit(callback, t('🗄 <b>База данных</b>'), parse_mode="HTML", reply_markup=admin_db_keyboard(tables))
    await callback.answer()


@router.callback_query(F.data.startswith("db_open:"))
async def db_open(callback: CallbackQuery):
    if not is_super_admin(callback.from_user.id): return
    parts = callback.data.split(":")
    table_name = parts[1]
    offset = int(parts[2]) if len(parts) > 2 else 0
    page_size = 8

    # SQL injection protection: whitelist table names
    from app.models import Base
    allowed_tables = [mapper.class_.__tablename__ for mapper in Base.registry.mappers]
    if table_name not in allowed_tables:
        await callback.answer(t('Недопустимая таблица'), show_alert=True)
        return

    async with async_session() as session:
        try:
            total = (await session.execute(text(f'SELECT COUNT(*) FROM "{table_name}"'))).scalar_one()
            rows = (await session.execute(text(f'SELECT * FROM "{table_name}" ORDER BY 1 DESC LIMIT {page_size} OFFSET {offset}'))).mappings().all()
        except Exception as e:
            await callback.answer(t('Ошибка: {e}', e=e), show_alert=True)
            return

    body = ""
    for r in rows:
        body += f"<b>#{r.get('id','?')}</b> | {escape(str(dict(r))[:120])}\n\n"
    
    text_out = t('🗄 <b>{arg0}</b>\nВсего: {total}\n\n{arg2}', arg0=escape(table_name), total=total, arg2=body or t('Нет строк.'))
    
    nav = []
    if offset > 0: nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"db_open:{table_name}:{max(0, offset-page_size)}"))
    if offset + page_size < total: nav.append(InlineKeyboardButton(text="➡️", callback_data=f"db_open:{table_name}:{offset+page_size}"))
    
    kb = InlineKeyboardMarkup(inline_keyboard=[nav, [InlineKeyboardButton(text=t('📋 Список'), callback_data="admin_db_menu")]])
    await _safe_edit(callback, text_out, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


# =========================
# MODERATION
# =========================
@router.callback_query(F.data == "admin_queue_info")
async def cb_queue(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id): return
    async with async_session() as session:
        p, a, r = await count_pending_videos(session), await count_approved_videos(session), await count_rejected_videos(session)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('▶️ Начать модерацию'), callback_data="admin_get_pending")],
        [InlineKeyboardButton(text=t('🗄 Отклонённые ({r})', r=r), callback_data="admin_rejected:0")],
        [InlineKeyboardButton(text=t('🔎 Найти публикацию по #ID'), callback_data="admin_video_search")],
        [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_center")],
    ])
    await _safe_edit(callback, t('🛡 <b>Модерация</b>\n\n⏳ Ждут проверки: <b>{p}</b>\n✅ Одобрено: <b>{a}</b>\n❌ Отклонено: <b>{r}</b>', p=p, a=a, r=r), parse_mode="HTML", reply_markup=kb)
    await callback.answer()


def _parse_video_number(raw: str | None) -> int | None:
    value = (raw or "").strip()
    if value.startswith("#"):
        value = value[1:]
    if not value.isdigit():
        return None
    video_id = int(value)
    return video_id if video_id > 0 else None


def _video_admin_keyboard(video: Video, *, back_callback: str = "admin_queue_info") -> InlineKeyboardMarkup:
    rows = []
    if video.status == "pending":
        rows.append([
            InlineKeyboardButton(text=t('✅ Одобрить'), callback_data=f"mod_approve:{video.id}"),
            InlineKeyboardButton(text=t('❌ Отклонить'), callback_data=f"mod_reject:{video.id}"),
        ])
    elif video.status == "approved":
        rows.append([InlineKeyboardButton(text=t('❌ Снять с публикации'), callback_data=f"mod_reject:{video.id}")])
    elif video.status == "rejected":
        rows.append([InlineKeyboardButton(text=t('↩️ Вернуть на модерацию'), callback_data=f"admin_video_restore:{video.id}")])
    rows.append([InlineKeyboardButton(text=t('◀️ Назад'), callback_data=back_callback)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _send_admin_video_card(message: Message, video: Video, uploader: User | None, reply_markup) -> None:
    name = escape(get_display_name(uploader)) if uploader else "???"
    status_labels = {"pending": t('⏳ ожидает'), "approved": t('✅ одобрено'), "rejected": t('❌ отклонено')}
    reason = t('\n📝 Причина: {arg0}', arg0=escape(video.rejection_reason)) if video.rejection_reason else ""
    caption = (
        t('🎬 <b>Публикация #{id}</b>\nСтатус: {arg1}\nТип: {arg2}\nАвтор: {name}\nДата: {arg4}{reason}', id=video.id, arg1=status_labels.get(video.status, escape(video.status)), arg2=escape(video.content_type), name=name, arg4=video.created_at.strftime('%d.%m.%Y %H:%M'), reason=reason)
    )
    try:
        if video.content_type == "photo":
            await message.answer_photo(video.telegram_file_id, caption=caption, parse_mode="HTML", reply_markup=reply_markup)
        else:
            await message.answer_video(video.telegram_file_id, caption=caption, parse_mode="HTML", reply_markup=reply_markup)
    except Exception:
        await message.answer(
            t('⚠️ Медиа Telegram недоступно.\n\n{caption}', caption=caption),
            parse_mode="HTML",
            reply_markup=reply_markup,
        )


@router.callback_query(F.data.startswith("admin_rejected:"))
async def admin_rejected_archive(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id): return
    offset = max(0, int(callback.data.split(":", 1)[1]))
    async with async_session() as session:
        total = await count_rejected_videos(session)
        if not total:
            await _safe_edit(callback, t('🗄 Хранилище отклонённых публикаций пусто.'), reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_queue_info")]
            ]))
            await callback.answer()
            return
        if offset >= total:
            offset = total - 1
        video = await get_rejected_video(session, offset)
        uploader = await get_user_by_id(session, video.uploader_user_id) if video else None

    nav = []
    if offset > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"admin_rejected:{offset - 1}"))
    nav.append(InlineKeyboardButton(text=f"{offset + 1}/{total}", callback_data="admin_rejected_noop"))
    if offset + 1 < total:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"admin_rejected:{offset + 1}"))
    rows = [nav]
    if video:
        rows.append([InlineKeyboardButton(text=t('↩️ Вернуть на модерацию'), callback_data=f"admin_video_restore:{video.id}")])
    rows.extend([
        [InlineKeyboardButton(text=t('🔎 Найти по #ID'), callback_data="admin_video_search")],
        [InlineKeyboardButton(text=t('◀️ К очереди'), callback_data="admin_queue_info")],
    ])
    try:
        await callback.message.delete()
    except Exception:
        pass
    if video:
        await _send_admin_video_card(callback.message, video, uploader, InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


@router.callback_query(F.data == "admin_rejected_noop")
async def admin_rejected_noop(callback: CallbackQuery):
    await callback.answer()


@router.callback_query(F.data == "admin_video_search")
async def admin_video_search_start(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id): return
    await state.set_state(AdminVideoSearchState.waiting_video_id)
    await _safe_edit(
        callback,
        t('🔎 Отправь номер публикации в формате <code>#1234</code> или <code>1234</code>.\n\nТакже поиск всегда доступен командой <code>/video 1234</code>.'),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_queue_info")]]),
    )
    await callback.answer()


async def _show_video_search_result(message: Message, raw_id: str | None) -> bool:
    video_id = _parse_video_number(raw_id)
    if not video_id:
        await message.answer(t('❌ Нужен корректный номер, например <code>#1234</code>.'), parse_mode="HTML")
        return False
    async with async_session() as session:
        video = await get_video_by_id(session, video_id)
        uploader = await get_user_by_id(session, video.uploader_user_id) if video else None
    if not video:
        await message.answer(t('❌ Публикация <b>#{video_id}</b> не найдена.', video_id=video_id), parse_mode="HTML")
        return False
    await _send_admin_video_card(message, video, uploader, _video_admin_keyboard(video))
    return True


@router.message(Command("video"))
async def admin_video_search_command(message: Message):
    if not await check_admin(message.from_user.id): return
    parts = (message.text or "").split(maxsplit=1)
    await _show_video_search_result(message, parts[1] if len(parts) > 1 else None)


@router.message(AdminVideoSearchState.waiting_video_id)
async def admin_video_search_input(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id): return
    if await _show_video_search_result(message, message.text):
        await state.clear()


@router.callback_query(F.data.startswith("admin_video_restore:"))
async def admin_video_restore(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id): return
    video_id = int(callback.data.split(":", 1)[1])
    async with async_session() as session:
        video = await restore_rejected_video(session, video_id)
    if not video:
        await callback.answer(t('Публикация уже не отклонена.'), show_alert=True)
        return
    await _safe_edit(
        callback,
        t('↩️ Публикация #{video_id} возвращена в очередь модерации.', video_id=video_id),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('▶️ Начать модерацию'), callback_data="admin_get_pending")],
            [InlineKeyboardButton(text=t('🗄 К отклонённым'), callback_data="admin_rejected:0")],
        ]),
    )
    await callback.answer(t('Возвращено в очередь'))


@router.callback_query(F.data == "admin_get_pending")
async def admin_get_pending(callback: CallbackQuery, state: FSMContext | None = None):
    if state:
        await state.clear()
    if not await check_admin(callback.from_user.id): return
    async with async_session() as session:
        video = await get_next_pending_video(session)
        if not video:
            await _safe_edit(callback, t('🎉 Очередь пуста — всё проверено!'), reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_center")]]))
            await callback.answer()
            return
        uploader = await get_user_by_id(session, video.uploader_user_id)
        name = await get_styled_display_name(session, uploader) if uploader else "???"
        caption = f"📹 #{video.id} | {video.content_type}\n👤 {name}\n📅 {video.created_at.strftime('%d.%m %H:%M')}"
        try:
            if video.content_type == "photo":
                await callback.message.answer_photo(video.telegram_file_id, caption=caption, reply_markup=moderation_keyboard(video.id))
            else:
                await callback.message.answer_video(video.telegram_file_id, caption=caption, reply_markup=moderation_keyboard(video.id))
        except Exception:
            await callback.message.answer(t('⚠️ Ошибка медиа #{id}\n{caption}', id=video.id, caption=caption), reply_markup=moderation_keyboard(video.id))
    await callback.answer()


@router.callback_query(F.data.startswith("mod_approve:"))
async def mod_approve(callback: CallbackQuery, state: FSMContext | None = None):
    if state:
        await state.clear()
    if not await check_admin(callback.from_user.id): return
    video_id = int(callback.data.split(":")[1])
    async with async_session() as session:
        video = await approve_video(session, video_id)
        if video:
            uploader = await get_user_by_id(session, video.uploader_user_id)
            if uploader:
                try: await callback.bot.send_message(uploader.telegram_id, t('✅ Публикация #{video_id} одобрена!', video_id=video_id))
                except Exception: pass
    if video:
        await _safe_edit(callback, t('✅ #{video_id} ОДОБРЕНО', video_id=video_id), reply_markup=admin_after_action_keyboard())
    else:
        await _safe_edit(callback, t('ℹ️ #{video_id} уже обработано (статус изменился).', video_id=video_id), reply_markup=admin_after_action_keyboard())
    await callback.answer()


@router.callback_query(F.data.startswith("mod_reject:"))
async def mod_reject(callback: CallbackQuery, state: FSMContext | None = None):
    if state:
        await state.clear()
    if not await check_admin(callback.from_user.id): return
    video_id = int(callback.data.split(":")[1])
    await _safe_edit(callback, t('Причина отклонения #{video_id}:', video_id=video_id), reply_markup=rejection_reason_keyboard(video_id))
    await callback.answer()


@router.callback_query(F.data.startswith("reject_reason:"))
async def reject_reason(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id): return
    parts = callback.data.split(":")
    video_id, reason_key = int(parts[1]), parts[2]
    reasons = {
        "duplicate": t('Дубликат'),
        "off_topic": t('Не по теме'),
        "forbidden": t('Запрещёнка'),
        "rules_violation": t('Не соответствует правилам'),
        "shock_content": t('Шок-контент'),
        "other": t('Другое'),
    }
    reason_text = reasons.get(reason_key, reason_key)
    
    if reason_key == "other":
        await state.set_state(ModerationRejectState.waiting_comment)
        await state.update_data(reject_video_id=video_id, reject_reason_text=reason_text)
        await _safe_edit(
            callback,
            t('❌ <b>Отклонение #{video_id}</b>\n\nБазовая причина: <b>{reason_text}</b>\n\nТеперь отправь <b>комментарий для пользователя</b>, где объясни, что именно не так с публикацией.', video_id=video_id, reason_text=reason_text),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_get_pending")]
            ])
        )
        await callback.answer()
    else:
        await state.clear()
        async with async_session() as session:
            video = await reject_video(session, video_id, reason_text)
            if video:
                uploader = await get_user_by_id(session, video.uploader_user_id)
                if uploader:
                    try:
                        await callback.bot.send_message(
                            uploader.telegram_id,
                            t('❌ Публикация #{video_id} отклонена.\nПричина: {reason_text}', video_id=video_id, reason_text=reason_text),
                        )
                    except Exception:
                        pass
        await _safe_edit(
            callback,
            t('❌ #{video_id} отклонено\nПричина: {reason_text}', video_id=video_id, reason_text=reason_text),
            reply_markup=admin_after_action_keyboard(),
        )
        await callback.answer()


@router.message(ModerationRejectState.waiting_comment)
async def reject_reason_comment(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id):
        return
    comment = (message.text or "").strip()

    # Если пользователь нажал кнопку меню или команду вместо ввода комментария
    NAV_BUTTONS = {
        t('🔧 Админка'), t('◀️ Админ-панель'), t('◀️ Назад'), t('🎬 Смотреть'), t('👤 Профиль'),
        t('📤 Загрузить'), "👑 VIP", t('📊 Уровень'), t('🏆 Топы'), t('💬 Поддержка'),
        t('🎰 Секслото'), t('🎟 Промокоды'), t('🎁 Лутбоксы')
    }
    if comment.startswith("/") or comment in NAV_BUTTONS:
        await state.clear()
        if comment in ("🔧 Админка", "/admin"):
            await cmd_admin(message, state)
        else:
            await message.answer(t('❌ Ввод комментария отменён.'))
        return

    if len(comment) < 3:
        await message.answer(t('❌ Комментарий слишком короткий. Напиши понятное объяснение для пользователя.'))
        return

    data = await state.get_data()
    video_id = data.get("reject_video_id")
    reason_text = data.get("reject_reason_text")
    if not video_id or not reason_text:
        await state.clear()
        await message.answer(t('❌ Сессия отклонения потеряна. Начните заново.'))
        return

    async with async_session() as session:
        video = await reject_video(session, int(video_id), str(reason_text), comment)
        if video:
            uploader = await get_user_by_id(session, video.uploader_user_id)
            if uploader:
                try:
                    await message.bot.send_message(
                        uploader.telegram_id,
                        t('❌ Публикация #{video_id} отклонена.\nПричина: {reason_text}\nКомментарий модератора: {comment}', video_id=video_id, reason_text=reason_text, comment=comment),
                    )
                except Exception:
                    pass
    await state.clear()
    await message.answer(
        t('❌ #{video_id} отклонено\nПричина: {reason_text}\nКомментарий: {comment}', video_id=video_id, reason_text=reason_text, comment=comment),
        reply_markup=admin_after_action_keyboard(),
    )


# =========================
# EVENTS
# =========================
def event_applies_keyboard(selected: dict) -> InlineKeyboardMarkup:
    def icon(k): return "✅" if selected.get(k) else "❌"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"{icon('vip')} VIP", callback_data="event_toggle:vip")],
        [InlineKeyboardButton(text=t('{arg0} Монеты', arg0=icon('coins')), callback_data="event_toggle:coins")],
        [InlineKeyboardButton(text=t('{arg0} Лутбоксы', arg0=icon('lootbox')), callback_data="event_toggle:lootbox")],
        [InlineKeyboardButton(text=t('✅ Готово'), callback_data="event_applies_done"), InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_events_menu")]
    ])


@router.callback_query(F.data == "admin_events_menu")
async def admin_events_menu(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id): return
    try:
        from app.services import holiday_events_enabled
        now = utc_now()
        async with async_session() as session:
            active = (await session.execute(select(Event).where(
                Event.is_active.is_(True), Event.start_date <= now, Event.end_date > now,
            ).order_by(Event.discount_percent.desc()))).scalars().all()
            upcoming = (await session.execute(select(Event).where(
                Event.is_active.is_(True), Event.start_date > now,
            ).order_by(Event.start_date.asc()).limit(4))).scalars().all()
            auto_on = await holiday_events_enabled(session)

        text = t('🎉 <b>События</b>\n\n')
        if active:
            text += "\n".join([
                t('🟢 {name} — скидка {discount}% до {end}',
                  name=escape(ev.name), discount=ev.discount_percent,
                  end=ev.end_date.strftime('%d.%m'))
                for ev in active[:5]
            ])
        else:
            text += t('Сейчас нет активных событий.')
        if upcoming:
            text += "\n\n" + t('⏳ <b>Запланированы:</b>') + "\n" + "\n".join([
                t('• {name} — старт {start} (скидка {discount}%)',
                  name=escape(ev.name), start=ev.start_date.strftime('%d.%m'), discount=ev.discount_percent)
                for ev in upcoming
            ])
        text += "\n\n" + t('🤖 Праздничные авто-события: {status}', status=t('включены') if auto_on else t('выключены'))
        text += "\n" + t('Бот сам создаёт события по календарю праздников: на неделю окна автоматически применяются скидки, праздничный постер, реклама в ротации и блок в приветствии.')

        auto_label = t('🤖 Авто-события: выключить') if auto_on else t('🤖 Авто-события: включить')
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('➕ Создать'), callback_data="event_create_start"),
             InlineKeyboardButton(text=t('📋 Все'), callback_data="event_list_all")],
            [InlineKeyboardButton(text=auto_label, callback_data="event_auto_toggle")],
            [InlineKeyboardButton(text=t('🛍 Акции (Sale)'), callback_data="admin_sales")],
            [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_center")]
        ])
        await _safe_edit(callback, text, parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        await callback.answer(t('Ошибка: {e}', e=e), show_alert=True)
    finally:
        await callback.answer()


@router.callback_query(F.data == "event_auto_toggle")
async def event_auto_toggle(callback: CallbackQuery):
    """Вкл/выкл праздничные авто-события (каталог app/holidays.py)."""
    if not await check_admin(callback.from_user.id): return
    from app.services import ensure_holiday_events, holiday_events_enabled, set_holiday_events_enabled
    async with async_session() as session:
        enable = not await holiday_events_enabled(session)
        await set_holiday_events_enabled(session, enable)
        created = await ensure_holiday_events(session) if enable else 0
    if enable:
        await callback.answer(t('✅ Авто-события включены. Создано новых: {created}.', created=created), show_alert=True)
    else:
        await callback.answer(t('🛑 Авто-события выключены: будущие праздничные события деактивированы.'), show_alert=True)
    await admin_events_menu(callback)


@router.callback_query(F.data == "event_create_start")
async def event_create_start(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id): return
    await state.set_state(EventCreationState.waiting_name)
    await callback.message.answer(t('🎉 Шаг 1: Введи название:'))
    await callback.answer()


@router.message(EventCreationState.waiting_name)
async def event_name(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id): return
    await state.update_data(name=message.text.strip()[:255])
    await state.set_state(EventCreationState.waiting_description)
    await message.answer(t('Шаг 2: Описание:'))


@router.message(EventCreationState.waiting_description)
async def event_description(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id): return
    await state.update_data(description=message.text.strip()[:2000])
    await state.set_state(EventCreationState.waiting_discount)
    await message.answer(t('Шаг 3: Скидка (1-99%):'))


@router.message(EventCreationState.waiting_discount)
async def event_discount(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id): return
    if not message.text.isdigit(): return
    await state.update_data(discount_percent=int(message.text))
    await state.set_state(EventCreationState.waiting_duration)
    await message.answer(t('Шаг 4: Длительность (дней):'))


@router.message(EventCreationState.waiting_duration)
async def event_duration(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id): return
    if not message.text.isdigit(): return
    await state.update_data(duration_days=int(message.text))
    await state.set_state(EventCreationState.waiting_start)
    await message.answer(t('Шаг 5: Когда начать? Отправь «сейчас» или дату старта (например 25.12 или 25.12.2026). До этой даты событие не действует — скидки, постеры и реклама включатся автоматически в день старта.'))


@router.message(EventCreationState.waiting_start)
async def event_start_date(message: Message, state: FSMContext):
    """Дата старта события: «сейчас» или ДД.ММ[.ГГГГ] (ближайшая будущая)."""
    if not await check_admin(message.from_user.id): return
    from app.holidays import parse_start_date
    now = utc_now()
    try:
        start = parse_start_date(message.text or "", now)
    except ValueError:
        await message.answer(t('❌ Не понял дату. Отправь «сейчас» или дату вида 25.12 / 25.12.2026.'))
        return
    if start is not None and start < now:
        start = None  # дата уже прошла — старт немедленно
    await state.update_data(start_date=start, applies={"vip": False, "coins": False, "lootbox": False})
    await state.set_state(EventCreationState.waiting_applies)
    await message.answer(t('Шаг 6: На что действует скидка?'), reply_markup=event_applies_keyboard({"vip": False, "coins": False, "lootbox": False}))


@router.callback_query(EventCreationState.waiting_applies, F.data.startswith("event_toggle:"))
async def event_toggle_applies(callback: CallbackQuery, state: FSMContext):
    key = callback.data.split(":")[1]
    data = await state.get_data()
    applies = data.get("applies", {})
    applies[key] = not applies.get(key, False)
    await state.update_data(applies=applies)
    await callback.message.edit_reply_markup(reply_markup=event_applies_keyboard(applies))
    await callback.answer()


@router.callback_query(EventCreationState.waiting_applies, F.data == "event_applies_done")
async def event_applies_done(callback: CallbackQuery, state: FSMContext):
    await state.set_state(EventCreationState.waiting_image)
    await callback.message.answer(t("Шаг 7: Пришли фото (постер события) или напиши 'пропустить':"))
    await callback.answer()


@router.message(EventCreationState.waiting_image)
async def event_image(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id): return
    file_id = message.photo[-1].file_id if message.photo else None
    await state.update_data(image_file_id=file_id)
    data = await state.get_data()
    await state.set_state(EventCreationState.confirm)
    start = data.get("start_date")
    when = t('сейчас') if not start else start.strftime('%d.%m.%Y %H:%M') + " UTC"
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t('✅ Создать'), callback_data="event_confirm_yes"), InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_events_menu")]])
    await message.answer(t('Создать событие {arg0}?\nСтарт: {when}\nДлительность: {days} дн.', arg0=escape(data['name']), when=when, days=data.get("duration_days", 0)), parse_mode="HTML", reply_markup=kb)


@router.callback_query(EventCreationState.confirm, F.data == "event_confirm_yes")
async def event_confirm_yes(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id): return
    data = await state.get_data()
    applies = data.get("applies", {})
    # Старт: явная дата из мастера («Шаг 5») или немедленно. Прошедшую дату
    # подтягиваем к сейчас, чтобы событие не рождалось «мёртвым».
    start = data.get("start_date") or utc_now()
    if start < utc_now():
        start = utc_now()
    end = start + timedelta(days=data["duration_days"])
    scheduled = data.get("start_date") is not None and start > utc_now()
    async with async_session() as session:
        admin = await get_user(session, callback.from_user.id)
        ev = Event(name=data["name"], description=data["description"], discount_percent=data["discount_percent"], duration_days=data["duration_days"], applies_vip=applies.get("vip", False), applies_coins=applies.get("coins", False), applies_lootbox=applies.get("lootbox", False), image_file_id=data.get("image_file_id"), start_date=start, end_date=end, is_active=True, created_by=admin.id if admin else None)
        session.add(ev)
        await session.commit()
    await state.clear()

    if scheduled:
        # Запланированное событие: рассылка уйдёт автоматически в день старта
        # (см. announce_started_events в services), сейчас спамить не нужно.
        from app.services import set_setting
        async with async_session() as session:
            await set_setting(session, f"event_announce_pending:{ev.id}", "1")
        await callback.message.answer(t('✅ Событие создано и запланировано!\n⏳ Старт: {when}. Скидки, постер, реклама и приветствие применятся автоматически; рассылка уйдёт в день старта.', when=start.strftime('%d.%m.%Y %H:%M')))
        await callback.answer()
        return

    # Рассылаем уведомление всем пользователям
    from app.services import broadcast_event_to_users
    try:
        sent = await broadcast_event_to_users(callback.bot, ev)
        await callback.message.answer(t('✅ Событие создано!\n📢 Рассылка: {sent} пользователей.', sent=sent))
    except Exception as e:
        logger.error(t('Ошибка рассылки события: {e}', e=e))
        await callback.message.answer(t('✅ Событие создано!\n⚠️ Рассылка не удалась: {e}', e=e))
    await callback.answer()


@router.callback_query(F.data == "event_list_all")
async def event_list_all(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id): return
    now = utc_now()
    async with async_session() as session:
        events = (await session.execute(select(Event).order_by(Event.created_at.desc()).limit(20))).scalars().all()
    if not events:
        await callback.message.answer(t('Нет событий.'))
        await callback.answer()
        return
    for ev in events:
        if not ev.is_active:
            status = t('🔴 Отключено')
        elif ev.start_date > now:
            status = t('⏳ Запланировано')
        elif ev.end_date > now:
            status = t('🟢 Активно')
        else:
            status = t('🔴 Завершено')
        auto_badge = t(' | 🤖 авто') if ev.slug else ''
        text = (
            t('🎉 <b>{arg0}</b>\nСкидка: {discount_percent}% | {status}{auto_badge}\nСтарт: {start_txt}\nДо: {arg3}',
              arg0=escape(ev.name), discount_percent=ev.discount_percent, status=status,
              auto_badge=auto_badge, start_txt=ev.start_date.strftime('%d.%m.%Y %H:%M'),
              arg3=ev.end_date.strftime('%d.%m.%Y %H:%M'))
        )
        kb_rows = []
        if ev.is_active and ev.end_date > now:
            kb_rows.append([InlineKeyboardButton(text=t('🛑 Остановить'), callback_data=f"event_stop:{ev.id}")])
        kb_rows.append([InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_events_menu")])
        await callback.message.answer(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))
    await callback.answer()


# =========================
# SALES
# =========================
@router.callback_query(F.data == "admin_sales")
async def admin_sales_start(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id): return
    async with async_session() as session:
        sale = await get_active_sale(session)
    text = t('🛍 <b>Глобальные акции</b>\n\n') + (t('🟢 Активна: {discount_percent}%', discount_percent=sale.discount_percent) if sale else t('🔴 Нет активных акций.'))
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t('🛑 Остановить'), callback_data="admin_sale_stop")] if sale else [InlineKeyboardButton(text=t('➕ Создать'), callback_data="admin_sale_create")], [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_center")]])
    await _safe_edit(callback, text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data == "admin_sale_stop")
async def admin_sale_stop(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id): return
    async with async_session() as session:
        sale = await get_active_sale(session)
        if sale:
            sale.end_date = utc_now()
            await session.commit()
    await admin_sales_start(callback, None)


@router.callback_query(F.data == "admin_sale_create")
async def admin_sale_create(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id): return
    await state.set_state(SaleState.waiting_percent)
    await _safe_edit(callback, t('Введи % (1-99):'), reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t('Отмена'), callback_data="admin_center")]]))


@router.message(SaleState.waiting_percent)
async def admin_sale_percent(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id): return
    if not message.text.isdigit(): return
    await state.update_data(discount_percent=int(message.text))
    await state.set_state(SaleState.waiting_scope)
    await message.answer(t('Сфера применения:'), reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t('Все'), callback_data="sale_scope:all")]]))


@router.callback_query(SaleState.waiting_scope, F.data.startswith("sale_scope:"))
async def admin_sale_scope(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id): return
    await state.update_data(applies_to=callback.data.split(":")[1])
    await state.set_state(SaleState.waiting_duration)
    await _safe_edit(callback, t('Длительность (часов):'))
    await callback.answer()


@router.message(SaleState.waiting_duration)
async def admin_sale_duration(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id): return
    if not message.text.isdigit(): return
    await state.update_data(duration_hours=int(message.text))
    await state.set_state(SaleState.waiting_text)
    await message.answer(t('Текст рассылки:'))


@router.message(SaleState.waiting_text)
async def admin_sale_finish(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id): return
    data = await state.get_data()
    end_date = utc_now() + timedelta(hours=data["duration_hours"])
    async with async_session() as session:
        sale = ActiveSale(discount_percent=data["discount_percent"], applies_to=data["applies_to"], end_date=end_date, announcement=message.text)
        session.add(sale)
        await session.commit()
    await state.clear()
    
    # Рассылаем уведомление всем пользователям
    from app.services import broadcast_sale_to_users
    try:
        sent = await broadcast_sale_to_users(message.bot, sale)
        await message.answer(t('✅ Акция запущена!\n📢 Рассылка: {sent} пользователей.', sent=sent))
    except Exception as e:
        logger.error(t('Ошибка рассылки акции: {e}', e=e))
        await message.answer(t('✅ Акция запущена!\n⚠️ Рассылка не удалась: {e}', e=e))


# =========================
# BROADCAST
# =========================
@router.callback_query(F.data == "admin_direct_message_all")
async def admin_direct_message_all(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        return
    await state.clear()
    await state.set_state(AdminBroadcastState.waiting_text)
    await state.update_data(broadcast_mode="admin_direct")
    await _safe_edit(
        callback,
        t('📨 <b>Рассылка всем</b>\n\nНапиши текст, который бот отправит всем активным пользователям.\n\nПользователь увидит это в формате:\n<code>📢 Тебе сообщение от админа: ...</code>'),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_center")]
        ])
    )
    await callback.answer()


@router.callback_query(F.data == "admin_broadcast")
async def admin_broadcast_start(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id): return
    
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('🎁 Еженедельная халява'), callback_data="admin_broadcast_tpl:bonus")],
        [InlineKeyboardButton(text=t('🎰 Реклама Секслото'), callback_data="admin_broadcast_tpl:lottery")],
        [InlineKeyboardButton(text=t('💋 Призыв поболтать с Катей'), callback_data="admin_broadcast_tpl:katya")],
        [InlineKeyboardButton(text=t('🎟 Создание промокодов'), callback_data="admin_broadcast_tpl:promo")],
        [InlineKeyboardButton(text=t('🎁 Лутбоксы'), callback_data="admin_broadcast_tpl:games")],
        [InlineKeyboardButton(text=t('👥 Рефералка'), callback_data="admin_broadcast_tpl:quests")],
        [InlineKeyboardButton(text=t('👑 Привилегии VIP-подписки'), callback_data="admin_broadcast_tpl:vip")],
        [InlineKeyboardButton(text=t('🎯 Сегмент: ник есть, покупок 0'), callback_data="admin_broadcast_tpl:segment_nopay")],
        [InlineKeyboardButton(text=t('✍️ Написать свой текст (HTML)'), callback_data="admin_broadcast_custom")],
        [InlineKeyboardButton(text=t('📋 Авто-рассылки (ротация)'), callback_data="admin_promo_rot")],
        [InlineKeyboardButton(text=t('◀️ Назад в админку'), callback_data="admin_center")]
    ])

    await _safe_edit(
        callback,
        t('📢 <b>Управление рассылками и пуш-уведомлениями</b>\n\nВыбери готовый шаблон для напоминания пользователям о функциях бота, или напиши свой собственный текст.\n\n📋 <b>Авто-рассылки (ротация)</b> — сообщения, которые бот сам рассылает всем каждые 20 мин – 6 ч. Там же можно добавлять свои, редактировать и удалять.'),
        parse_mode="HTML",
        reply_markup=kb
    )
    await callback.answer()


# =========================
# АВТО-РАССЫЛКИ (РОТАЦИЯ): список / добавить / править / удалить
# =========================
PROMO_ROT_PAGE_SIZE = 6


def _promo_preview(text: str, n: int = 46) -> str:
    t = " ".join((text or "").split())
    return t[:n] + ("…" if len(t) > n else "")


async def _render_promo_rot_list(callback: CallbackQuery, offset: int = 0):
    """Экран со списком сообщений ротации + кнопки ✏️/🗑 у каждого."""
    from app.services import (
        count_promo_messages, list_promo_messages, get_active_events,
        seed_default_promo_messages,
    )
    async with async_session() as session:
        await seed_default_promo_messages(session)  # первый заход: засеять дефолт
        total = await count_promo_messages(session)
        items = await list_promo_messages(session, offset=offset, limit=PROMO_ROT_PAGE_SIZE)
        events = await get_active_events(session)

    lines = [t('📋 <b>Авто-рассылки (ротация)</b> — {total} шт.\n', total=total)]
    lines.append(t('Бот случайно выбирает одно сообщение и рассылает всем каждые 20 мин – 6 ч.'))
    if events:
        lines.append(t('➕ Плюс {arg0} активное событие — карточки событий крутятся в ротации автоматически.', arg0=len(events)))
    lines.append("")

    kb_rows = []
    for i, m in enumerate(items):
        num = offset + i + 1
        icon = "⚙️" if m.kind == "builtin" else "✍️"
        title_str = escape(m.title) if m.title else t('Без названия')
        lines.append(f"{num}. {icon} <b>{title_str}</b>\n   <code>{escape(_promo_preview(m.text))}</code>")
        kb_rows.append([
            InlineKeyboardButton(text=t('✏️ Редактировать {num}', num=num), callback_data=f"admin_promo_rot_edit:{m.id}"),
            InlineKeyboardButton(text=t('🗑 Удалить {num}', num=num), callback_data=f"admin_promo_rot_del:{m.id}"),
        ])

    if not items and total == 0:
        lines.append(t('<i>Список пуст — добавь первое сообщение кнопкой ниже.</i>'))

    nav = []
    if offset > 0:
        nav.append(InlineKeyboardButton(text=t('◀️ Назад'), callback_data=f"admin_promo_rot_pg:{max(0, offset - PROMO_ROT_PAGE_SIZE)}"))
    if offset + PROMO_ROT_PAGE_SIZE < total:
        nav.append(InlineKeyboardButton(text=t('Вперёд ▶️'), callback_data=f"admin_promo_rot_pg:{offset + PROMO_ROT_PAGE_SIZE}"))
    if nav:
        kb_rows.append(nav)

    kb_rows.append([InlineKeyboardButton(text=t('➕ Добавить своё сообщение'), callback_data="admin_promo_rot_add")])
    kb_rows.append([InlineKeyboardButton(text=t('◀️ К рассылкам'), callback_data="admin_broadcast")])

    await _safe_edit(
        callback,
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
    )
    await callback.answer()


@router.callback_query(F.data == "admin_promo_rot")
async def admin_promo_rot(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    await state.clear()
    await _render_promo_rot_list(callback, 0)


@router.callback_query(F.data.startswith("admin_promo_rot_pg:"))
async def admin_promo_rot_page(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    offset = int(callback.data.split(":", 1)[1])
    await _render_promo_rot_list(callback, offset)


@router.callback_query(F.data == "admin_promo_rot_add")
async def admin_promo_rot_add(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    await state.set_state(PromoRotationState.waiting_add_title)
    await callback.message.answer(
        t('➕ <b>Новая постоянная промо-рассылка</b>\n\n<b>Шаг 1 из 2:</b> Введи название рассылки (например, <code>Отзыв</code>):'),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_promo_rot")
        ]]),
    )
    await callback.answer()


@router.message(PromoRotationState.waiting_add_title)
async def promo_rot_add_title_process(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id):
        return
    title_val = (message.text or "").strip()
    if not title_val:
        await message.answer(t('❌ Название не может быть пустым.'))
        return
    if len(title_val) > 100:
        await message.answer(t('❌ Слишком длинное название (макс. 100 символов).'))
        return
    await state.update_data(add_promo_title=title_val)
    await state.set_state(PromoRotationState.waiting_add_text)
    await message.answer(
        t('➕ <b>Новая постоянная промо-рассылка («{arg0}»)</b>\n\n<b>Шаг 2 из 2:</b> Отправь текст рассылки (поддерживается HTML-разметка):', arg0=escape(title_val)),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_promo_rot")
        ]]),
    )


@router.message(PromoRotationState.waiting_add_text)
async def promo_rot_add_process(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id):
        return
    text_val = (message.text or "").strip()
    if not text_val:
        await message.answer(t('❌ Текст не может быть пустым.'))
        return
    if len(text_val) > 3500:
        await message.answer(t('❌ Слишком длинно (макс. 3500 символов).'))
        return
    data = await state.get_data()
    title_val = data.get("add_promo_title")
    from app.services import add_promo_message
    async with async_session() as session:
        msg = await add_promo_message(session, text_val, title=title_val, kind="custom")
    await state.clear()
    title_disp = f"«{escape(title_val)}» " if title_val else ""
    await message.answer(
        t('✅ <b>Рассылка {title_disp}добавлена в ротацию (№{id}).</b>\n\n----------------------------------\n{text_val}\n----------------------------------\n\nТеперь она будет регулярно приходить пользователям наравне с остальными промо-рассылками.', title_disp=title_disp, id=msg.id, text_val=text_val),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=t('📋 К списку ротации'), callback_data="admin_promo_rot")
        ]]),
    )


@router.callback_query(F.data.startswith("admin_promo_rot_edit:"))
async def admin_promo_rot_edit(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    msg_id = int(callback.data.split(":", 1)[1])
    from app.services import get_promo_message
    async with async_session() as session:
        msg = await get_promo_message(session, msg_id)
    if not msg:
        await callback.answer(t('Сообщение не найдено (уже удалено?)'), show_alert=True)
        return
    
    title_str = escape(msg.title) if msg.title else t('<i>Без названия</i>')
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('✏️ Изменить название'), callback_data=f"admin_promo_rot_edittitle:{msg.id}")],
        [InlineKeyboardButton(text=t('📝 Изменить текст'), callback_data=f"admin_promo_rot_edittext:{msg.id}")],
        [InlineKeyboardButton(text=t('◀️ К списку ротации'), callback_data="admin_promo_rot")],
    ])
    await _safe_edit(
        callback,
        t('✏️ <b>Редактирование рассылки №{id}</b>\n\n<b>Название:</b> {title_str}\n\n<b>Текст:</b>\n<pre>{arg2}</pre>', id=msg.id, title_str=title_str, arg2=escape(msg.text)),
        parse_mode="HTML",
        reply_markup=kb,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("admin_promo_rot_edittitle:"))
async def admin_promo_rot_edit_title_start(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    msg_id = int(callback.data.split(":", 1)[1])
    await state.set_state(PromoRotationState.waiting_edit_title)
    await state.update_data(promo_edit_id=msg_id)
    await callback.message.answer(
        t('✏️ <b>Редактирование названия рассылки №{msg_id}</b>\n\nОтправь новое название (например, <code>Отзыв</code>):', msg_id=msg_id),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_promo_rot")
        ]]),
    )
    await callback.answer()


@router.message(PromoRotationState.waiting_edit_title)
async def promo_rot_edit_title_process(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id):
        return
    title_val = (message.text or "").strip()
    if not title_val:
        await message.answer(t('❌ Название не может быть пустым.'))
        return
    if len(title_val) > 100:
        await message.answer(t('❌ Слишком длинное название (макс. 100 символов).'))
        return
    data = await state.get_data()
    msg_id = int(data.get("promo_edit_id") or 0)
    from app.services import update_promo_message
    async with async_session() as session:
        ok = await update_promo_message(session, msg_id, title=title_val)
    await state.clear()
    await message.answer(
        t('✅ <b>Название рассылки №{msg_id} изменено на «{arg1}».</b>', msg_id=msg_id, arg1=escape(title_val)) if ok
        else t('⚠️ Сообщение не найдено — возможно, его уже удалили.'),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=t('📋 К списку ротации'), callback_data="admin_promo_rot")
        ]]),
    )


@router.callback_query(F.data.startswith("admin_promo_rot_edittext:"))
async def admin_promo_rot_edit_text_start(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    msg_id = int(callback.data.split(":", 1)[1])
    from app.services import get_promo_message
    async with async_session() as session:
        msg = await get_promo_message(session, msg_id)
        text_val = msg.text if msg else None
    if text_val is None:
        await callback.answer(t('Сообщение не найдено (уже удалено?)'), show_alert=True)
        return
    await state.set_state(PromoRotationState.waiting_edit_text)
    await state.update_data(promo_edit_id=msg_id)
    await callback.message.answer(
        t('📝 <b>Редактирование текста рассылки №{msg_id}</b>\n\nТекущий текст:\n<pre>{arg1}</pre>\n\nОтправь новый текст (HTML-разметка поддерживается):', msg_id=msg_id, arg1=escape(text_val)),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_promo_rot")
        ]]),
    )
    await callback.answer()


@router.message(PromoRotationState.waiting_edit_text)
async def promo_rot_edit_process(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id):
        return
    text_val = (message.text or "").strip()
    if not text_val:
        await message.answer(t('❌ Текст не может быть пустым.'))
        return
    if len(text_val) > 3500:
        await message.answer(t('❌ Слишком длинно (макс. 3500 символов).'))
        return
    data = await state.get_data()
    msg_id = int(data.get("promo_edit_id") or 0)
    from app.services import update_promo_message
    async with async_session() as session:
        ok = await update_promo_message(session, msg_id, text=text_val)
    await state.clear()
    await message.answer(
        (t('✅ <b>Текст рассылки обновлён.</b>\n\n----------------------------------\n') + text_val) if ok
        else t('⚠️ Сообщение не найдено — возможно, его уже удалили.'),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=t('📋 К списку ротации'), callback_data="admin_promo_rot")
        ]]),
    )


@router.callback_query(F.data.startswith("admin_promo_rot_del:"))
async def admin_promo_rot_delete_ask(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    msg_id = int(callback.data.split(":", 1)[1])
    from app.services import get_promo_message
    async with async_session() as session:
        msg = await get_promo_message(session, msg_id)
    if not msg:
        await callback.answer(t('Сообщение не найдено (уже удалено?)'), show_alert=True)
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('🗑 Да, удалить'), callback_data=f"admin_promo_rot_delok:{msg_id}")],
        [InlineKeyboardButton(text=t('◀️ Назад к списку'), callback_data="admin_promo_rot")],
    ])
    title_disp = f"«{escape(msg.title)}» " if msg.title else ""
    await _safe_edit(
        callback,
        t('🗑 <b>Удалить рассылку {title_disp}(№{msg_id}) из ротации?</b>\n\n----------------------------------\n<code>{arg2}</code>\n----------------------------------\n\nОна больше не будет приходить пользователям автоматически.', title_disp=title_disp, msg_id=msg_id, arg2=escape(_promo_preview(msg.text, 300))),
        parse_mode="HTML",
        reply_markup=kb,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("admin_promo_rot_delok:"))
async def admin_promo_rot_delete_do(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    msg_id = int(callback.data.split(":", 1)[1])
    from app.services import delete_promo_message
    async with async_session() as session:
        await delete_promo_message(session, msg_id)
    # Обновлённый список сам подтверждает удаление (двойной answer не нужен).
    await _render_promo_rot_list(callback, 0)


@router.callback_query(F.data.startswith("admin_broadcast_tpl:"))
async def cb_admin_broadcast_tpl(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id): return
    tpl_name = callback.data.split(":", 1)[1]
    
    templates = {
        "bonus": (
            t('🎁 <b>Еженедельная халява уже близко!</b>\n\nРаз в неделю мы рассылаем секретный промокод на бесплатные монеты. Следи за сообщениями бота и не пропусти раздачу! 💰\n\n👉 Перейди в меню <b>🎟 Промокоды</b>')
        ),
        "lottery": (
            t('🎰 <b>Секслото — розыгрыш монет</b>\n\nНовый раунд уже открыт! Купи билет за монеты и следи за розыгрышем в Live. Размер призового фонда зависит от количества купленных билетов. 🎡\n\n👉 Зайди в меню <b>🎮 Игры ➔ 🎰 Секслото</b>')
        ),
        "promo": (
            t('🎟 <b>Создавай свои промокоды за Stars!</b>\n\nХочешь порадовать подписчиков своего канала или друзей? Создай свой уникальный промокод на любую сумму монет и подари его им! 🎁\n\n👉 Перейди в меню <b>🎟 Промокоды</b>')
        ),
        "games": (
            t('🎁 <b>Открой лутбокс!</b>\n\nИногда один лутбокс — это быстрый способ вернуться в игру и сорвать красивый дроп монет. Проверь удачу!\n\n👉 Перейди в меню <b>🎮 Игры</b>')
        ),
        "quests": (
            t('👥 <b>Монеты закончились? Позови друзей!</b>\n\nРазошли свою реферальную ссылку друзьям и получай награды за новых активных пользователей. Это самый быстрый способ снова пополнить баланс.\n\n👉 Перейди в меню <b>👥 Рефералы</b>')
        ),
        "vip": (
            t('👑 <b>Получи статус VIP-пользователя!</b>\n\nVIP даёт множитель начисления монет ×2, скидку на просмотр видео, просмотр фото без дневного лимита и дополнительные бонусы в экономике. ⭐\n\n👉 Открой <b>🛍 Магазин</b> в главном меню!')
        )
    }

    segment_mode = (tpl_name == "segment_nopay")
    seg_count = 0
    if segment_mode:
        from app.config import STARTER_PACK_STARS, STARTER_PACK_COINS
        from app.services import get_never_payer_nicknamed_targets
        async with async_session() as session:
            seg_count = len(await get_never_payer_nicknamed_targets(session))
        templates["segment_nopay"] = (
            t('🎁 <b>Специальное предложение — только для тебя!</b>\n\nТы уже освоился в боте, но ещё ни разу не пополнял баланс. Для первого платежа мы собрали старт-пак: <b>{STARTER_PACK_COINS} монет всего за {STARTER_PACK_STARS} Stars</b> — выгоднее любого другого пакета. Доступен строго один раз!\n\n👉 Жми <b>💰 Пополнить</b> в главном меню — пакет уже ждёт тебя первым в списке!', STARTER_PACK_COINS=STARTER_PACK_COINS, STARTER_PACK_STARS=STARTER_PACK_STARS)
        )
    
    tpl_text = templates.get(tpl_name)
    if not tpl_text:
        await callback.answer(t('Ошибка шаблона'), show_alert=True)
        return
        
    await state.update_data(
        broadcast_text=tpl_text,
        broadcast_mode="promo",
        broadcast_segment=("nopay" if segment_mode else ""),
    )
    
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('🚀 Запустить рассылку'), callback_data="admin_broadcast_confirm")],
        [InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_broadcast")]
    ])
    
    confirm_tail = (
        t('Отправить это <b>{seg_count}</b> пользователям из сегмента «все с ником, 0 покупок»?', seg_count=seg_count)
        if segment_mode else
        t('Ты действительно хочешь отправить это сообщение всем активным пользователям?')
    )
    await _safe_edit(
        callback,
        t('📢 <b>Предпросмотр рассылки:</b>\n\n----------------------------------\n{tpl_text}\n----------------------------------\n\n{confirm_tail}', tpl_text=tpl_text, confirm_tail=confirm_tail),
        parse_mode="HTML",
        reply_markup=kb
    )
    await callback.answer()


@router.callback_query(F.data == "admin_broadcast_custom")
async def cb_admin_broadcast_custom(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id): return
    await state.set_state(AdminBroadcastState.waiting_text)
    await state.update_data(broadcast_mode="promo")
    await callback.message.answer(t('📢 Введи твой пользовательский текст для промо-рассылки (поддерживается HTML-разметка):'))
    await callback.answer()


@router.message(AdminBroadcastState.waiting_text)
async def process_broadcast(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id):
        return
    text_val = (message.text or "").strip()
    if not text_val:
        await message.answer(t('❌ Текст не может быть пустым.'))
        return

    data = await state.get_data()
    mode = data.get("broadcast_mode", "promo")
    await state.update_data(broadcast_text=text_val)

    if mode == "admin_direct":
        preview_text = (
            t('📢 <b>Тебе сообщение от админа:</b>\n\n{text_val}', text_val=text_val)
        )
        cancel_target = "admin_center"
        header = t('📨 <b>Предпросмотр сообщения от админа:</b>')
    else:
        preview_text = text_val
        cancel_target = "admin_broadcast"
        header = t('📢 <b>Предпросмотр твоей рассылки:</b>')

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('🚀 Запустить рассылку'), callback_data="admin_broadcast_confirm")],
        [InlineKeyboardButton(text=t('❌ Отмена'), callback_data=cancel_target)]
    ])

    await message.answer(
        t('{header}\n\n----------------------------------\n{preview_text}\n----------------------------------\n\nТы действительно хочешь отправить это сообщение всем активным пользователям?', header=header, preview_text=preview_text),
        parse_mode="HTML",
        reply_markup=kb
    )


async def _send_broadcast_batch(
    bot,
    telegram_ids: list[int],
    text: str,
    *,
    max_per_second: int = 25,
    concurrency: int = 20,
) -> tuple[int, int]:
    """Отправляет часть рассылки параллельно, соблюдая общий лимит Telegram.

    Последовательная отправка одного сообщения за один HTTP-запрос занимала
    минуты на большой базе. Ограничитель слотов не даёт превысить безопасные
    25 сообщений/с, а параллелизм скрывает сетевую задержку Bot API.
    """
    if not telegram_ids:
        return 0, 0

    loop = asyncio.get_running_loop()
    semaphore = asyncio.Semaphore(max(1, concurrency))
    interval = 1.0 / max(1, max_per_second)
    slot_lock = asyncio.Lock()
    next_slot = loop.time()

    async def send_one(telegram_id: int) -> bool:
        nonlocal next_slot
        async with semaphore:
            async with slot_lock:
                now = loop.time()
                slot = max(now, next_slot)
                next_slot = slot + interval
            delay = slot - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)

            try:
                await bot.send_message(telegram_id, text, parse_mode="HTML")
                return True
            except TelegramRetryAfter as exc:
                # Telegram попросил замедлиться — подождём и попробуем один раз.
                await asyncio.sleep(float(exc.retry_after) + 0.1)
                try:
                    await bot.send_message(telegram_id, text, parse_mode="HTML")
                    return True
                except Exception:
                    return False
            except Exception:
                # Пользователь мог заблокировать бота или удалить аккаунт.
                return False

    results = await asyncio.gather(*(send_one(tid) for tid in telegram_ids))
    sent = sum(results)
    return sent, len(results) - sent


@router.callback_query(F.data == "admin_broadcast_confirm")
async def cb_admin_broadcast_confirm(callback: CallbackQuery, state: FSMContext, bot):
    if not await check_admin(callback.from_user.id):
        return

    data = await state.get_data()
    text_val = data.get("broadcast_text")
    mode = data.get("broadcast_mode", "promo")
    segment = data.get("broadcast_segment", "") or ""
    await state.clear()

    if not text_val:
        await callback.answer(t('Ошибка: Текст пуст.'), show_alert=True)
        return

    if mode == "admin_direct":
        outgoing_text = t('📢 <b>Тебе сообщение от админа:</b>\n\n{text_val}', text_val=text_val)
        start_text = t('⏳ <b>Сообщение от админа отправляется всем активным пользователям...</b>')
        done_text = t('✅ <b>Сообщение от админа успешно отправлено!</b>')
    else:
        outgoing_text = text_val
        start_text = t('⏳ <b>Рассылка запущена в фоновом режиме...</b>')
        done_text = t('✅ <b>Рассылка успешно завершена!</b>')

    await callback.message.edit_text(start_text, parse_mode="HTML")
    await callback.answer()

    async def run_broadcast_task():
        async with async_session() as session:
            if segment == "nopay":
                from app.services import get_never_payer_nicknamed_targets
                users = await get_never_payer_nicknamed_targets(session)
            else:
                users = (await session.execute(select(User.telegram_id).where(User.status == "active"))).scalars().all()

        sent = 0
        failed = 0
        batch_size = 250
        total = len(users)
        for offset in range(0, total, batch_size):
            batch = users[offset:offset + batch_size]
            batch_sent, batch_failed = await _send_broadcast_batch(
                bot,
                batch,
                outgoing_text,
            )
            sent += batch_sent
            failed += batch_failed
            processed = min(offset + len(batch), total)

            # На большой базе админ видит прогресс, а не одно и то же сообщение
            # несколько минут подряд. Обновляем не чаще одного раза на 1000 адресатов.
            if processed % 1000 < batch_size or processed == total:
                try:
                    await callback.message.edit_text(
                        t('{start_text}\n\nОтправлено: <b>{processed}/{total}</b>.', start_text=start_text, processed=processed, total=total),
                        parse_mode="HTML",
                    )
                except Exception:
                    pass

        try:
            await bot.send_message(
                callback.from_user.id,
                t('{done_text}\n\nСообщение доставлено <b>{sent}</b> пользователям. Ошибок доставки: <b>{failed}</b>.', done_text=done_text, sent=sent, failed=failed),
                parse_mode="HTML"
            )
        except Exception:
            pass

    # Фоновая asyncio-задача исчезает после ответа Vercel webhook-функции.
    # Используем общий runner: на Vercel он дожидается завершения, а на
    # постоянном polling-хосте продолжает отправку в фоне.
    await _run_report_job(run_broadcast_task)


# =========================
# USER MGMT
# =========================
@router.callback_query(F.data.startswith("admin_manage_users"))
async def admin_manage_users(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id): return
    await state.clear()
    
    parts = callback.data.split(":")
    offset = int(parts[1]) if len(parts) > 1 else 0
    limit = 8
    
    async with async_session() as session:
        total = (await session.execute(select(func.count(User.id)))).scalar_one()
        users = (await session.execute(select(User).order_by(User.id.desc()).offset(offset).limit(limit))).scalars().all()
        
    text = t('👥 <b>Управление пользователями ({arg0}-{arg1} из {total})</b>\n\nВыбери пользователя для управления:', arg0=offset + 1, arg1=min(offset + limit, total), total=total)
    
    kb_rows = []
    for u in users:
        name = u.display_name or u.username or f"User {u.telegram_id}"
        status_icon = "🚫" if u.status == "banned" else "👤"
        kb_rows.append([InlineKeyboardButton(
            text=f"{status_icon} {name[:18]} (ID: {u.telegram_id})",
            callback_data=f"admin_select_user:{u.id}"
        )])
        
    # Navigation row
    nav_row = []
    if offset > 0:
        nav_row.append(InlineKeyboardButton(text=t('◀️ Назад'), callback_data=f"admin_manage_users:{max(0, offset - limit)}"))
    if offset + limit < total:
        nav_row.append(InlineKeyboardButton(text=t('Вперед ▶️'), callback_data=f"admin_manage_users:{offset + limit}"))
        
    if nav_row:
        kb_rows.append(nav_row)
        
    kb_rows.append([InlineKeyboardButton(text=t('🔎 Поиск по нику/ID'), callback_data="admin_user_search")])
    kb_rows.append([InlineKeyboardButton(text="🧭 Назначить смотрящего по ID/@username", callback_data="admin_assign_curator_start")])
    kb_rows.append([InlineKeyboardButton(text=t('◀️ Админ-панель'), callback_data="admin_center")])
    
    await _safe_edit(callback, text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))
    await callback.answer()


@router.callback_query(F.data == "admin_user_search")
async def admin_user_search_start(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    await state.set_state(AdminUserState.waiting_user_search)
    await callback.message.answer(
        t('🔎 <b>Поиск пользователя</b>\n\nВведи ник (можно частично, регистр не важен) или Telegram ID.\nПокажу до 8 совпадений:'),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_manage_users:0")
        ]]),
    )
    await callback.answer()


@router.message(AdminUserState.waiting_user_search)
async def admin_user_search_process(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id):
        return
    from app.services import search_users_admin
    query_text = (message.text or "").strip()
    await state.clear()

    async with async_session() as session:
        found = await search_users_admin(session, query_text)

    back_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('◀️ Назад к списку'), callback_data="admin_manage_users:0")]
    ])
    if not found:
        await message.answer(
            t('🔎 По запросу «{arg0}» никого не нашлось.', arg0=escape(query_text)),
            parse_mode="HTML",
            reply_markup=back_kb,
        )
        return

    kb_rows = []
    for u in found:
        name = u.display_name or u.username or f"User {u.telegram_id}"
        status_icon = "🚫" if u.status == "banned" else "👤"
        kb_rows.append([InlineKeyboardButton(
            text=f"{status_icon} {name[:24]} (ID: {u.telegram_id})",
            callback_data=f"admin_select_user:{u.id}"
        )])
    kb_rows.append([InlineKeyboardButton(text=t('◀️ Назад к списку'), callback_data="admin_manage_users:0")])
    await message.answer(
        t('🔎 <b>Найдено: {arg0}</b> (показано до 8). Выбери пользователя:', arg0=len(found)),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
    )


async def show_user_profile(callback: CallbackQuery, user_id: int):
    async with async_session() as session:
        user = await get_user_by_id(session, user_id)
        if not user:
            return False
            
    from app.user_handlers import is_vip
    status_text = t('🚫 Забанен') if user.status == "banned" else t('✅ Активен')
    vip_text = t('👑 Да') if is_vip(user) else t('❌ Нет')
    
    text = (

        t("👤 <b>Управление пользователем:</b> <a href='tg://user?id={telegram_id}'>{arg1}</a>\n\n• <b>Telegram ID:</b> <code>{telegram_id}</code>\n• <b>Username:</b> {arg2}\n• <b>Никнейм в БД:</b> {arg3}\n• <b>Баланс:</b> <b>{balance}</b> монет\n• <b>Серия бонусов:</b> {bonus_streak} дней\n• <b>Уровень/XP:</b> Lvl {level} ({xp} XP)\n• <b>Статус:</b> {status_text}\n• <b>VIP статус:</b> {vip_text}\n", telegram_id=user.telegram_id, arg1=user.display_name or user.username or user_id, arg2=('@' + user.username) if user.username else t('отсутствует'), arg3=user.display_name or t('отсутствует'), balance=user.balance, bonus_streak=user.bonus_streak, level=user.level, xp=user.xp, status_text=status_text, vip_text=vip_text)

    )
    
    ban_label = t('✅ Разбанить') if user.status == "banned" else t('🚫 Забанить')
    
    kb_rows = [
        [
            InlineKeyboardButton(text=t('✏️ Поменять ник'), callback_data=f"admin_user_edit_nick_start:{user_id}"),
            InlineKeyboardButton(text=t('💰 Выдать монеты'), callback_data=f"admin_user_give_coins_start:{user_id}"),
        ],
        [
            InlineKeyboardButton(text=ban_label, callback_data=f"admin_user_toggle_ban:{user_id}"),
            InlineKeyboardButton(text=t('✉️ Личное сообщение'), callback_data=f"admin_user_send_msg_start:{user_id}"),
        ],
        [InlineKeyboardButton(text=t('🔎 Всеобъемлющее досье'), callback_data=f"admin_user_dossier_detailed:{user_id}")],
    ]
    if is_super_admin(callback.from_user.id):
        kb_rows.append([InlineKeyboardButton(text=t('📄 Экспорт PDF'), callback_data=f"admin_user_export_pdf:{user_id}")])
    kb_rows.append([InlineKeyboardButton(text=t('◀️ Назад к списку'), callback_data="admin_manage_users:0")])
    kb = InlineKeyboardMarkup(inline_keyboard=kb_rows)
    
    await _safe_edit(callback, text, parse_mode="HTML", reply_markup=kb)
    return True


@router.callback_query(F.data.startswith("admin_select_user:"))
async def admin_select_user(callback: CallbackQuery):

    if not await check_admin(callback.from_user.id): return
    
    user_id = int(callback.data.split(":", 1)[1])
    async with async_session() as session:
        user = await get_user_by_id(session, user_id)
        if not user:
            await callback.answer(t('Пользователь не найден в базе.'), show_alert=True)
            return
            
    from app.user_handlers import is_vip
    status_text = t('🚫 Забанен') if user.status == "banned" else t('✅ Активен')
    vip_text = t('👑 Да') if is_vip(user) else t('❌ Нет')
    
    text = (

        t("👤 <b>Управление пользователем:</b> <a href='tg://user?id={telegram_id}'>{arg1}</a>\n\n• <b>Telegram ID:</b> <code>{telegram_id}</code>\n• <b>Username:</b> {arg2}\n• <b>Никнейм в БД:</b> {arg3}\n• <b>Баланс:</b> <b>{balance}</b> монет\n• <b>Серия бонусов:</b> {bonus_streak} дней\n• <b>Уровень/XP:</b> Lvl {level} ({xp} XP)\n• <b>Статус:</b> {status_text}\n• <b>VIP статус:</b> {vip_text}\n", telegram_id=user.telegram_id, arg1=user.display_name or user.username or user_id, arg2=('@' + user.username) if user.username else t('отсутствует'), arg3=user.display_name or t('отсутствует'), balance=user.balance, bonus_streak=user.bonus_streak, level=user.level, xp=user.xp, status_text=status_text, vip_text=vip_text)

    )
    
    ban_label = t('✅ Разбанить') if user.status == "banned" else t('🚫 Забанить')
    
    kb_rows = [
        [
            InlineKeyboardButton(text=t('✏️ Поменять ник'), callback_data=f"admin_user_edit_nick_start:{user_id}"),
            InlineKeyboardButton(text=t('💰 Выдать монеты'), callback_data=f"admin_user_give_coins_start:{user_id}"),
        ],
        [
            InlineKeyboardButton(text=ban_label, callback_data=f"admin_user_toggle_ban:{user_id}"),
            InlineKeyboardButton(text=t('✉️ Личное сообщение'), callback_data=f"admin_user_send_msg_start:{user_id}"),
        ],
        [InlineKeyboardButton(text=t('🔎 Всеобъемлющее досье'), callback_data=f"admin_user_dossier_detailed:{user_id}")],
    ]
    if is_super_admin(callback.from_user.id):
        kb_rows.append([InlineKeyboardButton(text=t('📄 Экспорт PDF'), callback_data=f"admin_user_export_pdf:{user_id}")])
    kb_rows.append([InlineKeyboardButton(text=t('◀️ Назад к списку'), callback_data="admin_manage_users:0")])
    kb = InlineKeyboardMarkup(inline_keyboard=kb_rows)
    
    await _safe_edit(callback, text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.startswith("admin_user_export_pdf:"))
async def admin_user_export_pdf(callback: CallbackQuery):
    if not is_super_admin(callback.from_user.id):
        await callback.answer(t('Только супер-админ.'), show_alert=True)
        return

    user_id = int(callback.data.split(":", 1)[1])
    await callback.answer()
    await callback.message.answer(t('⏳ Готовлю подробный PDF-отчёт по пользователю...'))

    async def _runner() -> None:
        pdf_path = None
        try:
            async with async_session() as session:
                user = await get_user_by_id(session, user_id)
                if not user:
                    await callback.bot.send_message(callback.from_user.id, t('❌ Пользователь не найден.'))
                    return
                telegram_id = user.telegram_id

            pdf_path, filename = await build_user_report_pdf(telegram_id)
            await callback.bot.send_document(
                callback.from_user.id,
                FSInputFile(str(pdf_path), filename=filename),
                caption=t('📄 PDF-отчёт по пользователю <code>{telegram_id}</code> готов.', telegram_id=telegram_id),
                parse_mode="HTML",
            )
        except Exception as e:
            logger.exception("Failed to build admin user PDF report")
            await callback.bot.send_message(
                callback.from_user.id,
                t('❌ Не удалось собрать PDF по пользователю. Ошибка: {arg0}', arg0=escape(str(e))),
                parse_mode="HTML",
            )
        finally:
            if pdf_path:
                try:
                    os.remove(pdf_path)
                except Exception:
                    pass

    await _run_report_job(_runner)


@router.callback_query(F.data.startswith("admin_user_edit_nick_start:"))
async def cb_admin_user_edit_nick_start(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id): return
    user_id = int(callback.data.split(":", 1)[1])
    await state.update_data(target_user_id=user_id)
    await state.set_state(AdminUserState.waiting_new_nickname)
    await _safe_edit(
        callback,
        t('✏️ <b>Изменение никнейма пользователя</b>\n\nОтправь мне <b>новый никнейм</b> для этого пользователя:\n• От 4 до 20 символов\n• Буквы, цифры, _ и -\n• Без точек, ? и User&lt;id&gt;'),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('❌ Отмена'), callback_data=f"admin_select_user:{user_id}")]
        ])
    )
    await callback.answer()


@router.message(AdminUserState.waiting_new_nickname)
async def process_admin_user_edit_nick(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id): return
    new_nick = (message.text or "").strip()
    
    data = await state.get_data()
    user_id = data.get("target_user_id")
    if not user_id:
        await state.clear()
        return
        
    from app.services import validate_nickname_format, is_placeholder_nickname
    ok, err = validate_nickname_format(new_nick)
    if not ok:
        await message.answer(t('❌ {err}\nВведи снова:', err=err))
        return

    async with async_session() as session:
        user = await get_user_by_id(session, user_id)
        if not user:
            await message.answer(t('Пользователь не найден.'))
            await state.clear()
            return

        if is_placeholder_nickname(new_nick, user.telegram_id):
            await message.answer(t('❌ Ник вида User&lt;id&gt; запрещён. Введи нормальный ник:'))
            return

        exists = (await session.execute(
            select(User).where(User.display_name == new_nick, User.id != user.id)
        )).scalars().first()
        if exists:
            await message.answer(t('❌ Этот ник уже занят другим пользователем. Введи другой ник:'))
            return

        old_nick = user.display_name
        user.display_name = new_nick
        user.nickname_set = True
        await session.commit()
        
    await message.answer(
        t('✅ Никнейм пользователя успешно изменен!\n\n• Старый ник: <b>{arg0}</b>\n• Новый ник: <b>{new_nick}</b>', arg0=old_nick or 'не задан', new_nick=new_nick),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('◀️ Назад к пользователю'), callback_data=f"admin_select_user:{user_id}")]
        ])
    )
    await state.clear()


@router.callback_query(F.data.startswith("admin_user_give_coins_start:"))
async def cb_admin_user_give_coins_start(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id): return
    user_id = int(callback.data.split(":", 1)[1])
    await state.update_data(target_user_id=user_id)
    await state.set_state(AdminUserState.waiting_coins_amount)
    
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="+10 🪙", callback_data=f"admin_user_give_coins_exec:{user_id}:10"),
            InlineKeyboardButton(text="+50 🪙", callback_data=f"admin_user_give_coins_exec:{user_id}:50"),
            InlineKeyboardButton(text="+100 🪙", callback_data=f"admin_user_give_coins_exec:{user_id}:100"),
            InlineKeyboardButton(text="+500 🪙", callback_data=f"admin_user_give_coins_exec:{user_id}:500"),
        ],
        [
            InlineKeyboardButton(text="-10 🪙", callback_data=f"admin_user_give_coins_exec:{user_id}:-10"),
            InlineKeyboardButton(text="-50 🪙", callback_data=f"admin_user_give_coins_exec:{user_id}:-50"),
            InlineKeyboardButton(text="-100 🪙", callback_data=f"admin_user_give_coins_exec:{user_id}:-100"),
            InlineKeyboardButton(text="-500 🪙", callback_data=f"admin_user_give_coins_exec:{user_id}:-500"),
        ],
        [InlineKeyboardButton(text=t('💳 По переводу на карту (₽ → монеты)'), callback_data=f"admin_user_card_start:{user_id}")],
        [InlineKeyboardButton(text=t('❌ Отмена'), callback_data=f"admin_select_user:{user_id}")]
    ])

    await _safe_edit(
        callback,
        t('💰 <b>Начисление или списание монет</b>\n\nИспользуй быстрые кнопки ниже для начисления/списания монет в один клик,\nлибо отправь число сообщением (например, <code>150</code> или <code>-50</code>).\n\nДля перевода на карту нажми «💳 По переводу на карту»: введи сумму в рублях, конвертер покажет монеты и дождётся вашего подтверждения.'),
        parse_mode="HTML",
        reply_markup=kb
    )
    await callback.answer()


@router.callback_query(F.data.startswith("admin_user_card_start:"))
async def cb_admin_user_card_start(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id): return
    user_id = int(callback.data.split(":", 1)[1])
    await state.update_data(target_user_id=user_id)
    await state.set_state(AdminUserState.waiting_card_rub)
    await callback.message.answer(
        t('💳 <b>Конвертер перевода на карту</b>\n\nВведите сумму перевода в рублях (например, <code>100</code>). Конвертер покажет, сколько монет это даст, и дождётся вашего подтверждения — без него монеты не зачислятся.'),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=t('❌ Отмена'), callback_data=f"admin_select_user:{user_id}")
        ]])
    )
    await callback.answer()


@router.message(AdminUserState.waiting_card_rub)
async def process_admin_user_card_rub(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id): return
    val = (message.text or "").strip().replace(",", ".")
    try:
        amount_rub = Decimal(val)
    except Exception:
        await message.answer(t('❌ Некорректная сумма. Отправь сумму в рублях, например <code>100</code>.'), parse_mode="HTML")
        return
    if not amount_rub.is_finite() or amount_rub <= 0:
        await message.answer(t('❌ Сумма перевода должна быть положительным числом.'))
        return

    data = await state.get_data()
    user_id = data.get("target_user_id")
    if not user_id:
        await state.clear()
        await message.answer(t('❌ Сессия устарела. Открой пользователя в админке заново.'))
        return

    async with async_session() as session:
        user = await get_user_by_id(session, user_id)
        if not user:
            await state.clear()
            await message.answer(t('❌ Пользователь не найден.'))
            return
        telegram_id = user.telegram_id
        balance = user.balance

    await _show_card_converter_confirm(
        message, state, telegram_id=telegram_id, amount_rub=amount_rub,
        user_id=user_id, balance=balance, back_callback=f"admin_select_user:{user_id}",
    )


def _can_manage_target(admin_telegram_id: int, target: User | None) -> bool:
    """Обычный (назначенный через БД) админ не может банить/менять баланс
    супер-админам из ADMINS и другим админам — только супер-админ."""
    if target is None:
        return True
    if is_super_admin(admin_telegram_id):
        return True
    if is_super_admin(target.telegram_id) or getattr(target, "is_admin", False):
        return target.telegram_id == admin_telegram_id
    return True


async def _apply_admin_balance_change(bot, admin_telegram_id: int, user_id: int, amount: Decimal, details: str) -> User:
    async with async_session() as session:
        admin = await get_user(session, admin_telegram_id)
        target = await get_user_by_id(session, user_id)
        if target is not None and not _can_manage_target(admin_telegram_id, target):
            raise AdminBalanceError(t('⛔ Менять баланс администраторам может только супер-админ.'))
        try:
            user = await adjust_balance_by_admin(
                session,
                user_id,
                amount,
                admin.id if admin else None,
                details=f"{details}; admin_telegram_id={admin_telegram_id}",
            )
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        telegram_id = user.telegram_id
        new_balance = user.balance

    action = t('начислил') if amount > 0 else t('списал')
    try:
        await bot.send_message(
            telegram_id,
            t('💰 Администратор {action} <b>{arg1}</b> монет.\nТвой баланс: <b>{new_balance}</b> монет.', action=action, arg1=abs(amount), new_balance=new_balance),
            parse_mode="HTML",
        )
    except Exception:
        # The balance change is already committed. Keep the admin operation
        # successful, but record delivery failures so support can distinguish
        # a failed notification from a failed credit.
        logger.exception(
            "Could not notify user after admin balance change: telegram_id=%s user_id=%s amount=%s",
            telegram_id,
            user.id,
            amount,
        )
    return user


@router.callback_query(F.data.startswith("admin_user_give_coins_exec:"))
async def cb_admin_user_give_coins_exec(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id): return
    parts = callback.data.split(":")
    user_id = int(parts[1])
    amount = Decimal(parts[2])
    try:
        user = await _apply_admin_balance_change(
            callback.bot, callback.from_user.id, user_id, amount, t('Быстрые кнопки баланса')
        )
    except AdminBalanceError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    except Exception:
        logger.exception("Admin balance change failed")
        await callback.answer(t('Не удалось изменить баланс. Попробуй ещё раз.'), show_alert=True)
        return

    await callback.answer(
        t('✅ {arg0} {arg1}. Баланс: {balance}', arg0='Начислено' if amount > 0 else 'Списано', arg1=abs(amount), balance=user.balance),
        show_alert=True,
    )
    await state.clear()
    await show_user_profile(callback, user_id)


@router.message(AdminUserState.waiting_coins_amount)
async def process_admin_user_give_coins(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id): return
    val = (message.text or "").strip().replace(",", ".")
    try:
        amount = Decimal(val)
    except Exception:
        await message.answer(t('❌ Некорректная сумма. Отправь число, например <code>100</code> или <code>-50</code>.'), parse_mode="HTML")
        return

    data = await state.get_data()
    user_id = data.get("target_user_id")
    if not user_id:
        await state.clear()
        await message.answer(t('❌ Сессия устарела. Открой пользователя в админке заново.'))
        return

    try:
        user = await _apply_admin_balance_change(
            message.bot, message.from_user.id, user_id, amount, t('Ручное изменение баланса')
        )
    except AdminBalanceError as exc:
        await message.answer(f"❌ {escape(str(exc))}", parse_mode="HTML")
        return
    except Exception:
        logger.exception("Admin balance change failed")
        await message.answer(t('❌ Не удалось изменить баланс. Попробуй ещё раз.'))
        return

    status_msg = t('начислено') if amount > 0 else t('списано')
    await message.answer(
        t('✅ Пользователю {status_msg} <b>{arg1}</b> монет.\n\n• Новый баланс: <b>{balance}</b> монет.', status_msg=status_msg, arg1=abs(amount), balance=user.balance),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('◀️ Назад к пользователю'), callback_data=f"admin_select_user:{user_id}")]
        ]),
    )
    await state.clear()


@router.callback_query(F.data.startswith("admin_user_toggle_ban:"))
async def cb_admin_user_toggle_ban(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id): return
    
    user_id = int(callback.data.split(":", 1)[1])
    async with async_session() as session:
        user = await get_user_by_id(session, user_id)
        if not user:
            await callback.answer(t('Пользователь не найден.'))
            return
        if not _can_manage_target(callback.from_user.id, user):
            await callback.answer(t('⛔ Банить администраторов может только супер-админ.'), show_alert=True)
            return
            
        if user.status == "banned":
            user.status = "active"
            action = "unbanned"
            msg = t('Пользователь {arg0} разбанен.', arg0=user.display_name or user_id)
        else:
            user.status = "banned"
            action = "banned"
            msg = t('Пользователь {arg0} заблокирован!', arg0=user.display_name or user_id)
            
        await session.commit()
        await callback.answer(msg, show_alert=True)
        
    await show_user_profile(callback, user_id)


@router.callback_query(F.data.startswith("admin_user_send_msg_start:"))
async def cb_admin_user_send_msg_start(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id): return
    user_id = int(callback.data.split(":", 1)[1])
    await state.update_data(target_user_id=user_id)
    await state.set_state(AdminUserState.waiting_message_text)
    await _safe_edit(
        callback,
        t('✉️ <b>Личное сообщение от бота</b>\n\nОтправь мне текст сообщения, которое хочешь доставить этому пользователю лично от имени бота:'),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('❌ Отмена'), callback_data=f"admin_select_user:{user_id}")]
        ])
    )
    await callback.answer()


@router.message(AdminUserState.waiting_message_text)
async def process_admin_user_send_msg(message: Message, state: FSMContext, bot):
    if not await check_admin(message.from_user.id):
        return
    text_val = (message.text or "").strip()
    if not text_val:
        await message.answer(t('❌ Сообщение не может быть пустым. Введи текст:'))
        return

    data = await state.get_data()
    user_id = data.get("target_user_id")
    if not user_id:
        await state.clear()
        return

    async with async_session() as session:
        user = await get_user_by_id(session, user_id)
        if not user:
            await message.answer(t('❌ Пользователь не найден.'))
            await state.clear()
            return
        telegram_id = user.telegram_id

    try:
        await bot.send_message(
            telegram_id,
            t('✉️ <b>Сообщение от администрации бота:</b>\n\n{text_val}', text_val=text_val),
            parse_mode="HTML",
        )
        await message.answer(
            t('✅ Сообщение успешно отправлено в личные сообщения пользователю!'),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=t('◀️ К админам'), callback_data="admin_manage_users:0")]
            ])
        )
    except Exception as e:
        await message.answer(
            t('❌ Не удалось отправить сообщение в Telegram. Ошибка: {e}', e=e),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=t('◀️ К админам'), callback_data="admin_manage_users:0")]
            ])
        )
    await state.clear()


@router.callback_query(F.data.startswith("admin_user_dossier_detailed:"))
async def cb_admin_user_dossier_detailed(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id): return
    
    user_id = int(callback.data.split(":", 1)[1])
    async with async_session() as session:
        d = await get_user_dossier(session, user_id)
        if not d:
            await callback.answer(t('Пользователь не найден.'), show_alert=True)
            return
        from app.user_handlers import is_vip
        user = d["user"]
        styled_name = await get_styled_display_name(session, user, card=True)
    
    text = (
        t("🔍 <b>ПОЛНОЕ СЛЕДСТВЕННОЕ ДОСЬЕ ПОЛЬЗОВАТЕЛЯ</b>\n━━━━━━━━━━━━━━━━━━━━━━━━\n👤 <b>Профиль:</b> <a href='tg://user?id={telegram_id}'>{styled_name}</a>\n• <b>Telegram ID:</b> <code>{telegram_id}</code>\n• <b>Username:</b> {arg2}\n• <b>Никнейм в БД:</b> {arg3}\n• <b>Роль доступа:</b> {arg4}\n• <b>Баланс:</b> <b>{balance}</b> монет\n• <b>VIP статус:</b> {arg6}\n• <b>Рефералы:</b> пригласил <b>{referrals_count}</b> юзеров (заработал {referral_earnings} монет)\n• <b>Дата регистрации:</b> {arg9}\n\n📈 <b>Активность и контент:</b>\n• <b>Загружено файлов:</b> {arg10} шт. (Средний рейтинг: ★ {arg11})\n• <b>Просмотрено файлов:</b> {arg12} шт.\n• <b>Оставлено комментариев:</b> {arg13} шт.\n• <b>Поставлено реакций:</b> {arg14} шт.\n\n💰 <b>Финансовый аудит:</b>\n• <b>Заработано (за всё время):</b> +{arg15} монет\n• <b>Потрачено (за всё время):</b> {arg16} монет\n• <b>Заработано за неделю:</b> +{arg17} монет\n• <b>Потрачено за неделю:</b> {arg18} монет\n• <b>Выдано администратором:</b> +{arg19} монет\n\n🎮 <b>Игровая статистика:</b>\n• <b>Сыграно игр:</b> {arg20} раз (Чистая прибыль: {arg21} монет)\n• <b>Крупные выигрыши (>50):</b> {arg22} раз\n", telegram_id=user.telegram_id, styled_name=styled_name, arg2=('@' + user.username) if user.username else 'нет', arg3=user.display_name or t('не установлен'), arg4=d['role_label'], balance=user.balance, arg6=t('👑 Активен до {date}', date=user.vip_until.strftime('%d.%m.%Y')) if is_vip(user) else t('❌ Нет'), referrals_count=user.referrals_count, referral_earnings=user.referral_earnings, arg9=user.created_at.strftime('%d.%m.%Y %H:%M'), arg10=d['videos_uploaded'], arg11=d['avg_rating'], arg12=d['videos_watched'], arg13=d['comments_count'], arg14=d['reactions_count'], arg15=d['total_earned'], arg16=d['total_spent'], arg17=d['weekly_earned'], arg18=d['weekly_spent'], arg19=d['admin_given'], arg20=d['games_count'], arg21=d['game_profit'], arg22=len(d['suspicious_games']))
    )
    
    if d["action_logs"]:
        text += t('\n📝 <b>Последние действия в системе:</b>\n')
        for log in d["action_logs"][:5]:
            text += f" • <code>{log.created_at.strftime('%H:%M')}</code> | {log.action}: {log.details or ''}\n"
            
    if d["balance_logs"]:
        text += t('\n💸 <b>Последние изменения баланса:</b>\n')
        for log in d["balance_logs"][:5]:
            sign = "+" if log.amount >= 0 else ""
            text += f" • <code>{log.created_at.strftime('%d.%m %H:%M')}</code> | <b>{sign}{log.amount}</b> ({log.source})\n"
            
    buttons = []
    if d['videos_uploaded'] > 0:
        buttons.append([InlineKeyboardButton(text=t('🎬 Загруженные видео'), callback_data=f"admin_view_user_videos:{user_id}:0")])
    buttons.append([InlineKeyboardButton(text=t('◀️ Назад к управлению'), callback_data=f"admin_select_user:{user_id}")])
    kb = InlineKeyboardMarkup(inline_keyboard=buttons)
    
    if len(text) > 4000:
        text = text[:4000] + "\n..."
        
    await _safe_edit(callback, text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.startswith("admin_view_user_videos:"))
async def cb_admin_view_user_videos(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id): return
    
    parts = callback.data.split(":")
    user_id = int(parts[1])
    offset = int(parts[2])
    
    async with async_session() as session:
        user = await get_user_by_id(session, user_id)
        if not user:
            await callback.answer(t('Пользователь не найден'), show_alert=True)
            return
            
        total = (await session.execute(
            select(func.count(Video.id)).where(Video.uploader_user_id == user.id)
        )).scalar_one()
        
        if total == 0:
            await callback.answer(t('Нет загруженных видео'), show_alert=True)
            return
            
        video = (await session.execute(
            select(Video).where(Video.uploader_user_id == user.id).order_by(Video.id.desc()).offset(offset).limit(1)
        )).scalar_one_or_none()
        
        if not video:
            await callback.answer(t('Видео не найдено'), show_alert=True)
            return

    nav_row = []
    if offset > 0:
        nav_row.append(InlineKeyboardButton(text=t('◀️ Пред.'), callback_data=f"admin_view_user_videos:{user_id}:{offset-1}"))
    if offset < total - 1:
        nav_row.append(InlineKeyboardButton(text=t('След. ▶️'), callback_data=f"admin_view_user_videos:{user_id}:{offset+1}"))
        
    kb_rows = []
    if nav_row:
        kb_rows.append(nav_row)
    kb_rows.append([InlineKeyboardButton(text=t('🔎 Назад к досье'), callback_data=f"admin_user_dossier_detailed:{user_id}")])
    kb = InlineKeyboardMarkup(inline_keyboard=kb_rows)
    
    caption = t('🎬 <b>Загруженное видео пользователя</b> ({arg0}/{total})\nID: {id} | Статус: {status}\nОпубликовано: {arg4}', arg0=offset+1, total=total, id=video.id, status=video.status, arg4=video.created_at.strftime('%d.%m.%Y %H:%M'))
    
    try:
        await callback.message.delete()
    except Exception:
        pass

    try:

        if video.content_type == "photo":

            await callback.message.answer_photo(

                video.telegram_file_id,

                caption=caption,

                parse_mode="HTML",

                reply_markup=kb

            )

        else:

            await callback.message.answer_video(

                video.telegram_file_id,

                caption=caption,

                parse_mode="HTML",

                reply_markup=kb

            )

    except Exception as e:
        await callback.message.answer(t('⚠️ Ошибка при отправке видео: {e}', e=e))

    await callback.answer()


def _format_admin_extended_stats(stats: dict) -> str:
    """Собирает короткую, читаемую без прокрутки сводку для Telegram."""
    audience = stats["audience"]
    content = stats["content"]
    economy = stats["economy"]
    moderation = stats["moderation"]
    engagement = stats["engagement"]

    change = audience["registration_change_pct"]
    if change is None:
        growth = t('недостаточно данных для сравнения')
    elif change > 0:
        growth = t('↗️ +{change:.0f}% к предыдущим 7 дням', change=change)
    elif change < 0:
        growth = t('↘️ {change:.0f}% к предыдущим 7 дням', change=change)
    else:
        growth = t('→ без изменений к предыдущим 7 дням')

    pending_content_age = (
        t(', старейшая {content_pending_age:.0f} ч', content_pending_age=content_pending_age)
        if (content_pending_age := moderation["oldest_pending_content_age_hours"]) >= 1 else ""
    )
    pending_report_age = (
        t(', старейшая {report_pending_age:.0f} ч', report_pending_age=report_pending_age)
        if (report_pending_age := moderation["oldest_report_age_hours"]) >= 1 else ""
    )

    return (
        t('📊 <b>Оперативная статистика</b>\n<i>Периодные показатели — за последние 7 дней.</i>\n\n<b>👥 Аудитория</b>\nВсего: <b>{arg0}</b> · активных аккаунтов: <b>{arg1}</b> · VIP: <b>{arg2}</b>\nПрирост: <b>+{arg3}</b> за 24 ч · <b>+{arg4}</b> за 7 дн. ({growth})\nАктивность: DAU <b>{arg6}</b> · WAU <b>{arg7}</b> · MAU <b>{arg8}</b> · липкость <b>{arg9:.1f}%</b>\nОнбординг: правила <b>{arg10:.1f}%</b> · ник <b>{arg11:.1f}%</b> · платят <b>{arg12:.1f}%</b>\n\n<b>🎬 Контент и вовлечение</b>\nЗа 7 дн.: <b>{arg13}</b> загрузок от <b>{arg14}</b> авторов · <b>{arg15}</b> просмотров от <b>{arg16}</b> зрителей\nОбсуждение: <b>{arg17}</b> комментариев · <b>{arg18}</b> реакций · средняя оценка <b>{arg19:.2f}/5</b>\nМодерация контента: ожидает <b>{arg20}</b>{pending_content_age} · одобрено <b>{arg22:.1f}%</b>\n\n<b>💰 Экономика</b>\nБаланс в системе: <b>{arg23:.2f}</b> монет\nЗа 7 дн.: начислено <b>+{arg24:.2f}</b> · списано <b>−{arg25:.2f}</b> · чистый поток <b>{arg26:+.2f}</b>\nОплаты: <b>{arg27}</b> на <b>{arg28}</b> Stars от <b>{arg29}</b> пользователей\n\n<b>🛡 Очереди и обратная связь</b>\nЖалобы: ожидает <b>{arg30}</b>{pending_report_age} · новых за 7 дн. <b>{arg32}</b>\nОпросы: активных <b>{arg33}</b> · ответов за 7 дн. <b>{arg34}</b>', arg0=stats['users'], arg1=audience['active_accounts'], arg2=stats['vip'], arg3=audience['new_users_1d'], arg4=audience['new_users_7d'], growth=growth, arg6=audience['dau'], arg7=audience['wau'], arg8=audience['mau'], arg9=audience['sticky_pct'], arg10=audience['rules_accept_rate_pct'], arg11=audience['nickname_rate_pct'], arg12=audience['payer_conversion_pct'], arg13=content['uploads_7d'], arg14=content['creators_7d'], arg15=content['views_7d'], arg16=content['viewers_7d'], arg17=content['comments_7d'], arg18=content['reactions_7d'], arg19=content['average_rating'], arg20=content['pending'], pending_content_age=pending_content_age, arg22=content['approval_rate_pct'], arg23=stats['total_balance_in_system'], arg24=economy['coins_in_7d'], arg25=economy['coins_out_7d'], arg26=economy['net_coins_7d'], arg27=economy['payments_7d'], arg28=economy['paid_stars_7d'], arg29=economy['payers_7d'], arg30=moderation['reports_pending'], pending_report_age=pending_report_age, arg32=moderation['reports_7d'], arg33=engagement['polls_active'], arg34=engagement['poll_responses_7d'])
    )


@router.callback_query(F.data == "admin_extended_stats")
async def admin_extended_stats(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        return
    async with async_session() as session:
        stats = await get_admin_extended_stats(session)

    rows = [[InlineKeyboardButton(text=t('🔄 Обновить'), callback_data="admin_extended_stats")]]
    if is_super_admin(callback.from_user.id):
        rows.append([InlineKeyboardButton(text=t('📊 Экспорт PDF по боту'), callback_data="admin_export_bot_pdf")])
        rows.append([InlineKeyboardButton(text=t('👥 Экспорт PDF по всем пользователям'), callback_data="admin_export_all_users_pdf")])
    rows.append([InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_center")])

    await _safe_edit(
        callback,
        _format_admin_extended_stats(stats),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await callback.answer()


@router.callback_query(F.data == "admin_export_bot_pdf")
async def admin_export_bot_pdf(callback: CallbackQuery):
    if not is_super_admin(callback.from_user.id):
        await callback.answer(t('Только супер-админ.'), show_alert=True)
        return
    await callback.answer()
    await callback.message.answer(t('⏳ Готовлю большой отчёт по всему боту: собираю данные и строю диаграммы...'))

    async def _runner() -> None:
        pdf_path = None
        try:
            pdf_path, filename = await build_bot_report_pdf()
            await callback.bot.send_document(
                callback.from_user.id,
                FSInputFile(str(pdf_path), filename=filename),
                caption=t('📊 Подробный PDF-отчёт по боту готов.'),
            )
        except Exception as e:
            logger.exception("Failed to build bot PDF report")
            await callback.bot.send_message(
                callback.from_user.id,
                t('❌ Не удалось собрать PDF по боту. Ошибка: {arg0}', arg0=escape(str(e))),
                parse_mode="HTML",
            )
        finally:
            if pdf_path:
                try:
                    os.remove(pdf_path)
                except Exception:
                    pass

    await _run_report_job(_runner)


@router.callback_query(F.data == "admin_export_all_users_pdf")
async def admin_export_all_users_pdf(callback: CallbackQuery):
    if not is_super_admin(callback.from_user.id):
        await callback.answer(t('Только супер-админ.'), show_alert=True)
        return
    await callback.answer()
    status_msg = await callback.message.answer(
        t('⏳ Готовлю PDF по всем пользователям: собираю данные. Большая база выгружается частями — каждая часть придёт отдельным файлом.')
    )

    async def _runner() -> None:
        paths: list = []
        last_edit = 0.0
        try:
            async def _progress(done: int, total: int, part: int, parts: int) -> None:
                nonlocal last_edit
                loop_now = asyncio.get_running_loop().time()
                if loop_now - last_edit < 4 and done < total:
                    return
                last_edit = loop_now
                with contextlib.suppress(Exception):
                    await status_msg.edit_text(
                        t('⏳ Собираю данные: {done} из {total} пользователей (готово частей: {part} из {parts})',
                          done=done, total=total, part=part, parts=parts)
                    )

            batches: list = []
            single = False
            try:
                batches = await build_all_users_reports_pdf(single_file=True, progress_cb=_progress)
                single = True
            except (ReportLimitError, ReportTimeoutError) as exc:
                # Один файл не получился (база слишком велика или долго собирается) —
                # откатываемся на батчный экспорт и шлём части.
                with contextlib.suppress(Exception):
                    await status_msg.edit_text(
                        t('⏳ Один файл не получился — выгружаю базу частями ({msg}).', msg=escape(str(exc))[:140])
                    )
                batches = await build_all_users_reports_pdf(progress_cb=_progress)

            sent = 0
            total_users = 0
            total_skipped = 0
            for batch in batches:
                if batch.get("path"):
                    paths.append(batch["path"])
                if single:
                    caption = t('👥 PDF по всем пользователям')
                else:
                    caption = t('👥 PDF по всем пользователям — часть {part}/{parts}: пользователи {a}–{b}',
                                part=batch["part"], parts=batch["parts"],
                                a=batch["users_from"], b=batch["users_to"])
                if batch.get("skipped"):
                    caption += t('\n⚠️ Пропущено карточек: {n}', n=batch["skipped"])
                    total_skipped += batch["skipped"]
                if batch.get("path"):
                    await callback.bot.send_document(
                        callback.from_user.id,
                        FSInputFile(str(batch["path"]), filename=batch["filename"]),
                        caption=caption,
                    )
                    sent += 1
                    total_users += batch["users_count"]

            if single:
                text = t('✅ Готово: один файл, пользователей в выгрузке {total}.', total=total_users)
            else:
                text = t('✅ Готово: файлов {files}, пользователей в выгрузке {total}.', files=sent, total=total_users)
            if total_skipped:
                text += t('\n⚠️ Пропущено карточек: {n}', n=total_skipped)
            with contextlib.suppress(Exception):
                await status_msg.edit_text(text)
        except ReportLimitError as e:
            with contextlib.suppress(Exception):
                await status_msg.edit_text(t('⚠️ {msg}', msg=escape(str(e))), parse_mode="HTML")
        except asyncio.TimeoutError:
            with contextlib.suppress(Exception):
                await status_msg.edit_text(
                    t('⏰ Сборка отчёта не уложилась в {limit} секунд. База слишком большая для одного запуска: уменьшите REPORT_BATCH_USERS или повторите позже.',
                      limit=REPORT_TIMEOUT_SECONDS)
                )
        except Exception as e:
            logger.exception("Failed to build all users PDF report")
            with contextlib.suppress(Exception):
                await status_msg.edit_text(
                    t('❌ Не удалось собрать PDF по всем пользователям. Ошибка: {arg0}', arg0=escape(str(e))),
                    parse_mode="HTML",
                )
        finally:
            for path in paths:
                try:
                    os.remove(path)
                except Exception:
                    pass

    await _run_report_job(_runner)


@router.callback_query(F.data == "admin_offers_menu")
async def admin_offers_menu(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    async with async_session() as session:
        counts = await get_offer_moderation_counts(session)

    pending = counts.get("pending", 0)
    approved = counts.get("approved", 0)
    rejected = counts.get("rejected", 0)
    total_offers = sum(counts.values())
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=t('⏳ Офферы на модерации ({pending})', pending=pending),
            callback_data="admin_offers_list:pending:0",
        )],
        [InlineKeyboardButton(
            text=t('📋 Все офферы ({total_offers})', total_offers=total_offers),
            callback_data="admin_offers_list:all:0",
        )],
        [InlineKeyboardButton(text=t('➕ Создать оффер'), callback_data="admin_create_offer")],
        [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_center")],
    ])
    text_value = (
        t('📢 <b>Офферы и реклама</b>\n\n⏳ Ожидают модерации: <b>{pending}</b>\n✅ Одобрено: <b>{approved}</b>\n❌ Отклонено: <b>{rejected}</b>\n\nЗдесь можно открыть заявку, проверить ссылку и одобрить или отклонить её.', pending=pending, approved=approved, rejected=rejected)
    )
    await _safe_edit(callback, text_value, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


_OFFER_PAGE_SIZE = 8
_OFFER_REJECTION_REASONS = {
    "forbidden": "Запрещённый или сомнительный проект",
    "link": "Ссылка не работает или ведёт не на заявленный проект",
    "description": "Недостаточно информации или вводящее в заблуждение описание",
    "other": "Не соответствует требованиям размещения",
}
def _offer_status_text(offer: Offer) -> str:
    labels = {
        "payment_pending": t('💳 ожидает оплаты'),
        "pending": t('⏳ на модерации'),
        "approved": t('✅ одобрен'),
        "rejected": t('❌ отклонён'),
    }
    label = labels.get(offer.status, escape(offer.status))
    if offer.status == "approved" and not offer.is_active:
        return t('{label}, ⏸ выключен', label=label)
    expires_at = get_offer_expires_at(offer)
    if offer.status == "approved" and expires_at and expires_at <= utc_now():
        return t('{label}, ⌛ срок истёк', label=label)
    return label


async def _send_offer_review_notification(bot, offer: Offer) -> None:
    if not offer.creator_user_id:
        return
    async with async_session() as session:
        creator = await get_user_by_id(session, offer.creator_user_id)
    if not creator:
        return
    try:
        if offer.status == "approved":
            await bot.send_message(
                creator.telegram_id,
                t('✅ Твой оффер <b>{arg0}</b> одобрен и опубликован.', arg0=escape(offer.title)),
                parse_mode="HTML",
            )
        elif offer.status == "rejected":
            await bot.send_message(
                creator.telegram_id,
                t('❌ Твой оффер <b>{arg0}</b> отклонён.\nПричина: {arg1}', arg0=escape(offer.title), arg1=escape(offer.rejection_reason or t('Не прошёл модерацию'))),
                parse_mode="HTML",
            )
    except Exception:
        logger.warning("Failed to notify offer creator for offer_id=%s", offer.id)


@router.callback_query(F.data.startswith("admin_offers_list:"))
async def admin_offers_list(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    try:
        _, status, page_raw = callback.data.split(":", 2)
        page = max(0, int(page_raw))
    except (ValueError, AttributeError):
        await callback.answer(t('Некорректная страница.'), show_alert=True)
        return

    async with async_session() as session:
        offers = await get_offers_for_admin(
            session,
            status=status,
            offset=page * _OFFER_PAGE_SIZE,
            limit=_OFFER_PAGE_SIZE + 1,
        )
    has_next_page = len(offers) > _OFFER_PAGE_SIZE
    offers = offers[:_OFFER_PAGE_SIZE]

    title = t('Офферы на модерации') if status == "pending" else t('Все офферы')
    rows = []
    for offer in offers:
        icon = {"pending": "⏳", "approved": "✅", "rejected": "❌", "payment_pending": "💳"}.get(offer.status, "•")
        rows.append([InlineKeyboardButton(
            text=f"{icon} #{offer.id} {offer.title[:38]}",
            callback_data=f"admin_offer_view:{offer.id}",
        )])

    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton(
            text="◀️",
            callback_data=f"admin_offers_list:{status}:{page - 1}",
        ))
    if has_next_page:
        navigation.append(InlineKeyboardButton(
            text="▶️",
            callback_data=f"admin_offers_list:{status}:{page + 1}",
        ))
    if navigation:
        rows.append(navigation)
    rows.append([InlineKeyboardButton(text=t('◀️ К офферам'), callback_data="admin_offers_menu")])

    body = f"📋 <b>{title}</b>\n\n"
    body += t('Выбери заявку:') if offers else t('На этой странице заявок нет.')
    await _safe_edit(
        callback,
        body,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("admin_offer_view:"))
async def admin_offer_view(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    try:
        offer_id = int(callback.data.rsplit(":", 1)[1])
    except (ValueError, AttributeError):
        await callback.answer(t('Некорректный ID.'), show_alert=True)
        return

    async with async_session() as session:
        offer = await get_offer_by_id(session, offer_id)
        creator = await get_user_by_id(session, offer.creator_user_id) if offer and offer.creator_user_id else None
        participants = 0
        if offer:
            from app.models import OfferParticipation
            participants = (await session.execute(
                select(func.count(OfferParticipation.id)).where(OfferParticipation.offer_id == offer.id)
            )).scalar_one() or 0
    if not offer:
        await callback.answer(t('Оффер не найден.'), show_alert=True)
        return

    creator_text = t('Администратор')
    if creator:
        creator_text = f"{escape(get_display_name(creator))} (<code>{creator.telegram_id}</code>)"
    expires_at = get_offer_expires_at(offer)
    expires_text = expires_at.strftime("%d.%m.%Y %H:%M UTC") if expires_at else "—"
    text_value = (
        t('📢 <b>Оффер #{id}</b>\n\n<b>{arg1}</b>\n{arg2}\n\nСтатус: {arg3}\nАвтор: {creator_text}\nСсылка: {arg5}\nНаграды: <b>{reward_preview} + {reward_final}</b> монет\nШтраф: <b>{penalty_unsubscribe}</b> монет\nРазмещение: <b>{placement_cost}</b> монет\nСрок: <b>{duration_days}</b> дней, до {expires_text}\nУчастников: <b>{participants}</b>', id=offer.id, arg1=escape(offer.title), arg2=escape(offer.description), arg3=_offer_status_text(offer), creator_text=creator_text, arg5=escape(offer.channel_url), reward_preview=offer.reward_preview, reward_final=offer.reward_final, penalty_unsubscribe=offer.penalty_unsubscribe, placement_cost=offer.placement_cost, duration_days=offer.duration_days, expires_text=expires_text, participants=participants)
    )
    if offer_budget_remaining(offer) is not None:
        text_value += t(
            '\nБюджет: <b>{spent:.0f} / {total:.0f}</b> монет, остаток <b>{remaining:.0f}</b>',
            spent=to_decimal(offer.budget_spent or 0),
            total=to_decimal(offer.budget_total or 0),
            remaining=offer_budget_remaining(offer),
        )
    if offer.rejection_reason:
        text_value += t('\nПричина отказа: {arg0}', arg0=escape(offer.rejection_reason))

    rows = []
    button_url = normalize_telegram_url(offer.channel_url)
    if button_url:
        rows.append([InlineKeyboardButton(text=t('🔗 Открыть проект'), url=button_url)])
    if offer.status == "pending":
        rows.append([
            InlineKeyboardButton(text=t('✅ Одобрить'), callback_data=f"admin_offer_approve:{offer.id}"),
            InlineKeyboardButton(text=t('❌ Отклонить'), callback_data=f"admin_offer_reject:{offer.id}"),
        ])
    elif offer.status == "approved":
        rows.append([InlineKeyboardButton(
            text=t('⏸ Выключить') if offer.is_active else t('▶️ Включить'),
            callback_data=f"admin_offer_toggle:{offer.id}",
        )])
    rows.extend([
        [InlineKeyboardButton(text=t('⏳ К очереди'), callback_data="admin_offers_list:pending:0")],
        [InlineKeyboardButton(text=t('◀️ К офферам'), callback_data="admin_offers_menu")],
    ])
    await _safe_edit(
        callback,
        text_value,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("admin_offer_approve:"))
async def admin_offer_approve(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    offer_id = int(callback.data.rsplit(":", 1)[1])
    async with async_session() as session:
        offer = await moderate_offer(
            session,
            offer_id,
            approve=True,
            admin_telegram_id=callback.from_user.id,
        )
    if not offer:
        await callback.answer(t('Заявка уже обработана.'), show_alert=True)
        return
    await _send_offer_review_notification(callback.bot, offer)
    await admin_offer_view(callback)


@router.callback_query(F.data.startswith("admin_offer_reject:"))
async def admin_offer_reject(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    offer_id = int(callback.data.rsplit(":", 1)[1])
    rows = [[InlineKeyboardButton(
        text=t(label),
        callback_data=f"admin_offer_reject_reason:{offer_id}:{code}",
    )] for code, label in _OFFER_REJECTION_REASONS.items()]
    rows.append([InlineKeyboardButton(text=t('◀️ Назад'), callback_data=f"admin_offer_view:{offer_id}")])
    await _safe_edit(
        callback,
        t('❌ <b>Причина отклонения оффера</b>\n\nОна будет отправлена автору.'),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("admin_offer_reject_reason:"))
async def admin_offer_reject_reason(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    try:
        _, offer_raw, code = callback.data.split(":", 2)
        offer_id = int(offer_raw)
        reason = t(_OFFER_REJECTION_REASONS[code])
    except (ValueError, KeyError, AttributeError):
        await callback.answer(t('Некорректная причина.'), show_alert=True)
        return
    async with async_session() as session:
        offer = await moderate_offer(
            session,
            offer_id,
            approve=False,
            admin_telegram_id=callback.from_user.id,
            reason=reason,
        )
    if not offer:
        await callback.answer(t('Заявка уже обработана.'), show_alert=True)
        return
    await _send_offer_review_notification(callback.bot, offer)
    await admin_offer_view(callback)


@router.callback_query(F.data.startswith("admin_offer_toggle:"))
async def admin_offer_toggle(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    offer_id = int(callback.data.rsplit(":", 1)[1])
    async with async_session() as session:
        current = await get_offer_by_id(session, offer_id)
        offer = await set_offer_active(
            session,
            offer_id,
            active=not bool(current.is_active) if current else False,
            admin_telegram_id=callback.from_user.id,
        )
    if not offer:
        await callback.answer(t('Оффер не найден или не одобрен.'), show_alert=True)
        return
    await admin_offer_view(callback)


# ============================
# НАСТРОЙКИ БОТА
# ============================

class BotSettingsState(StatesGroup):
    waiting_value = State()
    waiting_welcome_text = State()
    waiting_welcome_banner = State()


# Для каждого поля — простое название и объяснение без внутренних имён
# переменных. Для испанского/португальского интерфейса пока используем английский.
_ADMIN_SETTING_GUIDES = {
    "starting_balance": ("Стартовый баланс", "Starting balance", "Сколько монет получит новый пользователь при первом запуске. На уже зарегистрированных не влияет.", "Coins a new user receives on their first start. Existing users are not affected.", "100"),
    "watch_cost": ("Цена просмотра", "Cost per view", "Сколько монет списывается за один просмотр видео.", "Coins charged for one video view.", "1"),
    "upload_reward": ("Награда за видео", "Video upload reward", "Сколько монет автор получает за одобренное видео.", "Coins an author receives for an approved video.", "10"),
    "photo_upload_reward": ("Награда за фото", "Photo upload reward", "Сколько монет автор получает за одобренное фото.", "Coins an author receives for an approved photo.", "5"),
    "referral_reward_inviter": ("Бонус пригласившему", "Referrer bonus", "Сколько монет получит тот, кто пригласил нового пользователя.", "Coins awarded to the person who invited a new user.", "20"),
    "referral_reward_new_user": ("Бонус новому пользователю", "New user referral bonus", "Сколько монет получит новый пользователь по приглашению.", "Coins awarded to a new user who joins through an invite.", "10"),
    "daily_bonus_base": ("Ежедневный бонус — начальная сумма", "Daily bonus — starting amount", "Сколько монет даётся в первый день серии ежедневных входов.", "Coins awarded on the first day of a consecutive daily check-in streak.", "5"),
    "daily_bonus_increase": ("Ежедневный бонус — прирост за день", "Daily bonus — daily increase", "На сколько монет растёт бонус за каждый следующий день серии.", "How many extra coins are added for each consecutive day.", "1"),
    "daily_bonus_cap": ("Ежедневный бонус — максимум", "Daily bonus — maximum", "Верхний предел ежедневной награды. 0 полностью отключает этот бонус.", "Maximum daily reward. 0 turns this bonus off.", "34"),
    "first_purchase_daily_bonus": ("Бонус за первую покупку дня", "First purchase of the day bonus", "Дополнительные монеты за первую успешную покупку пользователя в этот день.", "Extra coins for a user's first successful purchase that day.", "10"),
    "shop_stars_starterpack": ("Стартовый пакет за Stars", "Starter pack price in Stars", "Цена старт-пакета в Telegram Stars. Количество монет в пакете не меняется.", "Price of the starter pack in Telegram Stars. The coin amount stays the same.", "200"),
    "shop_stars_pack_50": ("Пакет 500 монет за Stars", "500-coin pack price in Stars", "Цена пакета на 500 монет в Telegram Stars.", "Telegram Stars price for the 500-coin pack.", "1125"),
    "shop_stars_pack_100": ("Пакет 1 000 монет за Stars", "1,000-coin pack price in Stars", "Цена пакета на 1 000 монет в Telegram Stars.", "Telegram Stars price for the 1,000-coin pack.", "2250"),
    "shop_stars_pack_200": ("Пакет 2 200 монет за Stars", "2,200-coin pack price in Stars", "Цена пакета на 2 200 монет в Telegram Stars.", "Telegram Stars price for the 2,200-coin pack.", "4500"),
    "rub_to_coins_rate": ("Монет за 1 рубль", "Coins per ruble", "Сколько монет начисляется за 1 ₽. Например, курс 4 означает: перевод 100 ₽ даст 400 монет, а пакет на 500 монет будет стоить 125 ₽. Чем меньше курс, тем дороже пакеты.", "Coins credited for 1 RUB. For example, a rate of 4 means a 100 RUB transfer gives 400 coins, and the 500-coin pack costs 125 RUB. A lower rate makes packages more expensive.", "4"),
    "vip_price_rub": ("Цена VIP за рубли", "VIP price in rubles", "Цена VIP на 30 дней при переводе на карту.", "Price for 30 days of VIP when paying by bank transfer.", "375"),
    "shop_rub_coins_10": ("Пакет 100 монет за рубли", "100-coin pack price in rubles", "Отдельная цена пакета на 100 монет. Перекрывает расчёт по курсу монет за рубль.", "Custom price for the 100-coin pack. Overrides the coins-per-ruble calculation.", "25"),
    "shop_rub_coins_50": ("Пакет 500 монет за рубли", "500-coin pack price in rubles", "Отдельная цена пакета на 500 монет. Перекрывает расчёт по курсу.", "Custom price for the 500-coin pack. Overrides the exchange-rate calculation.", "125"),
    "shop_rub_coins_100": ("Пакет 1 000 монет за рубли", "1,000-coin pack price in rubles", "Отдельная цена пакета на 1 000 монет. Перекрывает расчёт по курсу.", "Custom price for the 1,000-coin pack. Overrides the exchange-rate calculation.", "250"),
    "shop_rub_coins_500": ("Пакет 5 000 монет за рубли", "5,000-coin pack price in rubles", "Отдельная цена пакета на 5 000 монет. Перекрывает расчёт по курсу.", "Custom price for the 5,000-coin pack. Overrides the exchange-rate calculation.", "1250"),
    "vip_price_stars": ("Цена VIP за Stars", "VIP price in Stars", "Цена VIP-подписки в Telegram Stars.", "Telegram Stars price for the VIP subscription.", "1125"),
    "vip_duration_days": ("Срок действия VIP", "VIP duration", "На сколько дней выдаётся VIP после покупки.", "How many days VIP lasts after purchase.", "30"),
    "vip_bonus_multiplier": ("Множитель наград VIP", "VIP reward multiplier", "Во сколько раз умножаются поддерживаемые VIP-награды. Например, 2 означает удвоенную награду.", "Multiplier for eligible VIP rewards. For example, 2 doubles the reward.", "2"),
    "vip_watch_discount": ("Скидка VIP на просмотр", "VIP view discount", "Доля скидки на просмотр для VIP: 0.5 означает скидку 50%, 0 — без скидки.", "VIP view discount as a fraction: 0.5 means 50% off; 0 means no discount.", "0.5"),
    "lootbox_coin_price": ("Цена лутбокса в монетах", "Loot box price in coins", "Сколько монет стоит одно открытие лутбокса.", "Coin cost for one loot box opening.", "100"),
    "lootbox_star_price": ("Цена лутбокса в Stars", "Loot box price in Stars", "Сколько Telegram Stars стоит одно открытие лутбокса.", "Telegram Stars cost for one loot box opening.", "45"),
    "arcade_min_bet": ("Минимальная ставка в аркаде", "Arcade minimum bet", "Минимум монет, который можно поставить за один забег.", "Minimum number of coins that can be wagered in one run.", "10"),
    "arcade_max_bet": ("Максимальная ставка в аркаде", "Arcade maximum bet", "Максимум монет, который можно поставить за один забег.", "Maximum number of coins that can be wagered in one run.", "250"),
    "arcade_max_multiplier": ("Максимальный выигрышный множитель", "Arcade maximum multiplier", "Предел множителя ставки. При достижении этого значения забег завершается автоматически.", "Maximum wager multiplier. The run ends automatically when it is reached.", "50"),
    "arcade_daily_profit_cap": ("Дневной лимит чистого выигрыша", "Daily net winnings limit", "Максимальная чистая прибыль одного игрока за день в аркаде. 0 отключает ограничение.", "Maximum net arcade winnings per player per day. 0 removes the cap.", "500"),
    "arcade_run_ttl_minutes": ("Время до возврата зависшей ставки", "Stale arcade run timeout", "Через сколько минут незавершённый забег закрывается, а ставка возвращается.", "Minutes before an unfinished run is closed and its wager refunded.", "30"),
    "smart_ad_video_chance": ("Шанс показать рекламу", "Chance to show an ad", "Вероятность рекламы при подходящем просмотре: 0.35 означает 35%, 0 — реклама выключена.", "Ad probability on an eligible view: 0.35 means 35%; 0 turns it off.", "0.35"),
    "smart_ad_forced_watch_seconds": ("Обязательное время просмотра рекламы", "Required ad watch time", "Сколько секунд пользователь должен смотреть рекламный ролик, чтобы получить награду.", "Seconds a user must watch an ad to receive its reward.", "5"),
    "smart_ad_min_interval_minutes": ("Пауза между рекламой", "Minimum gap between ads", "Минимум минут между рекламными показами одному пользователю.", "Minimum minutes between ads shown to the same user.", "15"),
    "smart_ad_low_balance_threshold": ("Порог низкого баланса", "Low balance threshold", "Если у пользователя меньше этого количества монет, бот может показать подсказку о пополнении.", "Users below this coin balance may see a top-up hint.", "6"),
    "smart_ad_low_balance_hint_interval": ("Пауза между подсказками о балансе", "Low balance hint interval", "Сколько минут ждать до следующей подсказки одному пользователю.", "Minutes to wait before showing another balance hint to the same user.", "30"),
    "offer_daily_reward_cap": ("Дневной лимит наград за задания", "Daily offer reward limit", "Максимум монет, который один пользователь может получить за задания за день. 0 отключает лимит.", "Maximum coins one user can earn from offers per day. 0 removes the cap.", "80"),
    "videos_per_ad_interval": ("Видео между рекламными показами", "Videos between ad slots", "Через сколько просмотренных видео снова появляется рекламный слот.", "How many videos are watched before another ad slot can appear.", "10"),
    "nickname_change_cost": ("Цена смены ника", "Nickname change cost", "Сколько монет стоит обычная смена уже установленного ника. 0 делает её бесплатной.", "Coin cost for changing an existing nickname. 0 makes it free.", "200"),
    "nickname_min_length": ("Минимальная длина ника", "Minimum nickname length", "Минимальное количество символов в нике пользователя.", "Minimum number of characters in a user's nickname.", "4"),
    "nickname_max_length": ("Максимальная длина ника", "Maximum nickname length", "Максимальное количество символов в нике пользователя.", "Maximum number of characters in a user's nickname.", "20"),
    "daily_photo_limit": ("Фото в день на пользователя", "Daily photo limit", "Максимум фото, которые один пользователь может загрузить за день. 0 запрещает загрузку фото.", "Maximum photos one user can upload per day. 0 disables photo uploads.", "10"),
    "promocode_creation_star_rate": ("Базовая цена промокода", "Base promo code price", "Базовое число Stars за одну монету в промокоде. Итоговая цена всё равно не может быть ниже цены магазина.", "Base Stars charged per coin in a promo code. The final price cannot undercut the shop.", "0.5"),
    "promocode_star_price_markup": ("Наценка промокода к магазину", "Promo code shop markup", "Насколько промокод дороже магазина: 0.10 означает +10% к текущей цене монет в магазине.", "How much more a promo code costs than the shop: 0.10 means 10% extra.", "0.10"),
    "promocode_bulk_discount_threshold": ("Порог большой скидки промокода", "Bulk promo discount threshold", "Начиная с какого числа использований применяется скидочный коэффициент.", "Number of uses from which the bulk discount factor applies.", "10"),
    "promocode_bulk_discount_rate": ("Цена промокода при большой покупке", "Bulk promo price factor", "Доля базовой цены при скидке: 0.8 означает оплату 80% цены (скидка 20%).", "Share of base price after discount: 0.8 means pay 80% (20% off).", "0.8"),
    "promocode_creator_bonus_percent": ("Бонус создателю промокода", "Promo creator bonus", "Процент монет от активации промокода, начисляемый создателю в подходящих случаях.", "Percentage of promo coins awarded to its creator in eligible cases.", "5"),
    "promocode_max_amount": ("Максимум монет в промокоде", "Maximum promo code coins", "Наибольшее количество монет, которое можно указать в одном промокоде.", "Maximum number of coins allowed in one promo code.", "100000"),
    "promocode_max_uses": ("Максимум активаций промокода", "Maximum promo code uses", "Наибольшее число пользователей, которые могут активировать один промокод.", "Maximum number of users who can redeem one promo code.", "100"),
    "promocode_max_hours": ("Максимальный срок промокода", "Maximum promo code lifetime", "Максимальный срок действия промокода в часах.", "Maximum promo code lifetime in hours.", "168"),
    "vip_free_promo_per_month": ("Бесплатных VIP-промокодов в месяц", "Free VIP promo codes per month", "Сколько бесплатных VIP-промокодов доступно одному VIP-пользователю за месяц.", "Free VIP promo codes available to one VIP user each month.", "1"),
    "vip_free_promo_max_coins": ("Монет в бесплатном VIP-промокоде", "Coins in a free VIP promo code", "Максимальное количество монет в каждом бесплатном VIP-промокоде.", "Maximum coins included in each free VIP promo code.", "100"),
    "vip_free_promo_max_uses": ("Активаций бесплатного VIP-промокода", "Uses of a free VIP promo code", "Сколько раз можно активировать бесплатный VIP-промокод.", "How many times a free VIP promo code can be redeemed.", "1"),
    "weekly_promo_day": ("День еженедельной раздачи", "Weekly giveaway day", "День недели, когда бот публикует секретное слово. Выбери день кнопкой ниже.", "Day when the bot posts the weekly secret word. Select it with a button below.", ""),
    "weekly_promo_hour": ("Час еженедельной раздачи (UTC)", "Weekly giveaway hour (UTC)", "Час публикации секретного слова по UTC. Допустимо от 0 до 23.", "UTC hour when the secret word is posted. Choose a value from 0 to 23.", "20"),
}

_SETTING_TOGGLE_LABELS = {
    "enable_lootboxes": ("Лутбоксы", "Loot boxes"),
    "arcade_enabled": ("Космическая аркада", "Space arcade"),
    "enable_lottery": ("Лотерея", "Lottery"),
}

_SETTINGS_DECIMAL_KEYS = {
    "daily_bonus_base", "daily_bonus_increase", "daily_bonus_cap",
    "first_purchase_daily_bonus", "rub_to_coins_rate", "vip_bonus_multiplier",
    "vip_watch_discount", "arcade_min_bet", "arcade_max_bet",
    "arcade_max_multiplier", "arcade_daily_profit_cap", "smart_ad_video_chance",
    "smart_ad_low_balance_threshold", "offer_daily_reward_cap",
    "promocode_creation_star_rate", "promocode_star_price_markup",
    "promocode_bulk_discount_rate", "promocode_creator_bonus_percent",
}
_SETTINGS_ZERO_ALLOWED = {
    "starting_balance", "upload_reward", "photo_upload_reward",
    "referral_reward_inviter", "referral_reward_new_user", "daily_bonus_base",
    "daily_bonus_increase", "daily_bonus_cap", "first_purchase_daily_bonus",
    "vip_watch_discount", "arcade_daily_profit_cap", "smart_ad_video_chance",
    "smart_ad_low_balance_threshold", "offer_daily_reward_cap",
    "nickname_change_cost", "daily_photo_limit",
}


def _setting_guide(key: str) -> tuple[str, str, str]:
    """Возвращает локализованные название, объяснение и пример."""
    guide = _ADMIN_SETTING_GUIDES.get(key)
    if guide:
        ru_name, en_name, ru_help, en_help, example = guide
        if current_language() == "ru":
            return ru_name, ru_help, example
        return en_name, en_help, example
    return key.replace("_", " ").capitalize(), "Enter the value used by this setting.", "1"


def _admin_setting_limits(key: str) -> tuple[Decimal, Decimal]:
    minimum = Decimal("0") if key in _SETTINGS_ZERO_ALLOWED else Decimal("0.000001")
    maximum = Decimal("100000000")
    if key == "weekly_promo_hour":
        return Decimal("0"), Decimal("23")
    if key in {"smart_ad_video_chance", "vip_watch_discount", "promocode_bulk_discount_rate"}:
        return Decimal("0"), Decimal("1")
    if key == "promocode_creator_bonus_percent":
        return Decimal("0"), Decimal("100")
    return minimum, maximum


def _setting_input_hint(key: str) -> str:
    if key in {"smart_ad_video_chance", "vip_watch_discount", "promocode_bulk_discount_rate"}:
        return "Дробное число от 0 до 1 (например, 0.5 = 50%)." if current_language() == "ru" else "Decimal from 0 to 1 (for example, 0.5 = 50%)."
    if key == "promocode_creator_bonus_percent":
        return "Процент от 0 до 100." if current_language() == "ru" else "A percentage from 0 to 100."
    if key == "weekly_promo_hour":
        return "Целое число от 0 до 23 (час UTC)." if current_language() == "ru" else "Whole number from 0 to 23 (UTC hour)."
    if key in _SETTINGS_DECIMAL_KEYS:
        return "Положительное число; дробную часть можно отделить точкой или запятой." if current_language() == "ru" else "Positive number; use a dot or comma for decimals."
    if key in _SETTINGS_ZERO_ALLOWED:
        return "Целое неотрицательное число; 0 допустим." if current_language() == "ru" else "Non-negative whole number; 0 is allowed."
    return "Целое положительное число." if current_language() == "ru" else "Positive whole number."


def _parse_admin_setting_value(key: str, raw: str) -> tuple[str | None, str | None]:
    """Проверяет ввод из формы: возвращает (сохранённое значение, ошибка)."""
    if key not in _ADMIN_SETTING_GUIDES or key == "weekly_promo_day":
        return None, "unknown"
    from decimal import Decimal, InvalidOperation
    value = raw.strip().replace(",", ".")
    try:
        number = Decimal(value)
        if not number.is_finite():
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        return None, "number"
    minimum, maximum = _admin_setting_limits(key)
    if number < minimum or number > maximum:
        return None, "range"
    if key not in _SETTINGS_DECIMAL_KEYS and number != number.to_integral_value():
        return None, "integer"
    if key in _SETTINGS_DECIMAL_KEYS:
        return format(number.normalize(), "f"), None
    return str(int(number)), None


async def _get_admin_setting_current_value(session, key: str) -> str:
    """Показывает фактически действующее значение, включая конфиг и пакетные цены."""
    from app.services import get_setting, get_runtime_value

    # Для цен показываем уже проверенное значение витрины, а не битый override.
    if key.startswith("shop_stars_"):
        from app.services import get_shop_star_packages
        pack_key = key.removeprefix("shop_stars_")
        packs = await get_shop_star_packages(session)
        if pack_key in packs:
            return str(packs[pack_key]["stars"])
    if key.startswith("shop_rub_") or key == "vip_price_rub":
        from app.services import get_shop_card_packages
        packs = await get_shop_card_packages(session)
        pack_key = "vip_150" if key == "vip_price_rub" else key.removeprefix("shop_rub_")
        if pack_key in packs:
            return str(packs[pack_key]["amount"])
    if key == "rub_to_coins_rate":
        from app.services import get_rub_to_coins_rate
        return str(await get_rub_to_coins_rate(session))
    if key == "vip_price_stars":
        from app.config import VIP_PRICE_STARS
        from app.services import _parse_price_int
        raw = await get_setting(session, key, "")
        return str(_parse_price_int(raw, VIP_PRICE_STARS))
    if key.startswith("arcade_"):
        from app.arcade import load_arcade_config
        cfg = await load_arcade_config(session)
        attr = {
            "arcade_min_bet": "min_bet", "arcade_max_bet": "max_bet",
            "arcade_max_multiplier": "max_multiplier",
            "arcade_daily_profit_cap": "daily_profit_cap",
            "arcade_run_ttl_minutes": "run_ttl_minutes",
        }.get(key)
        if attr:
            return str(getattr(cfg, attr))

    raw = await get_setting(session, key, "")
    if raw:
        return str(raw)
    if key == "weekly_promo_day":
        from app.config import WEEKLY_PROMO_DAY
        return str(WEEKLY_PROMO_DAY)
    if key == "weekly_promo_hour":
        from app.config import WEEKLY_PROMO_HOUR
        return str(WEEKLY_PROMO_HOUR)
    value = await get_runtime_value(session, key)
    return str(value) if value is not None else "(not set)"


# ---------- Главное меню настроек ----------
@router.callback_query(F.data == "admin_bot_settings")
async def admin_bot_settings(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('💰 Экономика и бонусы'), callback_data="settings_economy")],
        [InlineKeyboardButton(text=t('🛍 Магазин: цены пакетов'), callback_data="settings_shop")],
        [InlineKeyboardButton(text="👑 VIP", callback_data="settings_vip")],
        [InlineKeyboardButton(text=t('🎁 Лутбоксы'), callback_data="settings_games")],
        [InlineKeyboardButton(text=t('🚀 Аркада'), callback_data="settings_arcade")],
        [InlineKeyboardButton(text=t('🎁 Еженедельная халява'), callback_data="settings_weekly_promo")],
        [InlineKeyboardButton(text=t('📺 Реклама'), callback_data="settings_ads")],
        [InlineKeyboardButton(text=t('✏️ Никнеймы'), callback_data="settings_nicks")],
        [InlineKeyboardButton(text=t('🎟 Промокоды'), callback_data="settings_promos")],
        [InlineKeyboardButton(text=t('🖼 Приветствие и баннер'), callback_data="settings_welcome")],
        [InlineKeyboardButton(text=t('🆓 Бесплатные покупки админами'), callback_data="settings_admin_free")],
        [InlineKeyboardButton(text=t('📊 Мои изменённые настройки'), callback_data="settings_show_all")],
        [InlineKeyboardButton(text=t('🗑 Вернуть все стандартные настройки'), callback_data="settings_reset_all")],
        [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_center")],
    ])
    await _safe_edit(callback, t('🔧 <b>Настройки бота</b>\n\nВыбери раздел ниже. Внутри показаны текущие значения. Нажми на параметр, чтобы увидеть простое объяснение, пример ввода и способ сброса. Изменения применяются сразу.\n\n<i>Совет: меняй по одному параметру и сверяй результат в этом же разделе.</i>'), parse_mode="HTML", reply_markup=kb)
    await callback.answer()


# ---------- ЭКОНОМИКА ----------
@router.callback_query(F.data == "settings_economy")
async def settings_economy(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    async with async_session() as session:
        from app.services import get_setting, get_shop_best_pack_fraction
        sb = await get_setting(session, "starting_balance", "")
        wc = await get_setting(session, "watch_cost", "")
        ur = await get_setting(session, "upload_reward", "")
        pr = await get_setting(session, "photo_upload_reward", "")
        ri = await get_setting(session, "referral_reward_inviter", "")
        rn = await get_setting(session, "referral_reward_new_user", "")
        fp = await get_setting(session, "first_purchase_daily_bonus", "")
        from app.services import get_runtime_value
        daily = {key: await get_runtime_value(session, key) for key in
                 ("daily_bonus_base", "daily_bonus_increase", "daily_bonus_cap")}

        # Реальный курс Stars→Coins теперь выводится из пакетов магазина, а не из
        # отдельной настройки (та больше не влияет на цены, поэтому убрана).
        try:
            stars_rate = float(await get_shop_best_pack_fraction(session))
        except Exception:
            stars_rate = None
    from app.config import (
        STARTING_BALANCE, WATCH_COST, UPLOAD_REWARD, PHOTO_UPLOAD_REWARD,
        REFERRAL_REWARD_INVITER, REFERRAL_REWARD_NEW_USER,
        FIRST_PURCHASE_DAILY_BONUS,
    )
    def v(db_val, default):
        return f"{db_val or default}"
    text = (
        t('💰 <b>Экономика и бонусы</b>\n\nНастрой, сколько монет пользователи получают за действия и бонусы. Значение «0» обычно отключает соответствующую награду.\n\nСтартовый баланс: {arg0}\nПросмотр видео: {arg1}\nНаграда за видео: {arg2}\nНаграда за фото: {arg3}\n', arg0=v(sb, STARTING_BALANCE), arg1=v(wc, WATCH_COST), arg2=v(ur, UPLOAD_REWARD), arg3=v(pr, PHOTO_UPLOAD_REWARD))
        + (t('Курс Stars→Coins (факт., по магазину): {stars_rate:.2f} монет за 1 Star\n', stars_rate=stars_rate) if stars_rate else "")
        + t('Реферал (пригласивший): {arg0}\nРеферал (новый): {arg1}\nБонус 1-й покупки: {arg2}\nЕжедневный: база {arg3}, шаг {arg4}, потолок {arg5} монет (0 = выключен)\n', arg0=v(ri, REFERRAL_REWARD_INVITER), arg1=v(rn, REFERRAL_REWARD_NEW_USER), arg2=v(fp, FIRST_PURCHASE_DAILY_BONUS), arg3=daily['daily_bonus_base'], arg4=daily['daily_bonus_increase'], arg5=daily['daily_bonus_cap'])
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('✏️ Стартовый баланс'), callback_data="settings_edit:starting_balance")],
        [InlineKeyboardButton(text=t('✏️ Цена просмотра'), callback_data="settings_edit:watch_cost")],
        [InlineKeyboardButton(text=t('✏️ Награда за видео'), callback_data="settings_edit:upload_reward")],
        [InlineKeyboardButton(text=t('✏️ Награда за фото'), callback_data="settings_edit:photo_upload_reward")],
        [InlineKeyboardButton(text=t('✏️ Реферал (пригл.)'), callback_data="settings_edit:referral_reward_inviter")],
        [InlineKeyboardButton(text=t('✏️ Реферал (новый)'), callback_data="settings_edit:referral_reward_new_user")],
        [InlineKeyboardButton(text=t('✏️ База ежедневного бонуса'), callback_data="settings_edit:daily_bonus_base")],
        [InlineKeyboardButton(text=t('✏️ Шаг ежедневного бонуса'), callback_data="settings_edit:daily_bonus_increase")],
        [InlineKeyboardButton(text=t('✏️ Потолок ежедневного бонуса'), callback_data="settings_edit:daily_bonus_cap")],
        [InlineKeyboardButton(text=t('✏️ Бонус 1-й покупки'), callback_data="settings_edit:first_purchase_daily_bonus")],
        [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_bot_settings")],
    ])
    await _safe_edit(callback, text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


# ---------- МАГАЗИН (ЦЕНЫ) ----------
@router.callback_query(F.data == "settings_shop")
async def settings_shop(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    async with async_session() as session:
        from app.services import (
            get_shop_star_packages, get_shop_card_packages,
            get_shop_effective_star_rate, get_promocode_star_rate_effective,
            get_rub_to_coins_rate,
        )
        star_packs = await get_shop_star_packages(session)
        rub_packs = await get_shop_card_packages(session)
        rub_rate = await get_rub_to_coins_rate(session)
        vip_rub = rub_packs["vip_150"]["amount"]
        eff_rate = await get_shop_effective_star_rate(session)
        promo_rate = await get_promocode_star_rate_effective(session)
    from app.config import STARS_PACKAGES

    text = (
        t('🛍 <b>Магазин: цены пакетов</b>\n\nМеняешь только цену — количество выдаваемых монет не меняется. Курс «монет за 1 ₽» автоматически рассчитывает цены рублёвых пакетов; отдельная цена пакета перекрывает этот расчёт. Нажми на нужную строку, чтобы увидеть пример.\n\n⭐ <b>Telegram Stars:</b>\n')
    )
    for k, p in star_packs.items():
        mark = "" if p["stars"] == int(STARS_PACKAGES.get(k, {}).get("stars", p["stars"])) else " ✏️"
        text += f"• {t(p['title'])}: {p['stars']} Stars{mark}\n"
    text += (
        t('\n💳 <b>Рубли (перевод на карту):</b>\n• Курс: 1 ₽ = {arg0} монет (цены пакетов пересчитываются от курса)\n', arg0=format(rub_rate, "g"))
    )
    for k, p in rub_packs.items():
        if p.get("reward_type") == "vip":
            text += t('• VIP 30 дней: {arg0} ₽\n', arg0=p['amount'])
        else:
            text += f"• {t(p['title'])}: {p['amount']} ₽\n"
    text += (
        t('\n🎟 <b>Промокоды:</b> мин. цена пересчитывается от цен пакета (≈ {promo_rate:.2f} Stars/монета, магазин: {eff_rate:.3f} Stars/монета) — промокод не может выйти дешевле магазина.', promo_rate=promo_rate, eff_rate=eff_rate)
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('✏️ Старт-пак ({arg0} Stars)', arg0=star_packs['starterpack']['stars']), callback_data="settings_edit:shop_stars_starterpack")],
        [InlineKeyboardButton(text=t('✏️ 500 монет ({arg0} Stars)', arg0=star_packs['pack_50']['stars']), callback_data="settings_edit:shop_stars_pack_50")],
        [InlineKeyboardButton(text=t('✏️ 1 000 монет ({arg0} Stars)', arg0=star_packs['pack_100']['stars']), callback_data="settings_edit:shop_stars_pack_100")],
        [InlineKeyboardButton(text=t('✏️ 2 200 монет ({arg0} Stars)', arg0=star_packs['pack_200']['stars']), callback_data="settings_edit:shop_stars_pack_200")],
        [InlineKeyboardButton(text=t('✏️ Курс 1 ₽ = {arg0} монет', arg0=format(rub_rate, "g")), callback_data="settings_edit:rub_to_coins_rate")],
        [InlineKeyboardButton(text=t('✏️ Цена VIP ({arg0} ₽)', arg0=v(vip_rub, VIP_PRICE_RUB)), callback_data="settings_edit:vip_price_rub")],
        [InlineKeyboardButton(text=t('✏️ 100 монет ({arg0} ₽)', arg0=rub_packs['coins_10']['amount']), callback_data="settings_edit:shop_rub_coins_10")],
        [InlineKeyboardButton(text=t('✏️ 500 монет ({arg0} ₽)', arg0=rub_packs['coins_50']['amount']), callback_data="settings_edit:shop_rub_coins_50")],
        [InlineKeyboardButton(text=t('✏️ 1 000 монет ({arg0} ₽)', arg0=rub_packs['coins_100']['amount']), callback_data="settings_edit:shop_rub_coins_100")],
        [InlineKeyboardButton(text=t('✏️ 5 000 монет ({arg0} ₽)', arg0=rub_packs['coins_500']['amount']), callback_data="settings_edit:shop_rub_coins_500")],
        [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_bot_settings")],
    ])
    await _safe_edit(callback, text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


# ---------- VIP ----------
@router.callback_query(F.data == "settings_vip")
async def settings_vip(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    async with async_session() as session:
        from app.services import get_setting
        vp = await get_setting(session, "vip_price_stars", "")
        vd = await get_setting(session, "vip_duration_days", "")
        vb = await get_setting(session, "vip_bonus_multiplier", "")
        vw = await get_setting(session, "vip_watch_discount", "")
    from app.config import VIP_PRICE_STARS, VIP_DURATION_DAYS, VIP_BONUS_MULTIPLIER, VIP_WATCH_DISCOUNT
    def v(db_val, default):
        return f"{db_val or default}"
    text = (
        t('👑 <b>VIP</b>\n\nЗдесь настраиваются срок VIP и его преимущества. Множитель применяется к поддерживаемым наградам, скидка — к стоимости просмотра. Доля 0.5 означает скидку 50%.\n\nЦена (Stars): {arg0}\nДлительность (дней): {arg1}\nМножитель монет: {arg2}\nСкидка на просмотр: {arg3}\n', arg0=v(vp, VIP_PRICE_STARS), arg1=v(vd, VIP_DURATION_DAYS), arg2=v(vb, VIP_BONUS_MULTIPLIER), arg3=v(vw, VIP_WATCH_DISCOUNT))
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('✏️ Цена VIP (Stars)'), callback_data="settings_edit:vip_price_stars")],
        [InlineKeyboardButton(text=t('✏️ Длительность VIP'), callback_data="settings_edit:vip_duration_days")],
        [InlineKeyboardButton(text=t('✏️ Множитель монет'), callback_data="settings_edit:vip_bonus_multiplier")],
        [InlineKeyboardButton(text=t('✏️ Скидка на просмотр'), callback_data="settings_edit:vip_watch_discount")],
        [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_bot_settings")],
    ])
    await _safe_edit(callback, text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


# ---------- ЛУТБОКСЫ ----------
@router.callback_query(F.data == "settings_games")
async def settings_games(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    async with async_session() as session:
        from app.services import get_setting
        lc = await get_setting(session, "lootbox_coin_price", "")
        ls = await get_setting(session, "lootbox_star_price", "")
        eb = await get_setting(session, "enable_lootboxes", "")
    from app.config import LOOTBOX_COIN_PRICE, LOOTBOX_STAR_PRICE, ENABLE_LOOTBOXES
    def v(db_val, default):
        return f"{db_val or default}"
    text = (
        t('🎁 <b>Лутбоксы</b>\n\nУкажи стоимость одного открытия отдельно в монетах и Stars. Переключатель включает или выключает лутбоксы для пользователей.\n\nЦена лутбокса (монеты): {arg0}\nЦена лутбокса (Stars): {arg1}\nЛутбоксы: {arg2}\n', arg0=v(lc, LOOTBOX_COIN_PRICE), arg1=v(ls, LOOTBOX_STAR_PRICE), arg2=v(eb, 'on' if ENABLE_LOOTBOXES else 'off'))
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('✏️ Цена лутбокса (монеты)'), callback_data="settings_edit:lootbox_coin_price")],
        [InlineKeyboardButton(text=t('✏️ Цена лутбокса (Stars)'), callback_data="settings_edit:lootbox_star_price")],
        [InlineKeyboardButton(text=t('🔘 Лутбоксы ') + (t('выкл') if eb == "off" else t('вкл')), callback_data="settings_toggle:enable_lootboxes")],
        [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_bot_settings")],
    ])
    await _safe_edit(callback, text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


# ---------- АРКАДА ----------
@router.callback_query(F.data == "settings_arcade")
async def settings_arcade(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    async with async_session() as session:
        from app.arcade import load_arcade_config
        cfg = await load_arcade_config(session)
        from app.services import get_setting
        enabled_raw = await get_setting(session, "arcade_enabled", "")
    status_label = t('включена ✅') if cfg.enabled else t('отключена ⛔')
    toggle_label = t('выкл ⛔') if cfg.enabled else t('вкл ✅')
    text = (
        t('🚀 <b>Космическая аркада</b> (Mini App)\n\nСтавка — монеты, которые игрок рискует потерять в забеге. Лимит прибыли защищает экономику; таймер возвращает ставку, если забег завис.\n\nСтатус: {status_label}\nМин. ставка: <b>{min_bet}</b> монет\nМакс. ставка: <b>{max_bet}</b> монет\nМакс. множитель: <b>x{max_multiplier}</b>\nДневной кап чистой прибыли: <b>{daily_profit_cap}</b> монет\nTTL забега (возврат ставки): <b>{run_ttl_minutes}</b> мин\n\n<i>Математика волн (шансы/множители) зашита в коде — см. app/arcade.py.</i>', status_label=status_label, min_bet=cfg.min_bet, max_bet=cfg.max_bet, max_multiplier=cfg.max_multiplier, daily_profit_cap=cfg.daily_profit_cap, run_ttl_minutes=cfg.run_ttl_minutes)
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('🔘 Аркада: {toggle_label}', toggle_label=toggle_label), callback_data="settings_toggle:arcade_enabled")],
        [InlineKeyboardButton(text=t('✏️ Мин. ставка'), callback_data="settings_edit:arcade_min_bet")],
        [InlineKeyboardButton(text=t('✏️ Макс. ставка'), callback_data="settings_edit:arcade_max_bet")],
        [InlineKeyboardButton(text=t('✏️ Макс. множитель'), callback_data="settings_edit:arcade_max_multiplier")],
        [InlineKeyboardButton(text=t('✏️ Дневной кап прибыли'), callback_data="settings_edit:arcade_daily_profit_cap")],
        [InlineKeyboardButton(text=t('✏️ TTL забега (мин)'), callback_data="settings_edit:arcade_run_ttl_minutes")],
        [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_bot_settings")],
    ])
    await _safe_edit(callback, text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


# ---------- РЕКЛАМА ----------
@router.callback_query(F.data == "settings_ads")
async def settings_ads(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    async with async_session() as session:
        from app.services import get_setting
        vc = await get_setting(session, "smart_ad_video_chance", "")
        fs = await get_setting(session, "smart_ad_forced_watch_seconds", "")
        mi = await get_setting(session, "smart_ad_min_interval_minutes", "")
        lb = await get_setting(session, "smart_ad_low_balance_threshold", "")
        li = await get_setting(session, "smart_ad_low_balance_hint_interval", "")
        od = await get_setting(session, "offer_daily_reward_cap", "")
        vi = await get_setting(session, "videos_per_ad_interval", "")
    from app.config import (
        SMART_AD_VIDEO_CHANCE, SMART_AD_FORCED_WATCH_SECONDS,
        SMART_AD_MIN_INTERVAL_MINUTES, SMART_AD_LOW_BALANCE_THRESHOLD,
        SMART_AD_LOW_BALANCE_HINT_INTERVAL_MINUTES, OFFER_DAILY_REWARD_CAP,
    )
    def v(db_val, default):
        return f"{db_val or default}"
    text = (
        t('📺 <b>Реклама и задания</b>\n\nШанс задаётся долей: 0.35 = 35%. Интервалы — минуты; лимиты — максимальные монеты за день. Эти параметры управляют частотой показов и наград.\n\nШанс рекламы в видео: {arg0}\nСекунды ожидания: {arg1}\nМин. интервал (мин): {arg2}\nПорог низкого баланса: {arg3}\nИнтервал подсказки (мин): {arg4}\nЛимит наград за офферы/день: {arg5}\nРеклама каждые N видео: {arg6}\n', arg0=v(vc, SMART_AD_VIDEO_CHANCE), arg1=v(fs, SMART_AD_FORCED_WATCH_SECONDS), arg2=v(mi, SMART_AD_MIN_INTERVAL_MINUTES), arg3=v(lb, SMART_AD_LOW_BALANCE_THRESHOLD), arg4=v(li, SMART_AD_LOW_BALANCE_HINT_INTERVAL_MINUTES), arg5=v(od, OFFER_DAILY_REWARD_CAP), arg6=v(vi, '10'))
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('✏️ Шанс рекламы'), callback_data="settings_edit:smart_ad_video_chance")],
        [InlineKeyboardButton(text=t('✏️ Секунды ожидания'), callback_data="settings_edit:smart_ad_forced_watch_seconds")],
        [InlineKeyboardButton(text=t('✏️ Мин. интервал'), callback_data="settings_edit:smart_ad_min_interval_minutes")],
        [InlineKeyboardButton(text=t('✏️ Порог низкого баланса'), callback_data="settings_edit:smart_ad_low_balance_threshold")],
        [InlineKeyboardButton(text=t('✏️ Интервал подсказки'), callback_data="settings_edit:smart_ad_low_balance_hint_interval")],
        [InlineKeyboardButton(text=t('✏️ Лимит наград за офферы'), callback_data="settings_edit:offer_daily_reward_cap")],
        [InlineKeyboardButton(text=t('✏️ Реклама каждые N видео'), callback_data="settings_edit:videos_per_ad_interval")],
        [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_bot_settings")],
    ])
    await _safe_edit(callback, text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


# ---------- НИКНЕЙМЫ ----------
@router.callback_query(F.data == "settings_nicks")
async def settings_nicks(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    async with async_session() as session:
        from app.services import get_setting
        nc = await get_setting(session, "nickname_change_cost", "")
        nm = await get_setting(session, "nickname_min_length", "")
        nx = await get_setting(session, "nickname_max_length", "")
        dl = await get_setting(session, "daily_photo_limit", "")
    from app.config import NICKNAME_CHANGE_COST, NICKNAME_MIN_LENGTH, NICKNAME_MAX_LENGTH, DAILY_PHOTO_LIMIT
    def v(db_val, default):
        return f"{db_val or default}"
    text = (
        t('✏️ <b>Никнеймы и загрузка фото</b>\n\nЭти значения задают цену обычной смены ника, допустимую длину и дневной лимит фото на пользователя.\n\nЦена смены ника: {arg0}\nМин. длина ника: {arg1}\nМакс. длина ника: {arg2}\nЛимит фото в день: {arg3}\n', arg0=v(nc, NICKNAME_CHANGE_COST), arg1=v(nm, NICKNAME_MIN_LENGTH), arg2=v(nx, NICKNAME_MAX_LENGTH), arg3=v(dl, DAILY_PHOTO_LIMIT))
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('✏️ Цена смены ника'), callback_data="settings_edit:nickname_change_cost")],
        [InlineKeyboardButton(text=t('✏️ Мин. длина ника'), callback_data="settings_edit:nickname_min_length")],
        [InlineKeyboardButton(text=t('✏️ Макс. длина ника'), callback_data="settings_edit:nickname_max_length")],
        [InlineKeyboardButton(text=t('✏️ Лимит фото в день'), callback_data="settings_edit:daily_photo_limit")],
        [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_bot_settings")],
    ])
    await _safe_edit(callback, text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


# ---------- ПРОМОКОДЫ ----------
@router.callback_query(F.data == "settings_promos")
async def settings_promos(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    async with async_session() as session:
        from app.services import get_setting
        sr = await get_setting(session, "promocode_creation_star_rate", "")
        bt = await get_setting(session, "promocode_bulk_discount_threshold", "")
        br = await get_setting(session, "promocode_bulk_discount_rate", "")
        cb = await get_setting(session, "promocode_creator_bonus_percent", "")
        mx = await get_setting(session, "promocode_max_amount", "")
        mu = await get_setting(session, "promocode_max_uses", "")
        mh = await get_setting(session, "promocode_max_hours", "")
        vp = await get_setting(session, "vip_free_promo_per_month", "")
        vmc = await get_setting(session, "vip_free_promo_max_coins", "")
        vmu = await get_setting(session, "vip_free_promo_max_uses", "")
    from app.config import (
        PROMOCODE_CREATION_STAR_RATE, PROMOCODE_BULK_DISCOUNT_THRESHOLD,
        PROMOCODE_BULK_DISCOUNT_RATE, PROMOCODE_CREATOR_BONUS_PERCENT,
        PROMOCODE_STAR_PRICE_MARKUP,
        PROMOCODE_MAX_AMOUNT, PROMOCODE_MAX_USES, PROMOCODE_MAX_HOURS,
        VIP_FREE_PROMO_PER_MONTH, VIP_FREE_PROMO_MAX_COINS, VIP_FREE_PROMO_MAX_USES,
    )
    async with async_session() as session:
        from app.services import get_setting, get_shop_effective_star_rate, get_promocode_star_rate_effective
        mk = await get_setting(session, "promocode_star_price_markup", "")
        shop_rate = await get_shop_effective_star_rate(session)
        eff_rate = await get_promocode_star_rate_effective(session)
    def v(db_val, default):
        return f"{db_val or default}"
    text = (
        t('🎟 <b>Промокоды</b>\n\nЦена платного промокода считается по текущей цене магазина, поэтому он не будет дешевле покупки тех же монет. Коэффициент скидки 0.8 значит, что платится 80% исходной цены (скидка 20%).\n\nБазовая цена (Stars за 1 монету): {arg0}\nНаценка к цене магазина: {arg1} (0.10 = +10%)\nТекущий курс магазина: {shop_rate:.3f} Stars/монета\n➜ Итоговая цена: ≈ <b>{eff_rate:.2f} Stars за 1 монету</b> — промокод не может быть дешевле магазина\nПорог большой скидки: {arg4} активаций\nКоэффициент цены со скидкой: {arg5}\nБонус создателю (%): {arg6}\nМакс. сумма: {arg7}\nМакс. использований: {arg8}\nМакс. часов: {arg9}\nБесплатных промокодов VIP в месяц: {arg10}\nМакс. монет в бесплатном VIP-промокоде: {arg11}\nМакс. активаций бесплатного VIP-промокода: {arg12}\n', arg0=v(sr, PROMOCODE_CREATION_STAR_RATE), arg1=v(mk, PROMOCODE_STAR_PRICE_MARKUP), shop_rate=shop_rate, eff_rate=eff_rate, arg4=v(bt, PROMOCODE_BULK_DISCOUNT_THRESHOLD), arg5=v(br, PROMOCODE_BULK_DISCOUNT_RATE), arg6=v(cb, PROMOCODE_CREATOR_BONUS_PERCENT), arg7=v(mx, PROMOCODE_MAX_AMOUNT), arg8=v(mu, PROMOCODE_MAX_USES), arg9=v(mh, PROMOCODE_MAX_HOURS), arg10=v(vp, VIP_FREE_PROMO_PER_MONTH), arg11=v(vmc, VIP_FREE_PROMO_MAX_COINS), arg12=v(vmu, VIP_FREE_PROMO_MAX_USES))
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('✏️ Базовая цена Stars за 1 монету'), callback_data="settings_edit:promocode_creation_star_rate")],
        [InlineKeyboardButton(text=t('✏️ Наценка к цене магазина'), callback_data="settings_edit:promocode_star_price_markup")],
        [InlineKeyboardButton(text=t('✏️ Порог большой скидки'), callback_data="settings_edit:promocode_bulk_discount_threshold")],
        [InlineKeyboardButton(text=t('✏️ Цена со скидкой'), callback_data="settings_edit:promocode_bulk_discount_rate")],
        [InlineKeyboardButton(text=t('✏️ Бонус создателю'), callback_data="settings_edit:promocode_creator_bonus_percent")],
        [InlineKeyboardButton(text=t('✏️ Макс. сумма'), callback_data="settings_edit:promocode_max_amount")],
        [InlineKeyboardButton(text=t('✏️ Макс. использований'), callback_data="settings_edit:promocode_max_uses")],
        [InlineKeyboardButton(text=t('✏️ Макс. часов'), callback_data="settings_edit:promocode_max_hours")],
        [InlineKeyboardButton(text=t('✏️ Бесплатных промо VIP'), callback_data="settings_edit:vip_free_promo_per_month")],
        [InlineKeyboardButton(text=t('✏️ Макс. монет бесплатного промо VIP'), callback_data="settings_edit:vip_free_promo_max_coins")],
        [InlineKeyboardButton(text=t('✏️ Макс. исп. бесплатного промо VIP'), callback_data="settings_edit:vip_free_promo_max_uses")],
        [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_bot_settings")],
    ])
    await _safe_edit(callback, text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


# ---------- ЛОТЕРЕЯ (СЕКРЕТНЫЕ НАСТРОЙКИ СЕКЛОТО) ----------
@router.callback_query(F.data == "settings_lottery")
async def settings_lottery(callback: CallbackQuery):
    await callback.answer(
        t('Настройки Секслото убраны из админки: расписание и длительность теперь зафиксированы в коде.'),
        show_alert=True,
    )
    await admin_bot_settings(callback)


# ---------- ЕЖЕНЕДЕЛЬНЫЙ ПРОМОКОД ----------
@router.callback_query(F.data == "settings_weekly_promo")
async def settings_weekly_promo(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    async with async_session() as session:
        from app.services import get_setting
        wd = await get_setting(session, "weekly_promo_day", "")
        wh = await get_setting(session, "weekly_promo_hour", "")
    from app.config import WEEKLY_PROMO_DAY, WEEKLY_PROMO_HOUR
    def v(db_val, default):
        return f"{db_val or default}"
    day_names = [t('ПН'), t('ВТ'), t('СР'), t('ЧТ'), t('ПТ'), t('СБ'), t('ВС')]
    current_day = int(wd) if str(wd).isdigit() else WEEKLY_PROMO_DAY

    text = (
        t('🎁 <b>Настройки Еженедельной Халявы</b>\n\nРаз в неделю бот рассылает всем пользователям <b>секретное слово недели</b>. За ввод слова: случайно <b>200–1500 монет</b> (один раз на человека за неделю).\n\n<b>День недели рассылки:</b> {arg0}\n<b>Час по UTC (0-23):</b> {arg1}\n', arg0=day_names[current_day] if 0 <= current_day < 7 else current_day, arg1=v(wh, WEEKLY_PROMO_HOUR))
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('📅 Выбрать день недели'), callback_data="settings_edit:weekly_promo_day")],
        [InlineKeyboardButton(text=t('✏️ Час по UTC'), callback_data="settings_edit:weekly_promo_hour")],
        [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_bot_settings")],
    ])
    await _safe_edit(callback, text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


# ---------- ПРИВЕТСТВИЕ И БАННЕР ----------
@router.callback_query(F.data == "settings_welcome")
async def settings_welcome(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    async with async_session() as session:
        from app.services import get_setting
        welcome_text = await get_setting(session, "welcome_text", "")
        welcome_banner_id = await get_setting(session, "welcome_banner_id", "")
    text = (
        t('🖼 <b>Приветствие и баннер</b>\n\n<b>Текст:</b>\n{arg0}\n\n<b>Баннер установлен:</b> {arg1}', arg0=escape(welcome_text) if welcome_text else t('<i>(Не задан, используется стандартный)</i>'), arg1=t('✅ Да') if welcome_banner_id else t('❌ Нет (или локальный app/banner.jpg)'))
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('✏️ Изменить текст приветствия'), callback_data="admin_set_welcome_text")],
        [InlineKeyboardButton(text=t('🖼 Изменить картинку (баннер)'), callback_data="admin_set_welcome_banner")],
        [InlineKeyboardButton(text=t('🗑 Сбросить баннер'), callback_data="admin_reset_welcome_banner")],
        [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_bot_settings")],
    ])
    await _safe_edit(callback, text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


# ---------- ADMIN FREE ----------
@router.callback_query(F.data == "settings_admin_free")
async def settings_admin_free(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    async with async_session() as session:
        from app.services import get_setting
        val = await get_setting(session, "admin_free_enabled", "false")
    status = t('🟢 ВКЛЮЧЕНО — администраторы покупают бесплатно') if val.lower() == "true" else t('🔴 ВЫКЛЮЧЕНО — администраторы платят обычную цену')
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔘 " + (t('Отключить') if val.lower() == "true" else t('Включить')), callback_data="toggle_admin_free")],
        [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_bot_settings")],
    ])
    await _safe_edit(callback, f"🆓 <b>{t('Бесплатные покупки админами')}</b>\n\n{status}\n\n{t('Это влияет только на аккаунты администраторов и не меняет цены для пользователей.')}", parse_mode="HTML", reply_markup=kb)
    await callback.answer()


# ---------- ПЛАТЕЖИ: ПЕРЕВОД НА КАРТУ ----------
@router.callback_query(F.data.in_({"admin_payments_menu", "admin_da_menu"}))
async def admin_payments_menu(callback: CallbackQuery, state: FSMContext | None = None):
    if state:
        await state.clear()
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return

    from app.config import CARD_PAYMENT_URL
    from app.services import get_rub_to_coins_rate, get_shop_card_packages
    async with async_session() as session:
        rub_rate = await get_rub_to_coins_rate(session)
        rub_packages = await get_shop_card_packages(session)
        vip_price_rub = rub_packages["vip_150"]["amount"]

    text = (
        t('💳 <b>Платежи (перевод на карту)</b>\n\n🔗 <b>Ссылка для оплаты:</b> <code>{CARD_PAYMENT_URL}</code>\n🤖 <b>Автоматизация:</b> отключена — сверка вручную\n\n📊 <b>Текущие настройки:</b>\n• 1 RUB ➔ <b>{arg3} монет</b>\n• VIP-подписка ➔ <b>{arg4} RUB / 30 дней</b>\n\nПример: курс 4 означает, что перевод 100 ₽ даёт 400 монет, а пакет 500 монет стоит 125 ₽. Курс автоматически задаёт цены пакетов; отдельная цена пакета в «🛍 Магазин» перекрывает расчёт.\n\nПользователь переводит точную сумму по ссылке и обязательно указывает в комментарии свой юзернейм в Telegram с символом @ (например, @Who5037) или Telegram ID. После проверки перевода начислите монеты/VIP через конвертер ниже — начисление произойдёт только после вашего подтверждения.', CARD_PAYMENT_URL=CARD_PAYMENT_URL, arg3=format(rub_rate, "g"), arg4=int(vip_price_rub))
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('✏️ Курс 1 RUB = {arg0} монет', arg0=format(rub_rate, "g")), callback_data="settings_edit:rub_to_coins_rate")],
        [InlineKeyboardButton(text=t('✏️ Цена VIP ({arg0} RUB)', arg0=int(vip_price_rub)), callback_data="settings_edit:vip_price_rub")],
        [InlineKeyboardButton(text=t('➕ Начислить за перевод на карту'), callback_data="admin_card_manual_start")],
        [InlineKeyboardButton(text=t('◀️ Назад в панель'), callback_data="admin_center")],
    ])

    await _safe_edit(callback, text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


# Совместимость со старым именем (DonationAlerts удалён).
admin_da_menu = admin_payments_menu


def _fmt_coins_admin(value) -> str:
    try:
        d = Decimal(str(value))
    except Exception:
        return str(value)
    if d == d.to_integral_value():
        return f"{int(d):,}".replace(",", " ")
    return f"{d:,.2f}".replace(",", " ")


async def _show_card_converter_confirm(message, state: FSMContext, *, telegram_id: int, amount_rub, user_id: int, balance, back_callback: str):
    """Показывает результат конвертера и ждёт подтверждения админа."""
    from app.services import get_rub_to_coins_rate, rub_to_coins
    async with async_session() as session:
        rate = await get_rub_to_coins_rate(session)
    coins = rub_to_coins(amount_rub, rate)
    await state.update_data(
        card_telegram_id=telegram_id,
        card_amount_rub=str(amount_rub),
        card_coins=str(coins),
        card_rate=str(rate),
        card_user_id=user_id,
        card_back_callback=back_callback,
    )
    await state.set_state(CardManualState.waiting_confirm)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('✅ Подтвердить: начислить {coins} монет', coins=_fmt_coins_admin(coins)), callback_data="admin_card_confirm_coins")],
        [InlineKeyboardButton(text=t('👑 Выдать VIP на 30 дней'), callback_data="admin_card_confirm_vip")],
        [InlineKeyboardButton(text=t('❌ Отмена'), callback_data=back_callback)],
    ])
    await message.answer(
        t('🧮 <b>Конвертер перевода на карту</b>\n\n👤 Пользователь: ID <code>{telegram_id}</code>\n💰 Перевод: <b>{amount_rub} ₽</b>\n📈 Курс: 1 ₽ = {rate} монет\n🪙 К начислению: <b>{coins} монет</b>\n💼 Баланс сейчас: <b>{balance}</b> монет\n💼 После начисления: <b>{new_balance}</b> монет\n\nПроверьте перевод в банке и нажмите подтверждение — без него монеты не зачислятся.', telegram_id=telegram_id, amount_rub=amount_rub, rate=rate, coins=_fmt_coins_admin(coins), balance=_fmt_coins_admin(balance), new_balance=_fmt_coins_admin(Decimal(str(balance)) + coins)),
        parse_mode="HTML",
        reply_markup=kb,
    )


@router.callback_query(F.data == "admin_card_manual_start")
async def admin_card_manual_start(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    await state.set_state(CardManualState.waiting_user)
    await callback.message.answer(
        t('💳 <b>Начисление за перевод на карту</b>\n\n<b>Шаг 1 из 3:</b> Введите Telegram ID или юзернейм пользователя вместе с @ (например, <code>123456789</code> или <code>@Who5037</code>):'),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_payments_menu")
        ]])
    )
    await callback.answer()


@router.message(CardManualState.waiting_user)
async def admin_card_manual_user(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id): return
    raw = (message.text or "").strip()
    if not raw:
        await message.answer(t('❌ Введите Telegram ID или юзернейм с @ (например, @Who5037). Попробуйте еще раз:'))
        return

    async with async_session() as session:
        user = None
        if raw.lstrip("@").isdigit():
            user = await get_user(session, int(raw.lstrip("@")))
        else:
            user = await get_user_by_username(session, raw.lstrip("@"))
        if not user:
            await message.answer(t('❌ Пользователь <code>{raw}</code> не найден в базе данных. Проверьте ID или юзернейм:', raw=escape(raw)))
            return
        tid = user.telegram_id
        user_id = user.id
        balance = user.balance
        disp_name = escape(get_display_name(user))

    await state.update_data(card_telegram_id=tid, card_user_id=user_id)
    await state.set_state(CardManualState.waiting_amount)
    await message.answer(
        t('👤 Пользователь найден: <b>{arg0}</b> (ID: <code>{tid}</code>)\n\n<b>Шаг 2 из 3:</b> Введите сумму перевода в рублях (например, <code>100</code>). Конвертер сразу покажет, сколько монет это даст:', arg0=disp_name, tid=tid),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_payments_menu")
        ]])
    )


@router.message(CardManualState.waiting_amount)
async def admin_card_manual_amount(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id): return
    raw = (message.text or "").strip().replace(",", ".")
    data = await state.get_data()
    tid = int(data.get("card_telegram_id") or 0)
    user_id = int(data.get("card_user_id") or 0)

    if not tid or not user_id:
        await state.clear()
        await message.answer(t('❌ Сессия сброшена.'))
        return

    try:
        amount_rub = Decimal(raw)
    except Exception:
        await message.answer(t('❌ Введите числовое значение суммы в рублях (например <code>100</code>):'), parse_mode="HTML")
        return
    if not amount_rub.is_finite() or amount_rub <= 0:
        await message.answer(t('❌ Сумма должна быть положительным числом.'))
        return

    async with async_session() as session:
        user = await get_user_by_id(session, user_id)
        balance = user.balance if user else Decimal("0")
    await _show_card_converter_confirm(
        message, state, telegram_id=tid, amount_rub=amount_rub,
        user_id=user_id, balance=balance, back_callback="admin_payments_menu",
    )


@router.callback_query(F.data.in_({"admin_card_confirm_coins", "admin_card_confirm_vip"}))
async def admin_card_confirm(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    data = await state.get_data()
    tid = int(data.get("card_telegram_id") or 0)
    amount_raw = data.get("card_amount_rub")
    back_callback = data.get("card_back_callback") or "admin_payments_menu"
    if not tid or not amount_raw:
        await callback.answer(t('❌ Сессия устарела. Начните начисление заново.'), show_alert=True)
        await state.clear()
        return

    reward_type = "vip" if callback.data == "admin_card_confirm_vip" else "coins"
    # Сбрасываем состояние до начисления: повторный тап по кнопке не начислит дважды.
    await state.clear()

    from app.services import credit_card_payment
    async with async_session() as session:
        ok, res_msg = await credit_card_payment(
            session,
            telegram_user_id=tid,
            amount_rub=Decimal(str(amount_raw)),
            reward_type=reward_type,
            admin_telegram_id=callback.from_user.id,
            bot=callback.bot,
        )

    if ok:
        await callback.message.answer(
            t('✅ <b>Перевод успешно начислен!</b>\n\nПользователь: ID <code>{tid}</code>\nСумма перевода: <b>{amount_rub} руб.</b>\nРезультат: <b>{res_msg}</b>', tid=tid, amount_rub=amount_raw, res_msg=res_msg),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t('◀️ Назад'), callback_data=back_callback)
            ]])
        )
    else:
        await callback.message.answer(t('❌ Ошибка начисления: {res_msg}', res_msg=res_msg))
    await callback.answer()


# ---------- ПОКАЗАТЬ ВСЕ НАСТРОЙКИ ----------
@router.callback_query(F.data == "settings_show_all")
async def settings_show_all(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    async with async_session() as session:
        from app.models import BotSetting
        from app.services import SHOP_PRICE_INCREASE_MIGRATION_KEY
        result = await session.execute(
            select(BotSetting)
            .where(BotSetting.key != SHOP_PRICE_INCREASE_MIGRATION_KEY)
            .order_by(BotSetting.key)
        )
        settings = result.scalars().all()
    if not settings:
        text = t('📊 <b>Мои изменённые настройки</b>\n\nПока ничего не меняли вручную — бот использует стандартные значения. Чтобы увидеть смысл любого параметра, открой его раздел и нажми на него.')
    else:
        text = t('📊 <b>Мои изменённые настройки</b>\n\nЗдесь только значения, отличающиеся от стандартных. Чтобы сбросить одно значение, открой его раздел и нажми на параметр.\n\n')
        for s in settings:
            label, _, _ = _setting_guide(s.key)
            text += f"• <b>{escape(label)}</b>: <code>{escape(str(s.value))}</code>\n"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('🗑 Сбросить все'), callback_data="settings_reset_all")],
        [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_bot_settings")],
    ])
    await _safe_edit(callback, text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


# ---------- СБРОСИТЬ ВСЕ НАСТРОЙКИ ----------
@router.callback_query(F.data == "settings_reset_all")
async def settings_reset_all(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('✅ Да, вернуть стандартные'), callback_data="settings_reset_confirm")],
        [InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_bot_settings")],
    ])
    await _safe_edit(callback, t('⚠️ <b>Вернуть все стандартные настройки?</b>\n\nЭто удалит все параметры, которые ты менял вручную в админке, и восстановит стандартные значения. Балансы пользователей и их данные не изменятся. Отменить это действие после подтверждения нельзя.'), parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data == "settings_reset_confirm")
async def settings_reset_confirm(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    async with async_session() as session:
        from sqlalchemy import delete
        from app.models import BotSetting
        from app.services import SHOP_PRICE_INCREASE_MIGRATION_KEY
        await session.execute(
            delete(BotSetting).where(BotSetting.key != SHOP_PRICE_INCREASE_MIGRATION_KEY)
        )
        await session.commit()
    await callback.answer(t('✅ Все настройки сброшены!'), show_alert=True)
    await admin_bot_settings(callback)


# ---------- РЕДАКТИРОВАНИЕ НАСТРОЕК ----------
@router.callback_query(F.data.startswith("settings_edit:"))
async def settings_edit_start(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    key = callback.data.split(":", 1)[1]
    if key not in _ADMIN_SETTING_GUIDES:
        await callback.answer(t('Неизвестная настройка.'), show_alert=True)
        return

    await state.clear()
    await state.update_data(settings_key=key)
    label, explanation, example = _setting_guide(key)
    async with async_session() as session:
        current_value = await _get_admin_setting_current_value(session, key)

    if key == "weekly_promo_day":
        day_names = [t('ПН'), t('ВТ'), t('СР'), t('ЧТ'), t('ПТ'), t('СБ'), t('ВС')]
        try:
            day_index = int(current_value)
            current_day = day_names[day_index] if 0 <= day_index < 7 else current_value
        except (TypeError, ValueError):
            current_day = current_value
        kb_rows = [
            [InlineKeyboardButton(text=day_names[i], callback_data=f"settings_set_day:{i}") for i in range(4)],
            [InlineKeyboardButton(text=day_names[i], callback_data=f"settings_set_day:{i}") for i in range(4, 7)],
            [InlineKeyboardButton(text="↩️ Вернуть стандартный день" if current_language() == "ru" else "↩️ Restore default day", callback_data="settings_reset_one:weekly_promo_day")],
            [InlineKeyboardButton(text=t('❌ Отмена'), callback_data="settings_edit_cancel")],
        ]
        now_label = "Сейчас" if current_language() == "ru" else "Current"
        choose_text = "Выбери день кнопкой ниже." if current_language() == "ru" else "Choose a day using the buttons below."
        text = (
            f"📅 <b>{escape(label)}</b>\n\n{escape(explanation)}\n\n"
            f"<b>{now_label}:</b> {escape(str(current_day))}\n{choose_text}"
        )
        await callback.message.answer(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))
        await callback.answer()
        return

    await state.set_state(BotSettingsState.waiting_value)
    if current_language() == "ru":
        text = (
            f"✏️ <b>{escape(label)}</b>\n\n{escape(explanation)}\n\n"
            f"<b>Сейчас:</b> <code>{escape(current_value)}</code>\n"
            f"<b>Пример:</b> <code>{escape(example)}</code>\n"
            f"<b>Формат:</b> {escape(_setting_input_hint(key))}\n\n"
            "Отправь новое значение отдельным сообщением.\n"
            "Чтобы вернуть стандартное значение, нажми кнопку ниже или отправь дефис <code>-</code>."
        )
        reset_label, cancel_label = "↩️ Вернуть стандартное значение", "❌ Отмена"
    else:
        text = (
            f"✏️ <b>{escape(label)}</b>\n\n{escape(explanation)}\n\n"
            f"<b>Current value:</b> <code>{escape(current_value)}</code>\n"
            f"<b>Example:</b> <code>{escape(example)}</code>\n"
            f"<b>Format:</b> {escape(_setting_input_hint(key))}\n\n"
            "Send the new value in a separate message.\n"
            "To restore the standard value, tap the button below or send a hyphen <code>-</code>."
        )
        reset_label, cancel_label = "↩️ Restore standard value", "❌ Cancel"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=reset_label, callback_data=f"settings_reset_one:{key}")],
        [InlineKeyboardButton(text=cancel_label, callback_data="settings_edit_cancel")],
    ])
    await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()

@router.callback_query(F.data.startswith("settings_set_day:"))
async def settings_set_day(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    day_val = callback.data.split(":", 1)[1]
    if day_val not in {str(i) for i in range(7)}:
        await callback.answer(t('Неизвестный день недели.'), show_alert=True)
        return

    data = await state.get_data()
    key = data.get("settings_key", "weekly_promo_day")
    if key != "weekly_promo_day":
        await state.clear()
        await callback.answer(t('Сначала открой настройку дня недели заново.'), show_alert=True)
        return

    async with async_session() as session:
        from app.services import set_setting
        await set_setting(session, key, day_val)
    await state.clear()
    await settings_weekly_promo(callback)


@router.callback_query(F.data == "settings_edit_cancel")
async def settings_edit_cancel(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    await state.clear()
    await admin_bot_settings(callback)


@router.callback_query(F.data.startswith("settings_reset_one:"))
async def settings_reset_one(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    key = callback.data.split(":", 1)[1]
    if key not in _ADMIN_SETTING_GUIDES:
        await callback.answer(t('Неизвестная настройка.'), show_alert=True)
        return
    label, _, _ = _setting_guide(key)
    async with async_session() as session:
        from sqlalchemy import delete
        from app.models import BotSetting
        await session.execute(delete(BotSetting).where(BotSetting.key == key))
        await session.commit()
        current_value = await _get_admin_setting_current_value(session, key)
    if key == "weekly_promo_day":
        day_names = [t('ПН'), t('ВТ'), t('СР'), t('ЧТ'), t('ПТ'), t('СБ'), t('ВС')]
        try:
            day_index = int(current_value)
            current_value = day_names[day_index] if 0 <= day_index < 7 else current_value
        except (TypeError, ValueError):
            pass
    await state.clear()

    if current_language() == "ru":
        text = f"✅ <b>{escape(label)}</b> возвращено к стандартному значению: <code>{escape(current_value)}</code>."
        edit_label, back_label = "✏️ Изменить снова", "🔧 К настройкам"
    else:
        text = f"✅ <b>{escape(label)}</b> restored to its standard value: <code>{escape(current_value)}</code>."
        edit_label, back_label = "✏️ Edit again", "🔧 Settings menu"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=edit_label, callback_data=f"settings_edit:{key}")],
        [InlineKeyboardButton(text=back_label, callback_data="settings_edit_cancel")],
    ])
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@router.message(BotSettingsState.waiting_value)
async def settings_edit_save(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id):
        return
    data = await state.get_data()
    key = data.get("settings_key", "")
    if key not in _ADMIN_SETTING_GUIDES:
        await state.clear()
        await message.answer(t('Не удалось определить настройку. Открой её заново из меню.'))
        return
    if not message.text:
        await message.answer(t('Отправь значение текстовым сообщением, например числом из подсказки.'))
        return

    raw_value = message.text.strip()
    label, _, example = _setting_guide(key)
    if raw_value == "-":
        async with async_session() as session:
            from sqlalchemy import delete
            from app.models import BotSetting
            await session.execute(delete(BotSetting).where(BotSetting.key == key))
            await session.commit()
            current_value = await _get_admin_setting_current_value(session, key)
        await state.clear()
        if current_language() == "ru":
            answer = f"✅ <b>{escape(label)}</b> возвращено к стандартному значению: <code>{escape(current_value)}</code>."
        else:
            answer = f"✅ <b>{escape(label)}</b> restored to its standard value: <code>{escape(current_value)}</code>."
        await message.answer(answer, parse_mode="HTML")
        return

    value, error = _parse_admin_setting_value(key, raw_value)
    if error:
        if current_language() == "ru":
            if error == "number":
                hint = f"Введи число, например <code>{escape(example)}</code>."
            elif error == "integer":
                hint = f"Здесь нужно целое число без дробной части. Например: <code>{escape(example)}</code>."
            elif error == "range":
                minimum, maximum = _admin_setting_limits(key)
                hint = f"Значение вне допустимого диапазона: {minimum}–{maximum}. Проверь описание параметра и попробуй снова."
            else:
                hint = "Открой настройку заново из меню."
            await message.answer(f"❌ {hint}", parse_mode="HTML")
        else:
            if error == "number":
                hint = f"Enter a number, for example <code>{escape(example)}</code>."
            elif error == "integer":
                hint = f"Enter a whole number without decimals, for example <code>{escape(example)}</code>."
            elif error == "range":
                minimum, maximum = _admin_setting_limits(key)
                hint = f"Value must be between {minimum} and {maximum}. Check the setting description and try again."
            else:
                hint = "Open the setting again from the menu."
            await message.answer(f"❌ {hint}", parse_mode="HTML")
        return

    async with async_session() as session:
        from app.services import set_setting
        await set_setting(session, key, value)
    await state.clear()
    if current_language() == "ru":
        answer = f"✅ <b>{escape(label)}</b> сохранено: <code>{escape(value)}</code>. Изменение действует сразу."
    else:
        answer = f"✅ <b>{escape(label)}</b> saved as <code>{escape(value)}</code>. The change is active immediately."
    await message.answer(answer, parse_mode="HTML")


# ---------- ПЕРЕКЛЮЧАТЕЛИ ----------
@router.callback_query(F.data.startswith("settings_toggle:"))
async def settings_toggle(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    key = callback.data.split(":", 1)[1]
    async with async_session() as session:
        from app.services import get_setting, set_setting
        current = await get_setting(session, key, "on")
        new_val = "off" if current.lower() == "on" else "on"
        await set_setting(session, key, new_val)
    name_pair = _SETTING_TOGGLE_LABELS.get(key, (key.replace("_", " "), key.replace("_", " ")))
    name = name_pair[0] if current_language() == "ru" else name_pair[1]
    if current_language() == "ru":
        status = "включена" if new_val == "on" else "выключена"
        notice = f"✅ {name}: {status}."
    else:
        status = "enabled" if new_val == "on" else "disabled"
        notice = f"✅ {name}: {status}."
    await callback.answer(notice, show_alert=True)
    # Перезапускаем текущее меню
    if key in ("enable_lottery", "enable_lootboxes"):
        await settings_games(callback)
    elif key == "arcade_enabled":
        await settings_arcade(callback)
    else:
        await admin_bot_settings(callback)


# ---------- СТАРЫЕ ОБРАБОТЧИКИ БАННЕРА ----------
@router.callback_query(F.data == "admin_set_welcome_text")
async def admin_set_welcome_text_start(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    await state.set_state(BotSettingsState.waiting_welcome_text)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t('Отмена'), callback_data="settings_welcome")]])
    await _safe_edit(
        callback,
        t('Введи новый текст приветствия.\nМожно использовать HTML теги.\nДля сброса текста отправь <code>-</code> (дефис).'),
        parse_mode="HTML",
        reply_markup=kb
    )
    await callback.answer()


@router.message(BotSettingsState.waiting_welcome_text)
async def admin_set_welcome_text_finish(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id):
        return
    text = message.html_text.strip()
    if text == "-":
        text = ""
    
    async with async_session() as session:
        from app.services import set_setting
        await set_setting(session, "welcome_text", text)
    
    await message.answer(t('✅ Текст приветствия успешно обновлен!'))
    await state.clear()


@router.callback_query(F.data == "admin_set_welcome_banner")
async def admin_set_welcome_banner_start(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    await state.set_state(BotSettingsState.waiting_welcome_banner)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t('Отмена'), callback_data="settings_welcome")]])
    await _safe_edit(
        callback,
        t('Отправь новую картинку (фото), которая будет использоваться как приветственный баннер.'),
        reply_markup=kb
    )
    await callback.answer()


@router.message(BotSettingsState.waiting_welcome_banner, F.photo)
async def admin_set_welcome_banner_finish(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id):
        return
    photo_id = message.photo[-1].file_id
    
    async with async_session() as session:
        from app.services import set_setting
        await set_setting(session, "welcome_banner_id", photo_id)
        
    await message.answer(t('✅ Приветственный баннер успешно обновлен!'))
    await state.clear()


@router.callback_query(F.data == "admin_reset_welcome_banner")
async def admin_reset_welcome_banner(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    
    async with async_session() as session:
        from app.services import set_setting
        await set_setting(session, "welcome_banner_id", "")
        
    await callback.answer(t('✅ Баннер сброшен! Теперь используется стандартный app/banner.jpg'), show_alert=True)
    await settings_welcome(callback)


# ============================
# АВТО-МОДЕРАЦИЯ И ДОВЕРЕННЫЕ АВТОРЫ
# ============================
@router.callback_query(F.data == "admin_auto_moderation")
async def admin_auto_moderation(callback: CallbackQuery):
    """Показать статистику авто-модерации и переключатель"""
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return

    async with async_session() as session:
        from app.services import get_setting
        db_val = await get_setting(session, "auto_moderation_enabled", "")
        if db_val:
            is_enabled = db_val.lower() == "true"
        else:
            is_enabled = ENABLE_AUTO_MODERATION

        trusted_count = (await session.execute(
            select(func.count(TrustedUploader.id))
        )).scalar_one()
        # Auto-approved is no longer marked by rejection_reason; use 0 or join via UserActionLog if needed
        auto_approved_count = 0

    status_icon = "🟢" if is_enabled else "🔴"
    status_text = t('включена') if is_enabled else t('отключена')

    text = (
        t('⚡ <b>Авто-модерация</b>\n\nСтатус: {status_icon} {status_text}\nДоверенных авторов: {trusted_count}\nАвто-одобрено видео: {auto_approved_count}\n\nДоверенные авторы загружают контент без премодерации.\nУправляйте списком в разделе «🤝 Доверенные авторы».', status_icon=status_icon, status_text=status_text, trusted_count=trusted_count, auto_approved_count=auto_approved_count)
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="🔘 " + (t('Отключить') if is_enabled else t('Включить')),
            callback_data="toggle_auto_mod"
        )],
        [InlineKeyboardButton(text=t('🤝 Доверенные авторы'), callback_data="admin_trusted_uploaders")],
        [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_center")],
    ])
    await _safe_edit(callback, text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data == "toggle_auto_mod")
async def toggle_auto_moderation(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return

    async with async_session() as session:
        from app.services import get_setting, set_setting
        current = await get_setting(session, "auto_moderation_enabled", "")
        # Если пусто — берём из ENV
        if current:
            new_val = "false" if current.lower() == "true" else "true"
        else:
            new_val = "false" if ENABLE_AUTO_MODERATION else "true"
        await set_setting(session, "auto_moderation_enabled", new_val)

    status = t('включена') if new_val == "true" else t('отключена')
    await callback.answer(t('⚡ Авто-модерация {status}!', status=status), show_alert=True)
    await admin_auto_moderation(callback)


@router.callback_query(F.data == "toggle_admin_free")
async def toggle_admin_free(callback: CallbackQuery):
    """Переключить ADMIN FREE — админы покупают всё бесплатно"""
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return

    async with async_session() as session:
        from app.services import get_setting, set_setting
        current = await get_setting(session, "admin_free_enabled", "false")
        new_val = "true" if current.lower() != "true" else "false"
        await set_setting(session, "admin_free_enabled", new_val)

    if current_language() == "ru":
        status = "администраторы теперь покупают бесплатно" if new_val == "true" else "для администраторов действуют обычные цены"
        notice = f"🆓 {status}."
    else:
        status = "admins can now buy for free" if new_val == "true" else "admins now pay the standard prices"
        notice = f"🆓 {status}."
    await callback.answer(notice, show_alert=True)
    await admin_bot_settings(callback)


@router.callback_query(F.data == "admin_trusted_uploaders")
async def admin_trusted_uploaders(callback: CallbackQuery):
    """Список доверенных авторов + возможность добавить/удалить"""
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return

    async with async_session() as session:
        trusted_rows = (await session.execute(
            select(TrustedUploader, User)
            .join(User, TrustedUploader.trusted_user_id == User.id)
            .order_by(TrustedUploader.created_at.desc())
        )).all()

        admin_ids = {tu.admin_user_id for tu, _ in trusted_rows}
        admin_map = {}
        if admin_ids:
            admins = (await session.execute(
                select(User).where(User.id.in_(admin_ids))
            )).scalars().all()
            admin_map = {admin.id: admin for admin in admins}

    if not trusted_rows:
        text = t('🤝 <b>Доверенные авторы</b>\n\nНет доверенных авторов.\n\nДобавьте автора по ID или @username:')
    else:
        text = t('🤝 <b>Доверенные авторы</b>\n\n')
        for tu, user_obj in trusted_rows:
            admin_obj = admin_map.get(tu.admin_user_id)
            admin_name = escape(get_display_name(admin_obj)) if admin_obj else "?"
            text += t('• {arg0} (добавил {admin_name})\n', arg0=escape(get_display_name(user_obj)), admin_name=admin_name)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('➕ Добавить автора'), callback_data="trusted_add_start")],
        [InlineKeyboardButton(text=t('➖ Удалить автора'), callback_data="trusted_remove_start")],
        [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_center")],
    ])
    await _safe_edit(callback, text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data == "trusted_add_start")
async def trusted_add_start(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    await state.set_state(TrustedUploaderState.waiting_add)
    await callback.message.answer(
        t('🤝 <b>Добавить доверенного автора</b>\n\nВведи ID пользователя или @username:'),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('Отмена'), callback_data="admin_trusted_uploaders")]
        ])
    )
    await callback.answer()


@router.message(TrustedUploaderState.waiting_add)
async def trusted_add_process(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id):
        return

    query = message.text.strip()
    async with async_session() as session:
        if query.isdigit():
            # Здесь ожидается Telegram ID, а не внутренний users.id.
            user = await get_user(session, int(query))
        else:
            if query.startswith("@"):
                query = query[1:]
            user = await get_user_by_username(session, query)

        if not user:
            await message.answer(t('❌ Пользователь не найден.'))
            await state.clear()
            return

        # Проверяем, не добавлен ли уже
        existing = (await session.execute(
            select(TrustedUploader).where(
                TrustedUploader.trusted_user_id == user.id
            )
        )).scalar_one_or_none()

        if existing:
            await message.answer(t('⚠️ {arg0} уже в списке доверенных.', arg0=escape(get_display_name(user))))
            await state.clear()
            return

        admin_user = await get_user(session, message.from_user.id)
        session.add(TrustedUploader(
            admin_user_id=admin_user.id,
            trusted_user_id=user.id,
        ))
        await session.commit()

    await message.answer(t('✅ {arg0} добавлен как доверенный автор!\nТеперь его видео одобряются автоматически.', arg0=escape(get_display_name(user))))
    await state.clear()


@router.callback_query(F.data == "trusted_remove_start")
async def trusted_remove_start(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    await state.set_state(TrustedUploaderState.waiting_remove)
    await callback.message.answer(
        t('➖ <b>Удалить доверенного автора</b>\n\nВведи ID пользователя или @username:'),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('Отмена'), callback_data="admin_trusted_uploaders")]
        ])
    )
    await callback.answer()


@router.message(TrustedUploaderState.waiting_remove)
async def trusted_remove_process(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id):
        return

    query = message.text.strip()
    async with async_session() as session:
        if query.isdigit():
            # Здесь ожидается Telegram ID, а не внутренний users.id.
            user = await get_user(session, int(query))
        else:
            if query.startswith("@"):
                query = query[1:]
            user = await get_user_by_username(session, query)

        if not user:
            await message.answer(t('❌ Пользователь не найден.'))
            await state.clear()
            return

        result = await session.execute(
            select(TrustedUploader).where(
                TrustedUploader.trusted_user_id == user.id
            )
        )
        trusted = result.scalar_one_or_none()

        if not trusted:
            await message.answer(t('⚠️ {arg0} не в списке доверенных.', arg0=escape(get_display_name(user))))
            await state.clear()
            return

        await session.delete(trusted)
        await session.commit()

    await message.answer(t('✅ {arg0} удалён из списка доверенных авторов.', arg0=escape(get_display_name(user))))
    await state.clear()


# ============================
# ДОСРОЧНАЯ ОСТАНОВКА СОБЫТИЙ
# ============================
@router.callback_query(F.data == "admin_events_list_full")
async def admin_events_list_full(callback: CallbackQuery):
    """Полный список событий с кнопками остановки."""
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    async with async_session() as session:
        events = (await session.execute(
            select(Event).order_by(Event.created_at.desc()).limit(20)
        )).scalars().all()

    if not events:
        await callback.message.answer(t('Нет событий.'))
        await callback.answer()
        return

    now = utc_now()
    for ev in events:
        if not ev.is_active:
            status = t('🔴 Отключено')
        elif ev.start_date > now:
            status = t('⏳ Запланировано')
        elif ev.end_date > now:
            status = t('🟢 Активно')
        else:
            status = t('🔴 Завершено')
        text = (
            t('🎉 <b>{arg0}</b>\nСкидка: {discount_percent}% | {status}\nДо: {arg3}', arg0=escape(ev.name), discount_percent=ev.discount_percent, status=status, arg3=ev.end_date.strftime('%d.%m.%Y %H:%M'))
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[])
        if ev.is_active and ev.end_date > now:
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=t('🛑 Остановить'), callback_data=f"event_stop:{ev.id}")],
            ])
        await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.startswith("event_stop:"))
async def event_stop(callback: CallbackQuery):
    """Досрочно остановить событие."""
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    event_id = int(callback.data.split(":")[1])
    async with async_session() as session:
        ev = (await session.execute(
            select(Event).where(Event.id == event_id)
        )).scalar_one_or_none()
        if not ev:
            await callback.answer(t('Событие не найдено.'), show_alert=True)
            return
        ev.is_active = False
        ev.end_date = utc_now()
        await session.commit()
    await callback.message.edit_text(
        t('🛑 Событие «{arg0}» остановлено.', arg0=escape(ev.name)),
        parse_mode="HTML",
    )
    await callback.answer(t('Остановлено!'))


# ============================
# ДОСРОЧНАЯ ОСТАНОВКА АКЦИЙ
# ============================
@router.callback_query(F.data == "admin_sales_list_full")
async def admin_sales_list_full(callback: CallbackQuery):
    """Полный список акций с кнопками остановки."""
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    async with async_session() as session:
        sales = (await session.execute(
            select(ActiveSale).order_by(ActiveSale.id.desc()).limit(20)
        )).scalars().all()

    if not sales:
        await callback.message.answer(t('Нет акций.'))
        await callback.answer()
        return

    for sale in sales:
        status = t('🟢 Активна') if sale.end_date > utc_now() else t('🔴 Завершена')
        text = (
            t('🛍 <b>Акция #{id}</b>\nСкидка: {discount_percent}% на {applies_to} | {status}\nДо: {arg4}', id=sale.id, discount_percent=sale.discount_percent, applies_to=sale.applies_to, status=status, arg4=sale.end_date.strftime('%d.%m.%Y %H:%M'))
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[])
        if sale.end_date > utc_now():
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=t('🛑 Остановить'), callback_data=f"sale_stop:{sale.id}")],
            ])
        await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.startswith("sale_stop:"))
async def sale_stop_force(callback: CallbackQuery):
    """Досрочно остановить акцию."""
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    sale_id = int(callback.data.split(":")[1])
    async with async_session() as session:
        sale = (await session.execute(
            select(ActiveSale).where(ActiveSale.id == sale_id)
        )).scalar_one_or_none()
        if not sale:
            await callback.answer(t('Акция не найдена.'), show_alert=True)
            return
        sale.end_date = utc_now()
        await session.commit()
    await callback.message.edit_text(
        t('🛑 Акция #{sale_id} остановлена.', sale_id=sale_id),
        parse_mode="HTML",
    )
    await callback.answer(t('Остановлена!'))


# ============================
# ОДОБРИТЬ ВСЁ (APPROVE ALL)
# ============================
# Сильные ссылки на фоновые задачи: event loop хранит лишь слабые ссылки,
# поэтому задача без внешней ссылки может быть удалена сборщиком мусора
# до завершения (документация asyncio.create_task).
_background_tasks: set = set()


async def _run_report_job(coro_factory) -> None:
    """Выполняет сборку PDF так, чтобы она дожила до конца на любом хосте.

    На Vercel (IS_SERVERLESS) инстанс замораживается сразу после ответа на
    HTTP-запрос, поэтому ``asyncio.create_task`` умирает вместе с запросом —
    админ получал «⏳ Готовлю отчёт…» и ничего больше. Там ждём результат
    прямо в обработчике. На Render/Docker/VPS (polling) — обычная фоновая
    задача, чтобы не держать апдейт.
    """
    if IS_SERVERLESS:
        await coro_factory()
        return

    _spawn_background_task(coro_factory())


def _spawn_background_task(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


@router.callback_query(F.data == "admin_approve_all")
async def admin_approve_all(callback: CallbackQuery):
    """Показать подтверждение одобрения всех pending-видео."""
    if not is_super_admin(callback.from_user.id):
        await callback.answer(t('Только супер-админ.'), show_alert=True)
        return
    async with async_session() as session:
        pending_count = await count_pending_videos(session)

    if pending_count == 0:
        await callback.message.answer(t('✅ Очередь пуста — нечего одобрять.'))
        await callback.answer()
        return

    await callback.message.answer(
        t('⚠️ <b>Одобрить ВСЕ видео?</b>\n\nВ очереди: <b>{pending_count}</b> файлов.\nВсе будут одобрены, загрузчики получат награды.\nДействие необратимо.', pending_count=pending_count),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text=t('✅ Да, одобрить всё'), callback_data="admin_approve_all_confirm"),
                InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_center"),
            ],
        ]),
    )
    await callback.answer()


async def approve_all_pending_background_task(
    admin_chat_id: int,
    admin_user_id: int,
    bot,
    progress_every: int = 100,
    batch_size: int = 50,
    pause: float = 0.5,
):
    import asyncio
    from app.db import async_session

    total_approved = 0
    last_progress_sent = 0
    approved_by_uploader: dict[int, dict] = {}

    async def notify_uploaders() -> None:
        from app.i18n import language_scope
        for telegram_id, summary in approved_by_uploader.items():
            with language_scope(summary.get("language")):
                notice = t(
                    '✅ Твои публикации одобрены: {count}.\n💰 Начислено: {reward} монет.',
                    count=summary["count"],
                    reward=_fmt_coins_admin(summary["reward"]),
                )
            try:
                await bot.send_message(telegram_id, notice)
            except Exception as exc:
                log_warning(logger, f"approve_all: не удалось уведомить автора {telegram_id}: {exc!r}")

    log_info(logger, f"approve_all: фоновое одобрение запущено (admin_user_id={admin_user_id}, batch_size={batch_size})")
    while True:
        try:
            async with async_session() as session:
                count = await approve_all_pending(
                    session,
                    admin_user_id,
                    limit=batch_size,
                    approved_by_uploader=approved_by_uploader,
                )
                total_approved += count
                if count < batch_size:
                    break
            log_info(logger, f"approve_all: одобрено {total_approved} файлов (пачка {count})")
            if total_approved - last_progress_sent >= progress_every:
                last_progress_sent = total_approved
                try:
                    await bot.send_message(
                        admin_chat_id,
                        t('⏳ <b>Одобрение идёт...</b>\n\nОбработано файлов: <b>{done}</b>', done=total_approved),
                        parse_mode="HTML"
                    )
                except Exception:
                    pass
            if pause > 0:
                await asyncio.sleep(pause)
        except Exception as e:
            log_warning(logger, f"approve_all: ошибка на {total_approved} файле: {e!r}")
            await notify_uploaders()
            try:
                await bot.send_message(
                    admin_chat_id,
                    t('⚠️ <b>Произошла ошибка во время фонового одобрения:</b> {e}\nОдобрено файлов на момент сбоя: <b>{total_approved}</b>', e=e, total_approved=total_approved),
                    parse_mode="HTML"
                )
            except Exception:
                pass
            return

    log_info(logger, f"approve_all: завершено, всего одобрено {total_approved}")
    await notify_uploaders()
    try:
        await bot.send_message(
            admin_chat_id,
            t('🎉 <b>Фоновое одобрение успешно завершено!</b>\n\nВсего одобрено файлов: <b>{total_approved}</b>.\nНаграды начислены всем загрузчикам.', total_approved=total_approved),
            parse_mode="HTML"
        )
    except Exception:
        pass


@router.callback_query(F.data == "admin_approve_all_confirm")
async def admin_approve_all_confirm(callback: CallbackQuery, bot):
    if not is_super_admin(callback.from_user.id):
        await callback.answer(t('Только супер-админ.'), show_alert=True)
        return
    
    async with async_session() as session:
        # /admin доступен супер-админу из ENV даже до /start. Раньше в таком
        # случае сюда попадал admin_id=0, а журнал approve_all с FK на users.id
        # ронял всю пачку. Регистрируем администратора до запуска транзакций,
        # чтобы и аудит действия, и начисление наград завершились успешно.
        admin, _ = await get_or_create_user(
            session,
            telegram_id=callback.from_user.id,
            username=callback.from_user.username,
            first_name=callback.from_user.first_name,
            last_name=callback.from_user.last_name,
        )
        admin_id = admin.id
        total_pending = await count_pending_videos(session)
        
    if total_pending == 0:
        await callback.message.edit_text(t('Очередь модерации пуста!'))
        await callback.answer(t('Очередь пуста!'))
        return
        
    await callback.message.edit_text(
        t('⏳ <b>Запущено фоновое одобрение!</b>\n\nБот начал обрабатывать <b>{total_pending}</b> файлов в фоновом режиме.\nТы можешь закрыть бота и заниматься своими делами. По завершении ты получишь личное сообщение от бота! 🚀', total_pending=total_pending),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('◀️ Админ-панель'), callback_data="admin_center")]
        ])
    )
    await callback.answer(t('Фоновое одобрение запущено!'))

    if IS_SERVERLESS:
        # Serverless (Vercel webhook): инстанс замораживается сразу после
        # ответа на HTTP-запрос, поэтому create_task здесь не доживёт до конца —
        # выполняем синхронно прямо в обработчике. Прогресс виден по
        # промежуточным сообщениям «⏳ Одобрение идёт...».
        await approve_all_pending_background_task(
            admin_chat_id=callback.message.chat.id,
            admin_user_id=admin_id,
            bot=bot,
        )
    else:
        # Постоянный хост (polling, Render/Docker/VPS): фоновая задача,
        # ссылка на неё хранится в _background_tasks, чтобы GC не удалил.
        _spawn_background_task(
            approve_all_pending_background_task(
                admin_chat_id=callback.message.chat.id,
                admin_user_id=admin_id,
                bot=bot
            )
        )


# ============================
# ЖАЛОБЫ НА ВИДЕО
# ============================
@router.callback_query(F.data == "admin_reports")
async def admin_reports_menu(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    async with async_session() as session:
        reports = await get_pending_reports(session, limit=20)

    if not reports:
        await callback.message.answer(
            t('✅ Нет жалоб на рассмотрении.'),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_center")],
            ]),
        )
        await callback.answer()
        return

    text = t('🚨 <b>Жалобы на контент</b>\n\n')
    for r in reports[:10]:
        reason_label = REPORT_REASONS.get(r.reason, r.reason)
        text += (
            t('#{id} | {reason_label}\n  Видео #{video_id} | От user_id={reporter_user_id}\n', id=r.id, reason_label=reason_label, video_id=r.video_id, reporter_user_id=r.reporter_user_id)
        )
        if r.comment:
            text += f"  💬 {escape(r.comment[:80])}\n"
        text += "\n"

    # Кнопки для каждой жалобы
    kb_rows = []
    for r in reports[:10]:
        reason_label = REPORT_REASONS.get(r.reason, r.reason)
        kb_rows.append([
            InlineKeyboardButton(
                text=t('✅ Отклонить #{id}', id=r.id),
                callback_data=f"report_dismiss:{r.id}",
            ),
            InlineKeyboardButton(
                text=t('🗑 Удалить видео #{video_id}', video_id=r.video_id),
                callback_data=f"report_remove_video:{r.id}:{r.video_id}",
            ),
        ])
        kb_rows.append([
            InlineKeyboardButton(
                text=t('👀 Посмотреть видео #{video_id}', video_id=r.video_id),
                callback_data=f"report_view_video:{r.id}:{r.video_id}",
            ),
        ])
    kb_rows.append([InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_center")])

    await callback.message.answer(
        text, parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("report_view_video:"))
async def report_view_video(callback: CallbackQuery):
    """Открыть публикацию из жалобы без ручного поиска по ID."""
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer(t('Неверный формат.'), show_alert=True)
        return
    try:
        report_id = int(parts[1])
        video_id = int(parts[2])
    except ValueError:
        await callback.answer(t('Неверный формат.'), show_alert=True)
        return

    async with async_session() as session:
        report = await session.get(VideoReport, report_id)
        video = await get_video_by_id(session, video_id)
        uploader = await get_user_by_id(session, video.uploader_user_id) if video else None
    if not report or report.video_id != video_id or not video:
        await callback.answer(t('Видео или жалоба больше недоступны.'), show_alert=True)
        return

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=t('✅ Оставить видео'), callback_data=f"report_dismiss:{report.id}"),
            InlineKeyboardButton(text=t('🗑 Удалить видео'), callback_data=f"report_remove_video:{report.id}:{video.id}"),
        ],
        [InlineKeyboardButton(text=t('◀️ К жалобам'), callback_data="admin_reports")],
    ])
    await _send_admin_video_card(callback.message, video, uploader, keyboard)
    await callback.answer()


@router.callback_query(F.data.startswith("report_dismiss:"))
async def report_dismiss(callback: CallbackQuery):
    """Отклонить жалобу (оставить видео)."""
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    report_id = int(callback.data.split(":")[1])
    async with async_session() as session:
        admin = await get_user(session, callback.from_user.id)
        rep = (await session.execute(
            select(VideoReport).where(VideoReport.id == report_id)
        )).scalar_one_or_none()
        
        ok = await dismiss_report(session, report_id, admin.id if admin else 0)
        
        if ok and rep:
            reporter = await get_user_by_id(session, rep.reporter_user_id)
            if reporter:
                try:
                    await callback.bot.send_message(
                        reporter.telegram_id,
                        t('📢 Админ рассмотрел вашу жалобу на видео #{video_id} и принятое решение: Оставить видео', video_id=rep.video_id),
                    )
                except Exception:
                    pass
    if ok:
        await callback.answer(t('Жалоба отклонена ✅'))
    else:
        await callback.answer(t('Жалоба не найдена.'), show_alert=True)


@router.callback_query(F.data.startswith("report_remove_video:"))
async def report_remove_video(callback: CallbackQuery):
    """Удалить одобренное видео по жалобе: наградить автора выбранной жалобы и оштрафовать автора."""
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer(t('Неверный формат.'), show_alert=True)
        return
    report_id = int(parts[1])
    video_id = int(parts[2])
    awarded_telegram_id = None
    uploader_telegram_id = None
    async with async_session() as session:
        admin = await get_user(session, callback.from_user.id)
        report = (await session.execute(
            select(VideoReport).where(VideoReport.id == report_id).with_for_update()
        )).scalar_one_or_none()
        video = (await session.execute(
            select(Video).where(Video.id == video_id).with_for_update()
        )).scalar_one_or_none()
        if (not report or report.video_id != video_id or report.status != "pending"
                or not video or video.status != "approved"):
            await callback.answer(t('Видео или жалоба уже обработаны.'), show_alert=True)
            return

        # Only the report selected by the moderator receives the bounty. Other
        # pending reports are closed with the decision but are not rewarded.
        reporter = await get_user_by_id(session, report.reporter_user_id)
        uploader = await get_user_by_id(session, video.uploader_user_id)
        if not reporter or not uploader or reporter.id == uploader.id:
            await callback.answer(t('Не удалось определить автора видео или жалобы.'), show_alert=True)
            return

        video.status = "rejected"
        video.rejection_reason = "removed_by_report"
        report.status = "reviewed"
        report.reviewed_by = admin.id if admin else 0
        await change_balance_atomic(
            session, uploader.id, Decimal("-40"), "report_video_penalty",
            source_id=video.id, admin_id=admin.id if admin else None,
            details=f"video_id={video.id}; report_id={report.id}", allow_negative=True,
        )
        await change_balance_atomic(
            session, reporter.id, Decimal("20"), "report_video_reward",
            source_id=video.id, admin_id=admin.id if admin else None,
            details=f"video_id={video.id}; report_id={report.id}",
        )

        pending_reports = (await session.execute(
            select(VideoReport).where(
                VideoReport.video_id == video_id,
                VideoReport.status == "pending",
            )
        )).scalars().all()
        for other_report in pending_reports:
            other_report.status = "reviewed"
            other_report.reviewed_by = admin.id if admin else 0

        awarded_telegram_id = reporter.telegram_id
        uploader_telegram_id = uploader.telegram_id
        await session.commit()

    for recipient_id, message in (
        (awarded_telegram_id, t('📢 Жалоба подтверждена: за видео #{video_id} начислено 20 монет.', video_id=video_id)),
        (uploader_telegram_id, t('📢 Твоё видео #{video_id} удалено по подтверждённой жалобе. С баланса списано 40 монет.', video_id=video_id)),
    ):
        try:
            await callback.bot.send_message(recipient_id, message)
        except Exception:
            logger.exception("Could not notify user about report decision: telegram_id=%s video_id=%s", recipient_id, video_id)

    await callback.answer(t('Видео удалено. Автор жалобы получил 20, автор видео — штраф 40 монет.', video_id=video_id), show_alert=True)


# ====================================================
# УПРАВЛЕНИЕ АДМИНИСТРАТОРАМИ (👑 Только Super-Admin)
# ====================================================
@router.callback_query(F.data == "admin_manage_admins")
async def cb_admin_manage_admins(callback: CallbackQuery):
    if not is_super_admin(callback.from_user.id):
        await callback.answer(t('Только для супер-админов.'), show_alert=True)
        return
        
    async with async_session() as session:
        admins = (await session.execute(select(User).where(User.is_admin == True))).scalars().all()
        
    text = t('👑 <b>Управление администраторами</b>\n\n')
    if not admins:
        text += t('В базе данных нет администраторов. Только супер-админы из .env.')
    else:
        text += t('Список администраторов в базе данных:\n')
        for i, adm in enumerate(admins, 1):
            name = adm.display_name or adm.username or f"ID {adm.telegram_id}"
            text += f"{i}. {name} (ID: <code>{adm.telegram_id}</code>)\n"
            
    kb_rows = []
    kb_rows.append([InlineKeyboardButton(text=t('➕ Назначить админа'), callback_data="admin_add_admin_start")])
    
    for adm in admins:
        name = adm.display_name or adm.username or f"ID {adm.telegram_id}"
        kb_rows.append([InlineKeyboardButton(text=t('❌ Снять: {arg0}', arg0=name[:20]), callback_data=f"admin_remove_admin:{adm.telegram_id}")])
        
    kb_rows.append([InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_center")])
    
    await _safe_edit(callback, text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))
    await callback.answer()


@router.callback_query(F.data == "admin_add_admin_start")
async def cb_admin_add_admin_start(callback: CallbackQuery, state: FSMContext):
    if not is_super_admin(callback.from_user.id):
        await callback.answer(t('Только для супер-админов.'), show_alert=True)
        return
        
    await state.set_state(AdminManageState.waiting_new_admin)
    await _safe_edit(
        callback,
        '✏️ <b>Назначение администратора</b>\n\nОтправь <b>Telegram ID или @username</b> пользователя.\n\n<i>Пользователь должен хотя бы раз запустить бота, чтобы запись о нём была в базе данных.</i>',
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_manage_admins")]
        ])
    )
    await callback.answer()


@router.message(AdminManageState.waiting_new_admin)
async def process_add_admin(message: Message, state: FSMContext):
    if not is_super_admin(message.from_user.id):
        return
        
    text_val = (message.text or "").strip()
    async with async_session() as session:
        user = await resolve_user_identifier(session, text_val)
        tid = user.telegram_id if user else None
        if not user:
            await message.answer(
                t('❌ Пользователь с Telegram ID <code>{tid}</code> не найден в базе данных.\nУбедись, что он запустил бота и создал профиль.', tid=tid),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text=t('◀️ К админам'), callback_data="admin_manage_admins")]
                ])
            )
            return
            
        if user.is_admin:
            await message.answer(
                t('ℹ️ Пользователь <b>{arg0}</b> уже является администратором.', arg0=user.display_name or user.username or tid),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text=t('◀️ К админам'), callback_data="admin_manage_admins")]
                ])
            )
            await state.clear()
            return
            
        user.is_admin = True
        await session.commit()
        
    await message.answer(
        t('✅ Пользователь <b>{arg0}</b> успешно назначен администратором!', arg0=user.display_name or user.username or tid),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('◀️ К админам'), callback_data="admin_manage_admins")]
        ])
    )
    await state.clear()


@router.callback_query(F.data.startswith("admin_remove_admin:"))
async def cb_admin_remove_admin(callback: CallbackQuery):
    if not is_super_admin(callback.from_user.id):
        await callback.answer(t('Только для супер-админов.'), show_alert=True)
        return
        
    tid = int(callback.data.split(":", 1)[1])
    async with async_session() as session:
        user = await get_user(session, tid)
        if user:
            user.is_admin = False
            await session.commit()
            await callback.answer(t('Администратор {arg0} удален.', arg0=user.display_name or tid))
        else:
            await callback.answer(t('Пользователь не найден.'))
            
    await cb_admin_manage_admins(callback)


# ====================================================
# СОЗДАНИЕ ОФФЕРОВ (FSM)
# ====================================================
@router.callback_query(F.data == "admin_create_offer")
async def cb_admin_create_offer_start(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
        
    await state.set_state(AdminOfferCreateState.waiting_title)
    
    text = (
        t('📝 <b>Создание оффера (Шаг 1/7)</b>\n\n⚠️ <b>Важно:</b> можно рекламировать каналы, группы, чаты и ботов Telegram.\n• публичные каналы / группы / чаты с username бот может проверять автоматически\n• для ботов, приватных инвайтов и некоторых ссылок авто-проверка недоступна — там подтверждение будет ручным\n• серые, мутные и запрещённые проекты не допускаются\n\nВведи <b>название оффера</b> (например, <i>Подписка на игровой канал</i>):')
    )
    
    await _safe_edit(
        callback,
        text,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_offers_menu")]
        ])
    )
    await callback.answer()


@router.message(AdminOfferCreateState.waiting_title)
async def process_offer_title(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id): return
    title = (message.text or "").strip()
    if not title or len(title) > 100:
        await message.answer(t('❌ Введи название длиной от 1 до 100 символов:'))
        return
        
    await state.update_data(title=title)
    await state.set_state(AdminOfferCreateState.waiting_description)
    await message.answer(
        t('📝 <b>Создание оффера (Шаг 2/7)</b>\n\nВведи <b>описание оффера</b> (что нужно сделать пользователю):'),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_offers_menu")]
        ])
    )


@router.message(AdminOfferCreateState.waiting_description)
async def process_offer_description(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id): return
    description = (message.text or "").strip()
    if not description or len(description) > 1500:
        await message.answer(t('❌ Введи описание длиной от 1 до 1500 символов:'))
        return
        
    await state.update_data(description=description)
    await state.set_state(AdminOfferCreateState.waiting_url)
    await message.answer(
        t('🔗 <b>Создание оффера (Шаг 3/7)</b>\n\nВведи <b>ссылку на Telegram-проект</b> — канал, группу, чат или бота\n(например, <code>https://t.me/my_channel</code>, <code>https://t.me/MyBot?start=promo</code>, <code>https://t.me/+invite</code>):'),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_offers_menu")]
        ])
    )


@router.message(AdminOfferCreateState.waiting_url)
async def process_offer_url(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id): return
    url = normalize_telegram_url(message.text or "")
    if not url:
        await message.answer(t('❌ Нужна корректная ссылка t.me/... или @username Telegram-проекта.'))
        return

    await state.update_data(channel_url=url)
    await state.set_state(AdminOfferCreateState.waiting_reward_preview)
    await message.answer(
        t('💰 <b>Создание оффера (Шаг 4/7)</b>\n\nВведи <b>награду за старт</b> (число монет, например, <code>50</code>):'),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_offers_menu")]
        ])
    )


@router.message(AdminOfferCreateState.waiting_reward_preview)
async def process_offer_reward_preview(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id): return
    val = (message.text or "").strip().replace(",", ".")
    try:
        reward = Decimal(val)
        if not reward.is_finite() or reward < 0: raise ValueError()
    except Exception:
        await message.answer(t('❌ Некорректное число монет. Введи положительное число:'))
        return
        
    await state.update_data(reward_preview=str(reward))
    await state.set_state(AdminOfferCreateState.waiting_reward_final)
    await message.answer(
        t('💰 <b>Создание оффера (Шаг 5/7)</b>\n\nВведи <b>награду за финальную подписку</b> (число монет, например, <code>350</code>):'),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_offers_menu")]
        ])
    )


@router.message(AdminOfferCreateState.waiting_reward_final)
async def process_offer_reward_final(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id): return
    val = (message.text or "").strip().replace(",", ".")
    try:
        reward = Decimal(val)
        if not reward.is_finite() or reward < 0: raise ValueError()
    except Exception:
        await message.answer(t('❌ Некорректное число монет. Введи положительное число:'))
        return
        
    await state.update_data(reward_final=str(reward))
    await state.set_state(AdminOfferCreateState.waiting_penalty)
    await message.answer(
        t('💰 <b>Создание оффера (Шаг 6/7)</b>\n\nВведи <b>штраф за отписку</b> (сколько монет спишется дополнительно, если пользователь отпишется):\n<i>Рекомендуется: сумма, превышающая награду, чтобы отписка была невыгодной.</i>'),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_offers_menu")]
        ])
    )


@router.message(AdminOfferCreateState.waiting_penalty)
async def process_offer_penalty(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id): return
    val = (message.text or "").strip().replace(",", ".")
    try:
        penalty = Decimal(val)
        if not penalty.is_finite() or penalty < 0: raise ValueError()
    except Exception:
        await message.answer(t('❌ Некорректное число монет. Введи положительное число:'))
        return
        
    await state.update_data(penalty_unsubscribe=str(penalty))
    await state.set_state(AdminOfferCreateState.waiting_duration)
    await message.answer(
        t('📅 <b>Создание оффера (Шаг 7/7)</b>\n\nСколько дней оффер должен быть активен после публикации? Введи число от 1 до 365:'),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_offers_menu")]
        ]),
    )


@router.message(AdminOfferCreateState.waiting_duration)
async def process_offer_duration(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id):
        return
    try:
        duration_days = int((message.text or "").strip())
        if not 1 <= duration_days <= 365:
            raise ValueError
    except ValueError:
        await message.answer(t('❌ Введи целое число дней от 1 до 365.'))
        return

    await state.update_data(duration_days=duration_days)
    await finalize_admin_offer(message, state)


async def finalize_admin_offer(callback_or_message, state: FSMContext):
    data = await state.get_data()
    async with async_session() as session:
        from app.services import admin_create_offer
        offer = await admin_create_offer(
            session,
            title=data["title"],
            description=data["description"],
            channel_url=data["channel_url"],
            reward_preview=Decimal(data["reward_preview"]),
            reward_final=Decimal(data["reward_final"]),
            penalty_unsubscribe=Decimal(data.get("penalty_unsubscribe", 0)),
            duration_days=int(data.get("duration_days", 30)),
            admin_telegram_id=callback_or_message.from_user.id,
        )

    text = (
        t('🎉 <b>Оффер успешно создан!</b>\n\n• Название: <b>{arg0}</b>\n• Награды: {reward_preview} + {reward_final} монет\n• Штраф отписки: {penalty_unsubscribe} монет\n• Срок: {duration_days} дней\n• Ссылка: {arg5}', arg0=escape(offer.title), reward_preview=offer.reward_preview, reward_final=offer.reward_final, penalty_unsubscribe=offer.penalty_unsubscribe, duration_days=offer.duration_days, arg5=escape(offer.channel_url))
    )
    
    if isinstance(callback_or_message, CallbackQuery):
        await callback_or_message.message.answer(
            text,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=t('◀️ К офферам'), callback_data="admin_offers_menu")]
            ])
        )
    else:
        await callback_or_message.answer(
            text,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=t('◀️ К офферам'), callback_data="admin_offers_menu")]
            ])
        )
    await state.clear()


# Remove the process_offer_penalty_unsubscribe function completely


# ====================================================
# ОПРОСЫ АДМИНИСТРАТОРА С НАГРАДОЙ
# ====================================================
_POLL_REWARD = Decimal("100.00")
_POLL_TYPE_LABELS = {
    "single": "один вариант",
    "multiple": "несколько вариантов",
    "text": "свободный ответ",
}


def _poll_admin_keyboard(polls: list[AdminPoll]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text=t('➕ Создать опрос'), callback_data="admin_poll_create")],
    ]
    for poll in polls[:8]:
        status = "🟢" if poll.is_active else "⚫"
        rows.append([
            InlineKeyboardButton(
                text=f"{status} #{poll.id} {poll.question[:34]}",
                callback_data=f"admin_poll_view:{poll.id}",
            )
        ])
    rows.append([InlineKeyboardButton(text=t('◀️ Админ-панель'), callback_data="admin_center")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _render_admin_polls_menu(callback: CallbackQuery) -> None:
    async with async_session() as session:
        polls = (await session.execute(
            select(AdminPoll).order_by(AdminPoll.is_active.desc(), AdminPoll.id.desc()).limit(8)
        )).scalars().all()
        active_count = int((await session.execute(
            select(func.count(AdminPoll.id)).where(AdminPoll.is_active == True)
        )).scalar_one() or 0)

    text = (
        t('🎯 <b>Опросы с наградой</b>\n\nСоздавайте опросы с выбором одного варианта, несколькими вариантами или свободным ответом. За одно успешное прохождение активного опроса пользователь получает <b>{_POLL_REWARD:.0f} монет</b>.\n\nАктивных опросов: <b>{active_count}</b>', _POLL_REWARD=_POLL_REWARD, active_count=active_count)
    )
    await _safe_edit(
        callback,
        text,
        parse_mode="HTML",
        reply_markup=_poll_admin_keyboard(polls),
    )


@router.callback_query(F.data == "admin_polls")
async def admin_polls_menu(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    await state.clear()
    await _render_admin_polls_menu(callback)
    await callback.answer()


@router.callback_query(F.data == "admin_poll_create")
async def admin_poll_create(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    await state.clear()
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('🔘 Выбор одного варианта'), callback_data="admin_poll_type:single")],
        [InlineKeyboardButton(text=t('☑️ Несколько вариантов'), callback_data="admin_poll_type:multiple")],
        [InlineKeyboardButton(text=t('✍️ Свободный ответ'), callback_data="admin_poll_type:text")],
        [InlineKeyboardButton(text=t('◀️ Назад'), callback_data="admin_polls")],
    ])
    await _safe_edit(
        callback,
        t('➕ <b>Новый опрос</b>\n\nВыбери формат ответа. Награда за прохождение всегда составляет <b>{_POLL_REWARD:.0f} монет</b>.', _POLL_REWARD=_POLL_REWARD),
        parse_mode="HTML",
        reply_markup=keyboard,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("admin_poll_type:"))
async def admin_poll_select_type(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    poll_type = callback.data.split(":", 1)[1]
    if poll_type not in _POLL_TYPE_LABELS:
        await callback.answer(t('Неизвестный формат.'), show_alert=True)
        return
    await state.set_state(AdminPollCreationState.waiting_question)
    await state.update_data(poll_type=poll_type)
    await callback.message.answer(
        t('✍️ Напиши вопрос опроса одним сообщением (от 1 до 1000 символов).'),
    )
    await callback.answer()


async def _show_poll_preview(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    question = escape(data["poll_question"])
    poll_type = data["poll_type"]
    options = data.get("poll_options", [])
    details = ""
    if options:
        details = t('\n\n<b>Варианты:</b>\n') + "\n".join(
            f"{idx + 1}. {escape(option)}" for idx, option in enumerate(options)
        )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t('🚀 Разослать опрос'), callback_data="admin_poll_confirm")],
        [InlineKeyboardButton(text=t('❌ Отмена'), callback_data="admin_polls")],
    ])
    await message.answer(
        t('📋 <b>Предпросмотр опроса</b>\n\n<b>Формат:</b> {arg0}\n<b>Вопрос:</b> {question}{details}\n\nНаграда каждому участнику: <b>{_POLL_REWARD:.0f} монет</b>.\n\nРазослать опрос всем активным пользователям?', arg0=t(_POLL_TYPE_LABELS[poll_type]), question=question, details=details, _POLL_REWARD=_POLL_REWARD),
        parse_mode="HTML",
        reply_markup=keyboard,
    )


@router.message(AdminPollCreationState.waiting_question)
async def admin_poll_receive_question(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id):
        return
    question = (message.text or "").strip()
    if not question:
        await message.answer(t('❌ Вопрос не может быть пустым.'))
        return
    if len(question) > 1000:
        await message.answer(t('❌ Вопрос слишком длинный: максимум 1000 символов.'))
        return
    await state.update_data(poll_question=question)
    data = await state.get_data()
    if data.get("poll_type") == "text":
        await state.update_data(poll_options=[])
        await _show_poll_preview(message, state)
        return
    await state.set_state(AdminPollCreationState.waiting_options)
    await message.answer(
        t('📝 Отправь варианты ответов: по одному варианту в каждой строке.\nНужно от 2 до 12 вариантов, каждый не длиннее 64 символов.'),
    )


@router.message(AdminPollCreationState.waiting_options)
async def admin_poll_receive_options(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id):
        return
    options = [line.strip() for line in (message.text or "").splitlines() if line.strip()]
    if not 2 <= len(options) <= 12:
        await message.answer(t('❌ Нужно указать от 2 до 12 вариантов — каждый с новой строки.'))
        return
    if len(set(option.casefold() for option in options)) != len(options):
        await message.answer(t('❌ Варианты не должны повторяться.'))
        return
    if any(len(option) > 64 for option in options):
        await message.answer(t('❌ Каждый вариант должен быть не длиннее 64 символов.'))
        return
    await state.update_data(poll_options=options)
    await _show_poll_preview(message, state)


async def _broadcast_admin_poll(bot, creator_telegram_id: int, poll_id: int) -> None:
    """Рассылает опрос фоном, не блокируя обработку обновлений бота."""
    async with async_session() as session:
        poll = await session.get(AdminPoll, poll_id)
        targets = (await session.execute(
            select(User.telegram_id).where(User.status == "active")
        )).scalars().all()
    if not poll or not poll.is_active:
        return

    try:
        options = json.loads(poll.options_json or "[]")
    except (TypeError, json.JSONDecodeError):
        options = []

    reward = int(Decimal(str(poll.reward or _POLL_REWARD)))
    header = (
        t('📊 <b>Опрос от администрации</b>\n\n{arg0}\n\nПройди опрос один раз и получи <b>{reward} монет</b>.', arg0=escape(poll.question), reward=reward)
    )
    keyboard = poll_answer_keyboard(poll.poll_type, poll.id, options)

    sent = 0
    for telegram_id in targets:
        try:
            await bot.send_message(telegram_id, header, parse_mode="HTML", reply_markup=keyboard)
            sent += 1
            if sent % 30 == 0:
                await asyncio.sleep(0.5)
        except Exception:
            continue

    try:
        await bot.send_message(
            creator_telegram_id,
            t('✅ <b>Опрос #{poll_id} разослан.</b>\n\nДоставлено: <b>{sent}</b> активным пользователям.', poll_id=poll_id, sent=sent),
            parse_mode="HTML",
        )
    except Exception:
        pass


@router.callback_query(F.data == "admin_poll_confirm")
async def admin_poll_confirm(callback: CallbackQuery, state: FSMContext, bot):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    data = await state.get_data()
    question = (data.get("poll_question") or "").strip()
    poll_type = data.get("poll_type")
    options = data.get("poll_options", [])
    if not question or poll_type not in _POLL_TYPE_LABELS:
        await callback.answer(t('Черновик опроса не найден. Создай его заново.'), show_alert=True)
        return
    if poll_type in {"single", "multiple"} and not options:
        await callback.answer(t('Укажи варианты ответов.'), show_alert=True)
        return

    async with async_session() as session:
        admin = await get_user(session, callback.from_user.id)
        poll = AdminPoll(
            question=question,
            poll_type=poll_type,
            options_json=json.dumps(options, ensure_ascii=False),
            reward=_POLL_REWARD,
            created_by=admin.id if admin else None,
        )
        session.add(poll)
        await session.commit()
        poll_id = poll.id

    await state.clear()
    await _safe_edit(
        callback,
        t('⏳ <b>Опрос #{poll_id} создаётся и рассылается в фоновом режиме.</b>\n\nПосле завершения рассылки бот пришлёт количество доставленных сообщений.', poll_id=poll_id),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t('📊 К опросам'), callback_data="admin_polls")],
        ]),
    )
    await callback.answer(t('Рассылка запущена.'))
    asyncio.create_task(_broadcast_admin_poll(bot, callback.from_user.id, poll_id))


@router.callback_query(F.data.startswith("admin_poll_view:"))
async def admin_poll_view(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    try:
        poll_id = int(callback.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await callback.answer(t('Некорректный опрос.'), show_alert=True)
        return

    async with async_session() as session:
        poll = await session.get(AdminPoll, poll_id)
        responses = (await session.execute(
            select(AdminPollResponse).where(AdminPollResponse.poll_id == poll_id).order_by(AdminPollResponse.id.asc())
        )).scalars().all() if poll else []
    if not poll:
        await callback.answer(t('Опрос не найден.'), show_alert=True)
        return

    try:
        options = json.loads(poll.options_json or "[]")
    except (TypeError, json.JSONDecodeError):
        options = []
    status = t('🟢 активен') if poll.is_active else t('⚫ завершён')
    text = (
        t('📊 <b>Опрос #{id}</b> — {status}\n\n<b>Вопрос:</b> {arg2}\n<b>Формат:</b> {arg3}\n<b>Ответов:</b> {arg4}\n<b>Выдано наград:</b> {arg5} монет\n\n', id=poll.id, status=status, arg2=escape(poll.question), arg3=t(_POLL_TYPE_LABELS.get(poll.poll_type, poll.poll_type)), arg4=len(responses), arg5=len([response for response in responses if response.rewarded_at]) * int(Decimal(str(poll.reward or _POLL_REWARD))))
    )
    if poll.poll_type in {"single", "multiple"}:
        counts = [0 for _ in options]
        for response in responses:
            try:
                for index in json.loads(response.answer_options_json or "[]"):
                    if isinstance(index, int) and 0 <= index < len(counts):
                        counts[index] += 1
            except (TypeError, json.JSONDecodeError):
                continue
        text += t('<b>Распределение ответов:</b>\n') + "\n".join(
            f"{index + 1}. {escape(option)} — <b>{counts[index]}</b>"
            for index, option in enumerate(options)
        )
    else:
        text += t('<b>Последние ответы:</b>\n')
        if responses:
            text += "\n".join(
                f"• {escape((response.answer_text or '—')[:180])}"
                for response in responses[-8:]
            )
        else:
            text += t('Пока нет.')

    rows = []
    if poll.is_active:
        rows.append([InlineKeyboardButton(text=t('⏹ Завершить опрос'), callback_data=f"admin_poll_close:{poll.id}")])
    rows.append([InlineKeyboardButton(text=t('◀️ К опросам'), callback_data="admin_polls")])
    await _safe_edit(
        callback,
        text[:4000],
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("admin_poll_close:"))
async def admin_poll_close(callback: CallbackQuery):
    if not await check_admin(callback.from_user.id):
        await callback.answer()
        return
    try:
        poll_id = int(callback.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await callback.answer(t('Некорректный опрос.'), show_alert=True)
        return
    async with async_session() as session:
        poll = await session.get(AdminPoll, poll_id)
        if not poll or not poll.is_active:
            await callback.answer(t('Опрос уже завершён или не найден.'), show_alert=True)
            return
        poll.is_active = False
        poll.closed_at = utc_now()
        await session.commit()
    await callback.answer(t('Опрос завершён.'))
    await admin_poll_view(callback)


# Private curator assignment. Admins can resolve a numeric Telegram ID or exact @username.
@router.callback_query(F.data == "admin_assign_curator_start")
async def curator_admin_button(callback: CallbackQuery, state: FSMContext):
    if not await check_admin(callback.from_user.id):
        return
    await state.set_state(CuratorAssignState.waiting_identifier)
    await callback.message.answer("Отправь Telegram ID, @username или уникальный ник. Пользователь должен хотя бы раз запустить бота.")
    await callback.answer()


@router.message(Command("curator_admin"))
async def curator_admin_start(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id):
        return
    await state.set_state(CuratorAssignState.waiting_identifier)
    await message.answer("Отправь Telegram ID, @username или уникальный ник. Пользователь должен хотя бы раз запустить бота.")


@router.message(CuratorAssignState.waiting_identifier)
async def curator_admin_assign(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id):
        return
    identifier = (message.text or "").strip()
    data = await state.get_data()
    async with async_session() as session:
        user = await resolve_user_identifier(session, identifier)
        if not user:
            await message.answer("Пользователь не найден. Проверь ID/@username: он должен быть точным, и пользователь должен запускать бота.")
            return
        if data.get("remove_curator"):
            user.curator_status = "none"
            await session.commit()
            await state.clear()
            await message.answer("Роль смотрящего снята.")
            return
        if user.curator_status == "active":
            await message.answer("Пользователь уже назначен смотрящим.")
            await state.clear()
            return
        user.curator_status = "active"
        telegram_id = user.telegram_id
        await session.commit()
    await state.clear()
    try:
        await message.bot.send_message(
            telegram_id,
            "🧭 <b>Тебя назначили смотрящим</b>\n\nМожно размечать состав уже одобренных видео: «Только мужчины», «Только женщины» или «Мужчины и женщины». Метки описывают видимый состав видео, не ориентацию. Выбери одну метку для каждого видео, чтобы перейти к следующему.\n\nРоль не позволяет одобрять, отклонять или публиковать ожидающий контент — это делают администраторы. Для начала открой /curator. Роль можно снять в любой момент из инструментов смотрящего.",
            parse_mode="HTML",
        )
        await message.answer(f"Смотрящий назначен пользователю {identifier}.")
    except Exception:
        await message.answer(f"Смотрящий назначен пользователю {identifier}, но уведомление не доставлено. Пользователь должен запустить бота, чтобы получить сообщение.")


@router.message(Command("curator_remove"))
async def curator_remove_start(message: Message, state: FSMContext):
    if not await check_admin(message.from_user.id):
        return
    await state.set_state(CuratorAssignState.waiting_identifier)
    await state.update_data(remove_curator=True)
    await message.answer("Отправь Telegram ID или @username смотрящего, чтобы снять роль.")
