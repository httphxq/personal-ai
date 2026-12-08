import time
from google import genai

from config import GEMINI_API_KEY, GEMINI_MODEL
from ai.personality import PERSONALITY_PROMPT
from memory.context import get_context
from memory.database import save_draft
from security.filters import classify_message

client = genai.Client(api_key=GEMINI_API_KEY)


def generate_reply(message: str, context: str) -> str:
    prompt = f"""
{PERSONALITY_PROMPT}

Контекст:
{context}

Новое входящее сообщение:
{message}

Подготовь один черновик ответа. Не отправляй его и не утверждай, что он отправлен.
"""
    last_error = None
    for attempt in range(3):
        try:
            response = client.models.generate_content(
                model=GEMINI_MODEL,
                contents=prompt,
            )
            if not response.text:
                raise RuntimeError("Модель вернула пустой ответ")
            return response.text.strip()
        except Exception as exc:
            last_error = exc
            message_text = str(exc).lower()
            transient = any(
                marker in message_text
                for marker in ("503", "429", "unavailable", "resource_exhausted", "500", "502")
            )
            if not transient or attempt == 2:
                break
            time.sleep(2 ** attempt)
    raise RuntimeError(f"Ошибка генерации после повторных попыток: {last_error}")


def process_message(chat_id: str, message: str) -> dict:
    category = classify_message(message)
    if category != "normal":
        return {
            "status": "needs_review",
            "category": category,
            "reason": "Тема требует личного решения пользователя. Автоматический черновик не создан."
        }

    context = get_context(chat_id)
    draft = generate_reply(message, context)
    draft_id = save_draft(chat_id, message, draft)
    return {"status": "draft_ready", "draft_id": draft_id, "draft": draft}
