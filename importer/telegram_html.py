"""Разбор HTML-экспорта личного чата из Telegram Desktop (messages.html, messages2.html, ...).

Принимает один .html, несколько .html или .zip-архив с ними.
"""
import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from config import TIMEZONE

DATE_RE = re.compile(
    r"(\d{2})\.(\d{2})\.(\d{4}) (\d{2}):(\d{2}):(\d{2})(?: UTC([+-])(\d{2}):(\d{2}))?"
)
MAX_ARCHIVE_BYTES = 200 * 1024 * 1024


class ImportError_(ValueError):
    """Ошибка разбора экспорта (понятное сообщение для пользователя)."""


@dataclass
class ParsedChat:
    title: str
    senders: list[str]
    messages: list[dict] = field(default_factory=list)  # {sender, content, sent_at}
    owner_name: str | None = None
    contact_name: str | None = None

    @property
    def needs_owner_choice(self) -> bool:
        return self.owner_name is None


def _natural_key(name: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def collect_html_files(filename: str, data: bytes) -> list[tuple[str, str]]:
    """Возвращает [(имя, html-текст)] из .html или .zip."""
    lower = filename.lower()
    out: list[tuple[str, str]] = []
    if lower.endswith(".zip"):
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise ImportError_("Не удалось открыть zip-архив.")
        total = 0
        for info in zf.infolist():
            base = info.filename.rsplit("/", 1)[-1]
            if info.is_dir() or not re.fullmatch(r"messages\d*\.html", base, re.IGNORECASE):
                continue
            total += info.file_size
            if total > MAX_ARCHIVE_BYTES:
                raise ImportError_("Архив слишком большой.")
            out.append((info.filename, zf.read(info).decode("utf-8", errors="replace")))
        if not out:
            raise ImportError_("В архиве нет файлов messages*.html.")
    elif lower.endswith((".html", ".htm")):
        out.append((filename, data.decode("utf-8", errors="replace")))
    else:
        raise ImportError_("Нужен .html файл экспорта или .zip с messages*.html.")
    out.sort(key=lambda item: _natural_key(item[0].rsplit("/", 1)[-1]))
    return out


MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6, "july": 7,
    "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6, "июля": 7,
    "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}
NAMED_RE = re.compile(
    r"(\d{1,2}) ([^\W\d_]+),? (\d{4}),? (\d{2}):(\d{2}):(\d{2})(?: UTC([+-])(\d{2}):(\d{2}))?"
)
ISO_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.\d+)?(?:Z|([+-])(\d{2}):?(\d{2}))?")


def parse_date(raw: str, default_tz: ZoneInfo | None = None) -> datetime | None:
    raw = raw or ""
    m = DATE_RE.search(raw)
    if m:
        day, month, year, hh, mm, ss, sign, tzh, tzm = m.groups()
    else:
        m = NAMED_RE.search(raw)
        if m and m.group(2).lower() in MONTHS:
            day, mon, year, hh, mm, ss, sign, tzh, tzm = m.groups()
            month = MONTHS[mon.lower()]
        else:
            m = ISO_RE.search(raw)
            if not m:
                return None
            year, month, day, hh, mm, ss, sign, tzh, tzm = m.groups()
    if sign:
        offset = timedelta(hours=int(tzh), minutes=int(tzm))
        tz = timezone(offset if sign == "+" else -offset)
    else:
        tz = default_tz or ZoneInfo(TIMEZONE)
    try:
        dt = datetime(int(year), int(month), int(day), int(hh), int(mm), int(ss), tzinfo=tz)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc)


def _text_of(el) -> str:
    for br in el.find_all("br"):
        br.replace_with("\n")
    return re.sub(r"[ \t]+\n", "\n", el.get_text()).strip()


def _media_label(media) -> str:
    blob = " ".join(
        [" ".join(media.get("class", []))]
        + [" ".join(t.get("class", [])) for t in media.find_all(True)]
    ).lower()
    title_el = media.find(class_="title")
    title = title_el.get_text(" ").lower() if title_el else ""
    probe = blob + " " + title
    rules = (
        (("voice", "голосов"), "[голосовое сообщение]"),
        (("video_message", "round", "видеосообщ", "video message"), "[видеокружок]"),
        (("sticker", "стикер"), "[стикер]"),
        (("animation", "gif"), "[гифка]"),
        (("photo", "фото"), "[фото]"),
        (("video", "видео"), "[видео]"),
        (("audio", "аудио"), "[аудио]"),
        (("call", "звонок"), "[звонок]"),
        (("poll", "опрос"), "[опрос]"),
        (("location", "геопозиц"), "[геопозиция]"),
        (("contact", "контакт"), "[контакт]"),
    )
    for keys, label in rules:
        if any(k in probe for k in keys):
            return label
    return "[вложение]"


def _clean_sender(el) -> str:
    for span in el.find_all("span"):
        span.decompose()
    return " ".join(el.get_text().split())


def parse_html_documents(docs: list[tuple[str, str]]) -> ParsedChat:
    title = ""
    messages: list[dict] = []
    last_sender: str | None = None
    diag = {"msg_divs": 0, "no_date": 0, "no_sender": 0, "no_content": 0, "service": 0, "sample_date": ""}
    for _, html in docs:
        soup = BeautifulSoup(html, "html.parser")
        if not title:
            t = (
                soup.select_one(".page_header .name.bold")
                or soup.select_one(".page_header .text.bold")
                or soup.select_one(".page_header .bold")
                or soup.select_one(".page_header .text")
            )
            if t:
                title = " ".join(t.get_text().split())
        for div in soup.select("div.message"):
            classes = div.get("class", [])
            if "service" in classes:
                diag["service"] += 1
                continue
            diag["msg_divs"] += 1
            body = div.find("div", class_="body", recursive=False)
            if body is None:
                continue
            name_el = body.find("div", class_="from_name", recursive=False)
            if name_el is not None:
                last_sender = _clean_sender(name_el)
            sender = last_sender
            date_el = body.find("div", class_="date")
            sent_at = parse_date(date_el.get("title", "")) if date_el else None
            if date_el is not None and not diag["sample_date"]:
                diag["sample_date"] = (date_el.get("title") or date_el.get_text())[:40]
            if sent_at is None:
                diag["no_date"] += 1
                continue
            if not sender:
                diag["no_sender"] += 1
                continue

            parts: list[str] = []
            fwd = body.find("div", class_="forwarded")
            media = body.find("div", class_="media_wrap") or body.find("a", class_="photo_wrap")
            if media is not None and (fwd is None or media.find_parent(class_="forwarded") is None):
                parts.append(_media_label(media))
            elif fwd is not None:
                fm = fwd.find("div", class_="media_wrap") or fwd.find("a", class_="photo_wrap")
                if fm is not None:
                    parts.append(_media_label(fm))
            text_holder = fwd if fwd is not None else body
            text_el = text_holder.find("div", class_="text", recursive=False)
            if text_el is not None:
                text = _text_of(text_el)
                if text:
                    parts.append(("[пересланное] " if fwd is not None else "") + text)
            elif fwd is not None and not parts:
                parts.append("[пересланное сообщение]")
            content = "\n".join(parts).strip()
            if content:
                messages.append({"sender": sender, "content": content, "sent_at": sent_at})
            else:
                diag["no_content"] += 1

    if not messages:
        total = sum(len(h) for _, h in docs)
        raise ImportError_(
            "Не нашла сообщений в экспорте. Это должен быть messages.html из Telegram Desktop "
            "(Экспорт истории чата → формат HTML), а не export_results.html.\n"
            f"Диагностика: файлов {len(docs)}, размер {total // 1024} КБ, блоков сообщений {diag['msg_divs']}, "
            f"служебных {diag['service']}, без даты {diag['no_date']}, без отправителя {diag['no_sender']}, "
            f"пустых {diag['no_content']}, пример даты: «{diag['sample_date'] or '—'}»."
        )
    senders: list[str] = []
    for m in messages:
        if m["sender"] not in senders:
            senders.append(m["sender"])
    if len(senders) > 2:
        raise ImportError_(
            "В экспорте больше двух участников — это похоже на группу. Нужен личный чат."
        )
    chat = ParsedChat(title=title, senders=senders, messages=messages)
    _detect_roles(chat)
    return chat


def _detect_roles(chat: ParsedChat, owner_hint: str | None = None):
    """Собеседник — тот, чьё имя в заголовке чата; ты — второй участник."""
    senders = chat.senders
    if owner_hint:
        hint = owner_hint.casefold().strip()
        match = [s for s in senders if s.casefold() == hint]
        if match:
            set_owner(chat, match[0])
            return
    if len(senders) == 1:
        # Переписка, где писал только один человек: определить роли нельзя без подсказки.
        if chat.title and senders[0].casefold() == chat.title.casefold():
            chat.contact_name = senders[0]
            chat.owner_name = "Я"
        return
    title = chat.title.casefold()
    contact = [s for s in senders if s.casefold() == title]
    if len(contact) == 1:
        chat.contact_name = contact[0]
        chat.owner_name = next(s for s in senders if s != contact[0])


def set_owner(chat: ParsedChat, owner_name: str):
    chat.owner_name = owner_name
    others = [s for s in chat.senders if s != owner_name]
    chat.contact_name = others[0] if others else (chat.title or "Контакт")


def parse_export(filename: str, data: bytes, owner_hint: str | None = None) -> ParsedChat:
    chat = parse_html_documents(collect_html_files(filename, data))
    if owner_hint:
        _detect_roles(chat, owner_hint)
    return chat


def to_db_items(chat: ParsedChat) -> list[dict]:
    if chat.owner_name is None:
        raise ImportError_("Не определено, кто из участников — ты.")
    return [
        {
            "role": "me" if m["sender"] == chat.owner_name else "contact",
            "content": m["content"],
            "sent_at": m["sent_at"],
        }
        for m in chat.messages
    ]
