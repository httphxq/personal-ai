import os
import sys
from pathlib import Path

# Тесты не ходят в сеть: ключи фиктивные.
os.environ.setdefault("GEMINI_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "111")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123:test")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
