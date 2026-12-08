import os
from dotenv import load_dotenv

load_dotenv()


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)).strip())
    except ValueError:
        return default


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)).strip())
    except ValueError:
        return default


GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ADMIN_TELEGRAM_ID = os.getenv("ADMIN_TELEGRAM_ID", "").strip()
APP_SECRET = os.getenv("APP_SECRET", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()

# --- Автоответчик (Telegram Business) ---
# Часовой пояс для времени суток в промпте и для импорта дат без смещения.
TIMEZONE = os.getenv("TIMEZONE", "Europe/Moscow").strip()

# Сколько ждать после последнего входящего, прежде чем отвечать (пачка сообщений подряд).
DEBOUNCE_SECONDS = _float("DEBOUNCE_SECONDS", 6.0)
# Пауза «прочитал и думаю» до начала набора. Берётся из твоей реальной скорости ответа
# в импортированной переписке и обрезается этими границами.
REPLY_DELAY_MIN = _float("REPLY_DELAY_MIN", 4.0)
REPLY_DELAY_MAX = _float("REPLY_DELAY_MAX", 45.0)
# Скорость «печати» (символов в секунду) и потолок длительности «печатает…» на одно сообщение.
TYPING_CPS = _float("TYPING_CPS", 6.0)
TYPING_MAX_SECONDS = _float("TYPING_MAX_SECONDS", 20.0)
# После твоего собственного сообщения в чате бот молчит столько минут (0 — выключено).
OWNER_TAKEOVER_MINUTES = _int("OWNER_TAKEOVER_MINUTES", 20)
# Предохранитель от зацикливания: максимум автоответов одному контакту за час.
# Это значение по умолчанию; для каждого чата его можно задать отдельно в боте (карточка контакта).
MAX_AUTO_REPLIES_PER_HOUR = _int("MAX_AUTO_REPLIES_PER_HOUR", 20)
# Сколько последних сообщений хранится по каждому контакту. Всё, что старше, удаляется,
# но перед этим из него вытаскиваются важные факты (они хранятся отдельно). 0 — не удалять.
MAX_STORED_MESSAGES = _int("MAX_STORED_MESSAGES", 300)
# Голосовые и кружки: расшифровка через Gemini, пауза «прослушивания» и ограничения.
VOICE_MAX_SECONDS = _int("VOICE_MAX_SECONDS", 600)  # длиннее — не расшифровываем, передаём тебе
VOICE_LISTEN_MAX_SECONDS = _int("VOICE_LISTEN_MAX_SECONDS", 1200)  # потолок паузы «слушала»
VOICE_LISTEN_JITTER = _float("VOICE_LISTEN_JITTER", 6.0)  # + случайные 0..N сек сверху
# Сколько последних сообщений идёт в контекст и сколько примеров твоих ответов подмешивается.
CONTEXT_MESSAGES = max(20, _int("CONTEXT_MESSAGES", 30))  # не меньше 20
EXAMPLES_COUNT = _int("EXAMPLES_COUNT", 8)

if not GEMINI_API_KEY:
    raise RuntimeError("Укажи GEMINI_API_KEY в .env")
