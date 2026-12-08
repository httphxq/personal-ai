"""Человеческий ритм: пауза «прочитала», длительность «печатает…», разбивка на сообщения."""
import random

import config

SPLIT_MARK = "\n"


def read_delay(stats: dict | None, rng: random.Random | None = None) -> float:
    """Пауза до начала набора. Если есть реальная скорость ответов — берём её (обрезав), иначе минимум."""
    rng = rng or random
    lo, hi = config.REPLY_DELAY_MIN, max(config.REPLY_DELAY_MIN, config.REPLY_DELAY_MAX)
    base = None
    delay = (stats or {}).get("reply_delay_seconds")
    if delay and delay.get("median"):
        base = float(delay["median"])
    if base is None:
        return rng.uniform(lo, min(hi, lo + 12))
    # Реальные паузы бывают минутами/часами — сжимаем до приемлемого окна, сохраняя «характер».
    squeezed = min(hi, max(lo, base ** 0.5 * 2))
    return max(lo, min(hi, squeezed * rng.uniform(0.6, 1.4)))


def typing_duration(text: str, rng: random.Random | None = None) -> float:
    rng = rng or random
    cps = max(1.0, config.TYPING_CPS)
    seconds = len(text) / cps * rng.uniform(0.8, 1.3) + rng.uniform(0.6, 1.6)
    return max(1.2, min(config.TYPING_MAX_SECONDS, seconds))


def between_parts_pause(rng: random.Random | None = None) -> float:
    rng = rng or random
    return rng.uniform(0.4, 1.4)


def clean_parts(parts: list[str], max_parts: int = 4, max_len: int = 1200) -> list[str]:
    out = []
    for p in parts:
        p = str(p).strip()
        if not p:
            continue
        out.append(p[:max_len])
    return out[:max_parts]
