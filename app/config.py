import os
from dotenv import load_dotenv

load_dotenv()


def _get_str(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _get_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw.strip())
    except Exception:
        return default


def _get_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return float(raw.strip())
    except Exception:
        return default


def _get_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


# ============================
# ОСНОВНЫЕ ПЕРЕМЕННЫЕ
# ============================
BOT_TOKEN = _get_str("BOT_TOKEN")
DATABASE_URL = _get_str("DATABASE_URL")
BOT_USERNAME = _get_str("BOT_USERNAME")
PROVIDER_TOKEN = _get_str("PROVIDER_TOKEN")
WEBHOOK_BASE = _get_str("WEBHOOK_BASE")
WEBHOOK_PATH = _get_str("WEBHOOK_PATH")
LOG_CHAT_ID = _get_str("LOG_CHAT_ID")

ADMINS_RAW = _get_str("ADMINS")
ADMINS: list[int] = []
for _x in ADMINS_RAW.split(","):
    _x = _x.strip()
    if _x.isdigit():
        ADMINS.append(int(_x))

PORT = _get_int("PORT", 10000)

# Serverless-режим (webhook на Vercel, api/index.py): инстанс замораживается
# сразу после ответа на HTTP-запрос, поэтому фоновые asyncio-задачи
# (asyncio.create_task внутри обработчика) там не доживают до конца.
# Vercel автоматически выставляет VERCEL=1; SERVERLESS=1 — ручной флаг для
# других serverless-платформ. В этом режиме долгие операции выполняются
# синхронно прямо в обработчике, а не через create_task.
IS_SERVERLESS = _get_bool("VERCEL", False) or _get_bool("SERVERLESS", False)

# ============================
# ЭКОНОМИКА (СБАЛАНСИРОВАННАЯ x10)
# ============================

# Стартовый баланс
STARTING_BALANCE = _get_float("STARTING_BALANCE", 150.0)

# Просмотр видео
WATCH_COST = _get_float("WATCH_COST", 10.0)

# Награда за одобренную загрузку (базовая)
UPLOAD_REWARD = _get_float("UPLOAD_REWARD", 10.0)
PHOTO_UPLOAD_REWARD = _get_float("PHOTO_UPLOAD_REWARD", 10.0)
CONTENT_VIEWS_MILESTONE_THRESHOLD = _get_int("CONTENT_VIEWS_MILESTONE_THRESHOLD", 10)
VIDEO_VIEWS_MILESTONE_REWARD = _get_float("VIDEO_VIEWS_MILESTONE_REWARD", 10.0)
PHOTO_VIEWS_MILESTONE_REWARD = _get_float("PHOTO_VIEWS_MILESTONE_REWARD", 10.0)
CONTENT_QUALITY_MIN_AVG_RATING = _get_float("CONTENT_QUALITY_MIN_AVG_RATING", 4.0)
CONTENT_QUALITY_MIN_RATINGS = _get_int("CONTENT_QUALITY_MIN_RATINGS", 5)
CONTENT_QUALITY_BONUS = _get_float("CONTENT_QUALITY_BONUS", 10.0)

# Рефералы: награда выдаётся после подтверждённой активности друга,
# а не только за регистрацию — это делает систему щедрее и устойчивее к накрутке.
REFERRAL_REWARD_INVITER = _get_float("REFERRAL_REWARD_INVITER", 35.0)
REFERRAL_REWARD_NEW_USER = _get_float("REFERRAL_REWARD_NEW_USER", 20.0)
REFERRAL_MILESTONES = {
    1: {"type": "coins", "amount": 25.0, "desc": "25 монет"},
    3: {"type": "coins", "amount": 60.0, "desc": "60 монет"},
    5: {"type": "coins", "amount": 120.0, "desc": "120 монет"},
    10: {"type": "coins", "amount": 300.0, "desc": "300 монет"},
}

# Курс Stars → монеты (заградительный: 100 монет = 30 Stars)
STARS_TO_COINS_RATE = _get_float("STARS_TO_COINS_RATE", 30.0)

# Оплата переводом на карту (Т-Банк): ручная сверка админом.
# Автоматической сверки платежей нет: пользователь переводит точную сумму
# по ссылке или напрямую на номер карты и указывает Telegram ID/юзернейм,
# а админ проверяет перевод и начисляет монеты/VIP через конвертер в админке.
CARD_PAYMENT_URL = _get_str(
    "CARD_PAYMENT_URL",
    "https://www.tbank-online.com/rm/r_ZAVxbmCrOP.IZpYpwbnlB/CRDOu48229",
)
CARD_PAYMENT_NUMBER = _get_str("CARD_PAYMENT_NUMBER", "2200701234326400")
RUB_TO_COINS_RATE = _get_float("RUB_TO_COINS_RATE", 10.0)  # 1 RUB = 10 монет
VIP_PRICE_RUB = _get_float("VIP_PRICE_RUB", 150.0)        # 150 RUB = 30 дней VIP

# ── PDF-отчёты (админка) ──
# Отчёт по всем пользователям режется на батчи: один файл = один батч.
# Так выгрузка не упирается в лимит Telegram (50 МБ на документ), в таймаут
# serverless-функции (300 c) и в память контейнера даже на базе в тысячи
# пользователей. Один PDF собирается быстро, а вся выгрузка идёт частями.
REPORT_BATCH_USERS = max(25, _get_int("REPORT_BATCH_USERS", 250))
REPORT_MAX_BATCHES = max(1, _get_int("REPORT_MAX_BATCHES", 8))
REPORT_COLLECT_CONCURRENCY = max(1, min(8, _get_int("REPORT_COLLECT_CONCURRENCY", 4)))
REPORT_TIMEOUT_SECONDS = max(60, _get_int("REPORT_TIMEOUT_SECONDS", 240))
REPORT_MAX_FILE_MB = max(5, _get_int("REPORT_MAX_FILE_MB", 45))
REPORT_MAX_TEXT_CHARS = max(100, _get_int("REPORT_MAX_TEXT_CHARS", 200))

# Viewer-friendly пакеты Stars (заградительные цены ~в 9 раз дороже)
# Цены на те же пакеты монет увеличены в 3 раза относительно базового прайса.
STARTER_PACK_STARS = _get_int("STARTER_PACK_STARS", 81)
STARTER_PACK_COINS = _get_int("STARTER_PACK_COINS", 500)
# Через сколько просмотров за день показать «залипшему» юзеру оффер первого платежа
UPSELL_AFTER_VIEWS = _get_int("UPSELL_AFTER_VIEWS", 8)
# ── Удержание: онбординг-цепочка и бонус за возвращение ──
ONBOARDING_DRIP_ENABLED = _get_bool("ONBOARDING_DRIP_ENABLED", True)
COMEBACK_BONUS_AMOUNT = _get_float("COMEBACK_BONUS_AMOUNT", 100.0)
COMEBACK_INACTIVE_MIN_HOURS = _get_int("COMEBACK_INACTIVE_MIN_HOURS", 48)
COMEBACK_INACTIVE_MAX_HOURS = _get_int("COMEBACK_INACTIVE_MAX_HOURS", 96)
COMEBACK_COOLDOWN_DAYS = _get_int("COMEBACK_COOLDOWN_DAYS", 7)
# ── Контент: дневной лимит загрузок видео на автора (0 = без лимита) ──
DAILY_VIDEO_UPLOAD_LIMIT = _get_int("DAILY_VIDEO_UPLOAD_LIMIT", 100)

STARS_PACKAGES = {
    "starterpack": {"stars": STARTER_PACK_STARS, "coins": STARTER_PACK_COINS, "title": f"Старт-пак: {STARTER_PACK_COINS} монет"},
    "pack_50":  {"stars": 450, "coins": 500,  "title": "500 монет"},
    "pack_100": {"stars": 900, "coins": 1000, "title": "1 000 монет"},
    "pack_200": {"stars": 1800, "coins": 2200, "title": "2 200 монет"},
}

# Пакеты за реальные деньги (Примерно 1 Star = 2 RUB)
MONEY_PACKAGES = {
    "money_99":  {"amount": 9900,  "coins": 700,   "title": "700 монет"},
    "money_199": {"amount": 19900, "coins": 1600,   "title": "1 600 монет"},
    "money_499": {"amount": 49900, "coins": 4400,  "title": "4 400 монет"},
}

# Дефолтные пакеты магазина в рублях (перевод на карту).
# Сумма «amount» — базовая цена в рублях; при изменении курса rub_to_coins_rate
# в настройках бота суммы пересчитываются автоматически:
# amount = ceil(coins / rub_to_coins_rate), если админ не задал свою цену
# (настройка shop_rub_<key>). VIP-пакет берёт цену из vip_price_rub.
CARD_ORDER_PACKAGES = {
    "coins_10":  {"amount": 10,  "coins": 100,  "title": "100 монет"},
    "coins_50":  {"amount": 50,  "coins": 500,  "title": "500 монет"},
    "coins_100": {"amount": 100, "coins": 1000, "title": "1 000 монет"},
    "vip_150":   {"amount": 150, "coins": 0, "reward_type": "vip", "title": "VIP на 30 дней"},
    "coins_500": {"amount": 500, "coins": 5000, "title": "5 000 монет"},
}
# Совместимость со старым именем (DonationAlerts удалён).
DA_ORDER_PACKAGES = CARD_ORDER_PACKAGES

# Интервал показа офферов
OFFER_BROADCAST_INTERVAL_HOURS = _get_float("OFFER_BROADCAST_INTERVAL_HOURS", 2.5)
OFFER_UNSUBSCRIBE_GRACE_MINUTES = _get_int("OFFER_UNSUBSCRIBE_GRACE_MINUTES", 15)

DAILY_PHOTO_LIMIT = _get_int("DAILY_PHOTO_LIMIT", 10)

# Бесплатные игры
FREE_GAMES_PER_SESSION = 5
GAME_SESSION_HOURS = 6
GAME_SESSION_COST = 100.0             # монет за продление сессии

# ============================
# ЕЖЕДНЕВНЫЙ БОНУС (ПРОГРЕССИВНЫЙ)
# ============================
DAILY_BONUS_STREAK_BASE = _get_float("DAILY_BONUS_STREAK_BASE", 5.0)
DAILY_BONUS_STREAK_INCREASE = _get_float("DAILY_BONUS_STREAK_INCREASE", 1.0)
MAX_BONUS_STREAK = 30
# Дефолтный потолок — верх прогрессии в последний день серии
# (база + шаг × (N-1)): бонус растёт всю серию, а не упирается в кап
# посередине. Старый дефолт 20 закрывался уже на 16-й день при
# базе 5 / шаге 1, и серия 30 дней давала ровно те же 20 монет (баг #16).
# Админ может ограничить выдачу через `daily_bonus_cap` в настройках.
DAILY_BONUS_CAP = _get_float(
    "DAILY_BONUS_CAP",
    DAILY_BONUS_STREAK_BASE + DAILY_BONUS_STREAK_INCREASE * (MAX_BONUS_STREAK - 1),
)

# ============================
# XP И УРОВНИ
# ============================
LEVEL_XP_BASE = _get_int("LEVEL_XP_BASE", 100)
LEVEL_XP_MULTIPLIER = _get_float("LEVEL_XP_MULTIPLIER", 1.5)

XP_PER_WATCH = _get_int("XP_PER_WATCH", 15)
XP_PER_UPLOAD = _get_int("XP_PER_UPLOAD", 20)
XP_PER_RATING = _get_int("XP_PER_RATING", 2)
XP_PER_COMMENT = _get_int("XP_PER_COMMENT", 3)
XP_PER_REACTION = _get_int("XP_PER_REACTION", 1)
XP_PER_GAME = _get_int("XP_PER_GAME", 3)

# ============================
# VIP
# ============================
VIP_PRICE_STARS = _get_int("VIP_PRICE_STARS", 450)
VIP_DURATION_DAYS = _get_int("VIP_DURATION_DAYS", 30)
VIP_BONUS_MULTIPLIER = _get_float("VIP_BONUS_MULTIPLIER", 2.0) # Снижено с 3.0 для баланса
VIP_FREE_PHOTOS = True
VIP_WATCH_DISCOUNT = _get_float("VIP_WATCH_DISCOUNT", 0.5)   # скидка 50%
VIP_FREE_PROMO_PER_MONTH = 1                                  # бесплатных промокодов для VIP
VIP_FREE_PROMO_MAX_COINS = _get_int("VIP_FREE_PROMO_MAX_COINS", 200)   # макс. монет в бесплатном VIP промокоде
VIP_FREE_PROMO_MAX_USES = _get_int("VIP_FREE_PROMO_MAX_USES", 1)       # макс. использований бесплатного VIP промокода

# ============================
# ИГРЫ
# ============================
DICE_MIN_BET = _get_int("DICE_MIN_BET", 1)
DICE_MAX_BET = _get_int("DICE_MAX_BET", 50)

# ============================
# КВЕСТЫ (НА РУССКОМ)
# ============================
DAILY_QUESTS = [
    {"type": "watch", "target": 3, "reward": 10, "desc": "Посмотреть 3 видео"},
    {"type": "upload", "target": 1, "reward": 30, "desc": "Загрузить 1 видео или фото"},
    {"type": "rate", "target": 3, "reward": 6, "desc": "Оценить 3 видео"},
    {"type": "comment", "target": 2, "reward": 10, "desc": "Написать 2 комментария"},
    {"type": "react", "target": 5, "reward": 6, "desc": "Поставить 5 реакций"},
]
PREMIUM_DAILY_QUESTS = [
    {"type": "watch", "target": 10, "reward": 40, "desc": "VIP: Посмотреть 10 видео"},
    {"type": "comment", "target": 5, "reward": 30, "desc": "VIP: Написать 5 комментариев"},
]

REACTION_TYPES = ["👍", "❤", "🔥", "😁", "😢"]

# ============================
# КОММЕНТАРИИ (АНТИСПАМ)
# ============================
COMMENTS_PER_10_MIN = _get_int("COMMENTS_PER_10_MIN", 5)
COMMENT_MIN_INTERVAL_SEC = _get_int("COMMENT_MIN_INTERVAL_SEC", 15)

# ============================
# НАГРАДЫ ЗА ТОПЫ
# ============================
WEEKLY_TOP1_REWARD = _get_float("WEEKLY_TOP1_REWARD", 200.0)
WEEKLY_TOP2_REWARD = _get_float("WEEKLY_TOP2_REWARD", 100.0)
WEEKLY_TOP3_REWARD = _get_float("WEEKLY_TOP3_REWARD", 60.0)

# ============================
# ПРОДВИЖЕНИЕ
# ============================
PIN_OFFER_COST = _get_float("PIN_OFFER_COST", 1000.0)
BUMP_VIDEO_COST = _get_float("BUMP_VIDEO_COST", 300.0)

# ============================
# НИКНЕЙМ
# ============================
NICKNAME_FIRST_FREE = True
NICKNAME_CHANGE_COST = _get_float("NICKNAME_CHANGE_COST", 200.0)
NICKNAME_MIN_LENGTH = 4
NICKNAME_MAX_LENGTH = 20

# ============================
# ПРОМОКОДЫ (ЗА STARS)
# ============================
PROMOCODE_CREATION_STAR_RATE = 0.5
PROMOCODE_BULK_DISCOUNT_THRESHOLD = 10
PROMOCODE_BULK_DISCOUNT_RATE = 0.8
PROMOCODE_CREATOR_BONUS_PERCENT = 5.0
# Наценка на стоимость промокода относительно текущих цен магазина Stars.
# Защита от арбитража: промокод ВСЕГДА пересчитывается от актуальных цен
# магазина и не может выйти дешевле, чем купить те же монеты в магазине
# (floor = цена_магазина * (1 + markup)). 0.10 = промокод на 10% дороже
# магазина — перепродавать коды невыгодно.
PROMOCODE_STAR_PRICE_MARKUP = _get_float("PROMOCODE_STAR_PRICE_MARKUP", 0.10)

PROMOCODE_MAX_AMOUNT = 100000
PROMOCODE_MAX_USES = 100
PROMOCODE_MAX_HOURS = 168

# ============================
# ДИНАМИЧЕСКИЙ КУРС ПОКУПКИ МОНЕТ
# ============================
DYNAMIC_STAR_DISCOUNT_ENABLED = True
DYNAMIC_STAR_DISCOUNT_HOURS = "17-20"
DYNAMIC_STAR_DISCOUNT_MULTIPLIER = 1.5
FIRST_PURCHASE_DAILY_BONUS = 10.0

# ============================
# УМНЫЕ ПОКАЗЫ ОФФЕРОВ
# ============================
SMART_AD_MIN_INTERVAL_MINUTES = 15
SMART_AD_LOW_BALANCE_THRESHOLD = 6.0
SMART_AD_LOW_BALANCE_HINT_INTERVAL_MINUTES = 30
SMART_AD_VIDEO_CHANCE = 0.35
SMART_AD_FORCED_WATCH_SECONDS = 5

# Периодический аудит подписок по офферам
OFFER_SUBSCRIPTION_CHECK_INTERVAL_SECONDS = _get_int(
    "OFFER_SUBSCRIPTION_CHECK_INTERVAL_SECONDS",
    300,
)
OFFER_SUBSCRIPTION_CHECK_BATCH = _get_int(
    "OFFER_SUBSCRIPTION_CHECK_BATCH",
    200,
)
OFFER_DAILY_REWARD_CAP = _get_float("OFFER_DAILY_REWARD_CAP", 80.0)

# Флаги финальной эксплуатации
ENABLE_SUBSCRIPTION_AUDIT = _get_bool("ENABLE_SUBSCRIPTION_AUDIT", True)
ENABLE_PROMOCODES = _get_bool("ENABLE_PROMOCODES", True)
ENABLE_ADMIN_BROADCAST = _get_bool("ENABLE_ADMIN_BROADCAST", True)

# Антиспам / рейтлимиты
OFFER_ACTION_COOLDOWN_SECONDS = _get_int("OFFER_ACTION_COOLDOWN_SECONDS", 3)
PROMO_ACTIVATE_COOLDOWN_SECONDS = _get_int("PROMO_ACTIVATE_COOLDOWN_SECONDS", 10)
GUESS_JACKPOT_CHANCE = _get_float("GUESS_JACKPOT_CHANCE", 0.01)
GUESS_JACKPOT_MULTIPLIER = _get_int("GUESS_JACKPOT_MULTIPLIER", 20)

# Секслото
# Расписание фиксируем в коде: каждый день в 20:00 по МСК.
# Длительность розыгрыша = LOTTERY_NUMBERS_PER_TICKET * LOTTERY_SECONDS_PER_BALL.
ENABLE_LOTTERY = _get_bool("ENABLE_LOTTERY", True)
LOTTERY_TICKET_PRICE = _get_float("LOTTERY_TICKET_PRICE", 30.0)
LOTTERY_NUMBERS_POOL = _get_int("LOTTERY_NUMBERS_POOL", 36)
LOTTERY_NUMBERS_PER_TICKET = _get_int("LOTTERY_NUMBERS_PER_TICKET", 6)
LOTTERY_MATCH2_REWARD = _get_float("LOTTERY_MATCH2_REWARD", 10.0)
LOTTERY_MATCH3_REWARD = _get_float("LOTTERY_MATCH3_REWARD", 20.0)
# Потолок одной ставки на чёт/нечет в Mini App (UI ставит 10 монет; API без лимита
# позволял бы ставить сколько угодно при нулевой комиссии дома).
LOTTERY_BET_MAX_AMOUNT = max(1.0, _get_float("LOTTERY_BET_MAX_AMOUNT", 100.0))
LOTTERY_WEEKLY_LEADERBOARD_REWARDS = {
    1: _get_float("LOTTERY_WEEKLY_LEADERBOARD_REWARD_1", 100.0),
    2: _get_float("LOTTERY_WEEKLY_LEADERBOARD_REWARD_2", 50.0),
    3: _get_float("LOTTERY_WEEKLY_LEADERBOARD_REWARD_3", 20.0),
}
LOTTERY_DRAW_HOUR_MSK = _get_int("LOTTERY_DRAW_HOUR_MSK", 20)
LOTTERY_SECONDS_PER_BALL = _get_int("LOTTERY_SECONDS_PER_BALL", 15)
LOTTERY_DRAW_SECRET = _get_str("LOTTERY_DRAW_SECRET", "")

# ============================
# КОСМИЧЕСКАЯ АРКАДА (риск-игра с множителем, a-la Galaga)
# ============================
ENABLE_ARCADE = _get_bool("ENABLE_ARCADE", True)
ARCADE_MIN_BET = _get_float("ARCADE_MIN_BET", 10.0)
ARCADE_MAX_BET = _get_float("ARCADE_MAX_BET", 250.0)
# Максимальный множитель ставки; при достижении выигрыш забирается автоматически.
ARCADE_MAX_MULTIPLIER = _get_float("ARCADE_MAX_MULTIPLIER", 50.0)
# Дневной кап ЧИСТОЙ прибыли игрока в аркаде (защита экономики: «чтобы не сильно богатели»).
ARCADE_DAILY_PROFIT_CAP = _get_float("ARCADE_DAILY_PROFIT_CAP", 500.0)
# Через сколько минут «зависший» забег считается протухшим и ставка возвращается.
ARCADE_RUN_TTL_MINUTES = _get_int("ARCADE_RUN_TTL_MINUTES", 30)
# --- Математика волн (жёстко в коде, см. app/arcade.py) ---
# Шанс уничтожить волну: 0.72 для первой, -4.5 п.п. за волну, пол 0.30.
# Шаг множителя: x1.35 за первую волну, +0.05 за каждую следующую, потолок x1.80.
# Итог: ранние волны около-безубыточны (весело), поздние — с растущим преимуществом бота.

# ============================
# ЛУТБОКСЫ
# ============================
ENABLE_LOOTBOXES = _get_bool("ENABLE_LOOTBOXES", True)
LOOTBOX_COIN_PRICE = _get_float("LOOTBOX_COIN_PRICE", 100.0)
LOOTBOX_STAR_PRICE = _get_int("LOOTBOX_STAR_PRICE", 45)

# ============================
# АВТО-МОДЕРАЦИЯ
# ============================
ENABLE_AUTO_MODERATION = _get_bool("ENABLE_AUTO_MODERATION", True)

# Админы покупают всё бесплатно (для тестирования / эксплуатации)
ENABLE_ADMIN_FREE = _get_bool("ENABLE_ADMIN_FREE", False)

# ============================
# ЕЖЕНЕДЕЛЬНАЯ ХАЛЯВА (СЕКРЕТНОЕ СЛОВО)
# ============================
# День недели (0 - Понедельник, 1 - Вторник ... 6 - Воскресенье)
WEEKLY_PROMO_DAY = _get_int("WEEKLY_PROMO_DAY", 4) # Пятница
WEEKLY_PROMO_HOUR = _get_int("WEEKLY_PROMO_HOUR", 18)
WEEKLY_PROMO_AMOUNT = _get_float("WEEKLY_PROMO_AMOUNT", 100.0)
WEEKLY_PROMO_USES = _get_int("WEEKLY_PROMO_USES", 999999)


# ============================
# АВТО-РОТАЦИЯ ПРОМО-РАССЫЛОК (дефолтные шаблоны)
# ============================
# Эти шаблоны засеваются в таблицу promo_messages один раз (маркер
# promo_messages_seeded_v1 в bot_settings). Дальше они живут в БД: админ
# может править/удалять их и добавлять свои — см. «📣 Промо-рассылки».
DEFAULT_PROMO_MESSAGES = [
    {
        "title": "Секслото",
        "text": '🎰 <b>Секслото — розыгрыш монет</b>\n\nНовый раунд уже открыт! Купи билет за монеты и следи за розыгрышем в прямом эфире. Размер призового фонда зависит от количества купленных билетов. 🎡\n\n👉 Зайди в меню <b>🎰 Секслото</b>'
    },
    {
        "title": "Промокоды",
        "text": '🎟 <b>Создавай свои промокоды за Stars!</b>\n\nХочешь порадовать подписчиков своего канала или друзей? Создай свой уникальный промокод на любую сумму монет и подари его им! 🎁\n\n👉 Перейди в меню <b>🎟 Промокоды ➔ 🎟 Создать промокод</b>'
    },
    {
        "title": "VIP-подписка",
        "text": '👑 <b>Получи статус VIP-пользователя!</b>\n\nVIP даёт множитель начисления монет ×2, скидку на просмотр видео, просмотр фото без дневного лимита и дополнительные бонусы в экономике. ⭐\n\n👉 Открой <b>🛍 Магазин</b> в главном меню!'
    },
    {
        "title": "Новый контент",
        "text": '🎬 <b>Новый контент уже в ленте!</b>\n\nНаши пользователи загрузили кучу свежего и интересного контента. Скорее заходи в ленту, смотри, оценивай и оставляй комментарии! 💬\n\n👉 Нажми кнопку <b>🎬 Смотреть</b> в меню!'
    },
    {
        "title": "Заработок на контенте",
        "text": '📤 <b>Зарабатывай на своем контенте!</b>\n\nЗагрузи видео или фото прямо сейчас! Пользователи будут смотреть и оценивать твой контент, а ты получишь награду по текущим настройкам бота. 🚀\n\n👉 Нажми кнопку <b>📤 Загрузить</b>!'
    },
    {
        "title": "Рефералы",
        "text": '👥 <b>Позови друзей и забери бонусы!</b>\n\nСкопируй свою реферальную ссылку и отправь друзьям. За каждого приглашенного ты получишь бонус в монетах! Растем вместе! 🤝\n\n👉 Перейди в раздел <b>👥 Рефералы</b>!'
    },
    {
        "title": "Обратная связь",
        "text": '🐞 <b>Нашёл баг или есть идея?</b>\n\nМы постоянно улучшаем бота и ценим любое твое мнение. Напиши нам о любой ошибке или предложи крутую функцию в разделе поддержки!\n\n👉 Кнопка <b>💬 Обратная связь</b>!'
    },
    {
        "title": "Еженедельная халява",
        "text": '🎁 <b>Забери еженедельную халяву!</b>\n\nРаз в неделю бот рассылает секретный промокод на бесплатные монеты. Активируй его и забери награду! 🎟\n\n👉 Раздел <b>🎟 Промокоды ➔ Активировать промокод</b>!'
    },
    {
        "title": "Уровень",
        "text": '📈 <b>Прокачай свой уровень в системе!</b>\n\nЗа каждую активность (просмотры, загрузки, комменты) ты получаешь XP. Повышение уровня открывает доступ к элитным никам и бонусам! 📊\n\n👉 Посмотри свой ранг в меню <b>📊 Уровень</b>!'
    },
    {
        "title": "Топы игроков",
        "text": '🏆 <b>Топы игроков</b>\n\nСравни результаты с другими пользователями: в разделе доступны рейтинги загрузчиков, зрителей, XP и текущего баланса. 🥇\n\n👉 Посмотри лидеров в меню <b>🏆 Топы</b>!'
    },
    {
        "title": "Комментарии",
        "text": '💬 <b>Общайся и обсуждай контент!</b>\n\nПод каждым одобренным видео есть раздел комментариев. Делись своим мнением с другими пользователями и ставьте яркие реакции! 🔥\n\n👉 Зайди в меню <b>🎬 Смотреть</b>!'
    },
    {
        "title": "Реакции",
        "text": '🔥 <b>Поставь реакцию на любимые ролики!</b>\n\nПоделись эмоциями: поставь огонёк, сердечко или лайк под понравившимся контентом! Это помогает авторам расти. ❤️\n\n👉 Раздел <b>🎬 Смотреть</b>!'
    },
    {
        "title": "Стили профиля",
        "text": '💎 <b>Оформи профиль элитными символами!</b>\n\nУ нас доступно 168 премиум-стилей никнеймов на базе рун, алхимии и дзен-символов. Сделай свой профиль самым красивым и узнаваемым! ✨\n\n👉 Посмотри стили в меню <b>👤 Профиль</b>!'
    },
    {
        "title": "Секслото Live",
        "text": '🎡 <b>Следи за барабаном Секслото!</b>\n\nНе пропусти розыгрыш в прямом эфире! Следи за выпадением бочонков прямо через встроенный Mini App. 🔴\n\n👉 Раздел <b>🎰 Секслото ➔ 🔴 Открыть Live</b>!'
    },
    {
        "title": "Пополнение баланса",
        "text": '🛍 <b>Магазин</b>\n\nПополняй баланс, оформляй VIP и выбирай стили профиля в одном разделе. ⚡\n\n👉 Нажми кнопку <b>🛍 Магазин</b>!'
    },
    {
        "title": "Отзыв",
        "text": 'Нам очень важно ваше мнение о нашем боте 🤖. Потому очень просим каждого увидевшего потратить 1 минутку вашего времени ⏰ и написать отзыв 📝, используя соответствующую функцию бота.\n\nСпасибо, что вы с нами 🙏😊'
    },
]
