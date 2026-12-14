"""
Qarz eslatmalari — Telethon (user session) orqali Telegramga yuborish.

Raqam bo‘yicha topiladi, kontakt saqlanadi va xabar shu chatga yoziladi.
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import html
import json
import logging
import random
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable

from asgiref.sync import sync_to_async
from django.conf import settings
from django.utils import timezone

from . import devsms
from .models import ClientDebtor, DebtSmsTemplate

logger = logging.getLogger(__name__)

KIND_SOON = "soon"
KIND_DUE_TODAY = "due_today"
KIND_OVERDUE = "overdue"
KIND_BALANCE = "balance"

MSG_DUE_TODAY = (
    "Assalomu alaykum! Hurmatli mijoz, {shop}dagi {amount} so‘mlik qarzingizni "
    "bugun, {date} kuni qaytarish muddati belgilangan. Iltimos, qarzingizni "
    "o‘z vaqtida to‘lashni unutmang."
)

MSG_SOON = (
    "Eslatma! Hurmatli mijoz, {shop}dagi {amount} so‘mlik qarzingizni qaytarish "
    "muddati {date} kuni. To‘lovni o‘z vaqtida amalga oshirishingizni so‘raymiz."
)

MSG_OVERDUE = (
    "Hurmatli mijoz! Sizning {shop}dagi {amount} so‘mlik qarzingizni to‘lash "
    "muddati {date} kuni tugagan. Hozirda to‘lov {days} kun kechikkan. "
    "Iltimos, qarzingizni imkon qadar tezroq to‘lashingizni so‘raymiz."
)

PLACEHOLDER_NAMES = {"tezpos", "qarz", "mijoz", "tp"}

# Telegram: resolvePhone — FloodWait bo‘lmasin (sekinroq)
RESOLVE_PAUSE_SEC = 35.0  # FloodWait bo‘lmasin — sekin, lekin oxirigacha
SEND_PAUSE_SEC = 2.0
SEND_PAUSE_MIN = 1.5
SEND_PAUSE_MAX = 3.0
IMPORT_CHUNK = 10  # resolve/pending uchun xavfsiz paket (50 flood beradi)
SEND_IMPORT_CHUNK = 20  # yuborishdagi ImportContacts
MAX_PER_DAY = 150  # kunlik DM limiti
PENDING_RESOLVE_LIMIT = 200  # Tekshirilmoqda hech kim navbatdan tushib qolmasin
IMPORT_RETRY_WAIT_SEC = 5.0
IMPORT_BETWEEN_SEC = 8.0  # batchlar orasi
IMPORT_FAIL_STREAK_MAX = 3  # throttle bo‘lsa ResolvePhone / keyingi tsikl
# «Tekshirilmoqda» qotib qolmasin: shuncha marta bo‘sh import → Telegram yo‘q
STUCK_EMPTY_AS_NO_TG = True

_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

# Global FloodWait — qayta-qayta ResolvePhone urilmasin (fayl orqali restartga chidamli)
_flood_until_ts: float = 0.0
_FLOOD_MARK = "/tmp/tezpos-tg-flood-until"
_PEER_FLOOD_MARK = "/tmp/tezpos-tg-peer-flood"
_tg_peer_flood_stop = False


def _load_flood_mark() -> None:
    global _flood_until_ts
    try:
        raw = open(_FLOOD_MARK, encoding="utf-8").read().strip()
        ts = float(raw or 0)
        if ts > _flood_until_ts:
            _flood_until_ts = ts
    except Exception:
        pass


def _note_flood(seconds: float = 30) -> None:
    global _flood_until_ts
    import time as _t

    # Telegram ba’zan 1–2 soat FloodWait beradi — to‘liq kutamiz
    wait = max(5.0, min(float(seconds or 30), 7200.0))
    until = _t.time() + wait
    _flood_until_ts = max(_flood_until_ts, until)
    try:
        open(_FLOOD_MARK, "w", encoding="utf-8").write(str(int(_flood_until_ts)))
    except Exception:
        pass
    print(f"telegram flood cooldown {wait:.0f}s", flush=True)


def _flood_remaining() -> float:
    import time as _t

    _load_flood_mark()
    return max(0.0, _flood_until_ts - _t.time())


def _under_flood() -> bool:
    return _flood_remaining() > 0.5


def _utf16_len(s: str) -> int:
    return len((s or "").encode("utf-16-le")) // 2


def _clean_http_url(raw: str) -> str:
    url = (raw or "").rstrip(".,);]")
    return "".join(ch for ch in url if ord(ch) < 128)


def prepare_telegram_dm(text: str) -> tuple[str, list]:
    """
    Userbot HTML <a> ni ko‘k qilmaydi. Chek URL ni alohida qatorda qoldiramiz
    va MessageEntityUrl qo‘yamiz — Telegram o‘zi bosiladigan qiladi.
    """
    from telethon.tl.types import MessageEntityBold, MessageEntityUrl

    raw = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    raw = raw.replace("\u200b", "").replace("\u200c", "").replace("\ufeff", "")
    url = ""
    m = _URL_RE.search(raw)
    if m:
        url = _clean_http_url(m.group(0))
        before = raw[: m.start()]
        after = raw[m.end() :]
        before = re.sub(r"(?im)^Chek\s*:\s*$", "Chek:", before)
        before = re.sub(r"(?im)Chek\s*:\s*$", "Chek:", before)
        raw = (before.rstrip() + "\n\n" + url + after).strip() + "\n"

    entities: list = []
    first = raw.split("\n", 1)[0]
    if first.strip():
        entities.append(MessageEntityBold(offset=0, length=_utf16_len(first)))
    if url and url in raw:
        off = _utf16_len(raw[: raw.rfind(url)])
        entities.append(MessageEntityUrl(offset=off, length=_utf16_len(url)))
    return raw, entities


def format_text_for_telegram(text: str) -> str:
    body, _ents = prepare_telegram_dm(text)
    return body


def _fmt_amount(value) -> str:
    try:
        n = Decimal(str(value or 0))
    except (InvalidOperation, TypeError, ValueError):
        n = Decimal("0")
    return f"{abs(n):,.0f}".replace(",", " ")


def _shop_short(shop_key: str) -> str:
    tpl = DebtSmsTemplate.objects.filter(shop_key=shop_key).first()
    label = (tpl.shop_label if tpl else "") or ""
    label = label.strip() or "Kulol Optom"
    if " - " in label:
        return label.split(" - ", 1)[0].strip() or "Kulol Optom"
    if "-" in label[1:]:
        return label.split("-", 1)[0].strip() or "Kulol Optom"
    return label


def _shop_template_label(shop_key: str) -> str:
    tpl = DebtSmsTemplate.objects.filter(shop_key=shop_key).first()
    label = ((tpl.shop_label if tpl else "") or "").strip()
    if is_usmon_family(shop_key) and label.lower() in {
        "",
        "tezpos",
        "product",
        "produkt",
        "продукт",
        "import",
        "usmon",
    }:
        return "Import Product"
    return label or "Kulol Optom"


def build_reminder_text(
    *,
    kind: str,
    shop: str,
    amount,
    due: date | None,
    overdue_days: int = 0,
) -> str:
    head = (shop or "Kulol Optom").strip() or "Kulol Optom"
    money = _fmt_amount(amount)
    date_s = due.strftime("%d.%m.%Y") if due else ""
    if kind == KIND_DUE_TODAY and due:
        body = MSG_DUE_TODAY.format(shop=head, amount=money, date=date_s)
    elif kind == KIND_SOON and due:
        body = MSG_SOON.format(shop=head, amount=money, date=date_s)
    elif kind == KIND_OVERDUE and due:
        body = MSG_OVERDUE.format(
            shop=head,
            amount=money,
            date=date_s,
            days=max(1, int(overdue_days or 0)),
        )
    else:
        body = (
            f"{head}\n\nQarz: {money} so'm\n\nQoldiq: {money} so'm"
            + (f"\n\nQaytarish: {date_s}" if date_s else "")
        )
    return body


def parse_remind_weekdays(raw) -> set[int]:
    """'0,1,2,3,4,5,6' → {0..6}. Bo‘sh yoki yaroqsiz → barcha kunlar."""
    text = str(raw if raw is not None else "").strip()
    if not text:
        return set(range(7))
    out: set[int] = set()
    for part in text.replace(" ", "").split(","):
        if not part:
            continue
        try:
            d = int(part)
        except (TypeError, ValueError):
            continue
        if 0 <= d <= 6:
            out.add(d)
    return out or set(range(7))


def reminder_settings_for_shop(shop_key: str) -> dict[str, Any]:
    shop = (shop_key or "").strip().lower()
    row = DebtSmsTemplate.objects.filter(shop_key=shop).first() if shop else None
    weekdays = parse_remind_weekdays(
        getattr(row, "remind_weekdays", None) if row else "0,1,2,3,4,5,6"
    )
    overdue = 1
    if row is not None:
        try:
            overdue = max(0, int(row.remind_overdue_days))
        except (TypeError, ValueError):
            overdue = 1
    return {
        "weekdays": weekdays,
        "overdue_days": overdue,
        "remind_soon": True if row is None else bool(row.remind_soon),
        "remind_due_today": True if row is None else bool(row.remind_due_today),
    }


def reminder_kind_for(
    due: date | None,
    today: date | None = None,
    *,
    overdue_days: int = 1,
    remind_soon: bool = True,
    remind_due_today: bool = True,
) -> str | None:
    if not due:
        return None
    today = today or timezone.localdate()
    delta = (due - today).days
    if delta == 1 and remind_soon:
        return KIND_SOON
    if delta == 0 and remind_due_today:
        return KIND_DUE_TODAY
    if delta < 0:
        late = -delta
        need = max(0, int(overdue_days or 0))
        if need <= 0 or late >= need:
            return KIND_OVERDUE
    return None


SHARED_TELETHON_SHOPS = frozenset({"kuloloptom", "kuloloptom-2"})


USMON_FAMILY_KEYS = frozenset({"usmon", "import", "importproduct", "importoptom"})


def is_usmon_family(shop: str | None) -> bool:
    """Usmon / import / Importproduct — bitta Komron userboti."""
    s = (shop or "").strip().lower()
    if not s:
        return False
    if s in USMON_FAMILY_KEYS:
        return True
    if "usmon" in s or s.startswith("import"):
        return True
    return False


def uses_shared_telethon(shop_key: str | None) -> bool:
    return (shop_key or "").strip().lower() in SHARED_TELETHON_SHOPS


def related_debt_shops(shop: str | None) -> list[str]:
    """Guruh havolasi faqat shu do‘konniki. Boshqa serverga ulashilmaydi."""
    s = (shop or "").strip().lower()
    return [s] if s else []


def _global_creds() -> tuple[str, str, str]:
    return (
        str(getattr(settings, "TELETHON_API_ID", "") or "").strip(),
        str(getattr(settings, "TELETHON_API_HASH", "") or "").strip(),
        str(getattr(settings, "TELETHON_SESSION", "") or "").strip(),
    )


def _clean_cred(v: str) -> str:
    return (v or "").strip().strip('"').strip("'")


def _creds_from_tpl(row) -> tuple[str, str, str]:
    """Do‘kon sessioni. API juftligi to‘liq bo‘lmasa — .env juftligi."""
    g_id, g_hash, _g_sess = _global_creds()
    if not row:
        return ("", "", "")
    own_id = _clean_cred(row.telethon_api_id)
    own_hash = _clean_cred(row.telethon_api_hash)
    session = _clean_cred(row.telethon_session)
    if own_id and own_hash:
        return (own_id, own_hash, session)
    if session and g_id and g_hash and not own_id and not own_hash:
        return (g_id, g_hash, session)
    return (own_id, own_hash, session)


def _template_for_shop(shop: str):
    shop = (shop or "").strip()
    if not shop:
        return None
    return (
        DebtSmsTemplate.objects.filter(shop_key__iexact=shop)
        .only(
            "shop_key",
            "telethon_api_id",
            "telethon_api_hash",
            "telethon_session",
            "telethon_user",
        )
        .first()
    )


def _kulol_shared_creds() -> tuple[str, str, str]:
    """Kulol Optom userboti: avval saytdagi session, bo‘lmasa server .env."""
    tpl = _template_for_shop("kuloloptom")
    creds = _creds_from_tpl(tpl)
    if _creds_ok(*creds):
        return creds
    g = _global_creds()
    if _creds_ok(*g):
        return g
    return creds if any(creds) else ("", "", "")


def telethon_creds(shop_key: str | None = None) -> tuple[str, str, str]:
    """kuloloptom va kuloloptom-2 — bitta Kulol Optom userboti. Qolganlar o‘z sessioni."""
    shop = (shop_key or "").strip().lower()
    if not shop:
        return _global_creds()
    if shop in SHARED_TELETHON_SHOPS:
        shared = _kulol_shared_creds()
        if _creds_ok(*shared):
            return shared

    tpl = _template_for_shop(shop)
    creds = _creds_from_tpl(tpl)
    if _creds_ok(*creds):
        return creds
    if is_usmon_family(shop):
        for row in DebtSmsTemplate.objects.filter(shop_key__istartswith="usmon").only(
            "telethon_api_id",
            "telethon_api_hash",
            "telethon_session",
            "telethon_user",
        ):
            other = _creds_from_tpl(row)
            if _creds_ok(*other):
                return other
        for row in DebtSmsTemplate.objects.exclude(telethon_session="").only(
            "shop_key",
            "telethon_api_id",
            "telethon_api_hash",
            "telethon_session",
            "telethon_user",
        ):
            if not is_usmon_family(row.shop_key):
                continue
            user = (row.telethon_user or "").strip().lower()
            if "komron" in user or "kamron" in user:
                other = _creds_from_tpl(row)
                if _creds_ok(*other):
                    return other
    return creds if any(creds) else ("", "", "")


def _creds_ok(api_id: str, api_hash: str, session: str) -> bool:
    return bool(api_id and api_hash and session and str(api_id).isdigit())


def telethon_configured(shop_key: str | None = None) -> bool:
    api_id, api_hash, session = telethon_creds(shop_key)
    return _creds_ok(api_id, api_hash, session)


def _mask_secret(value: str) -> str:
    s = (value or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "••••"
    return s[:4] + "…" + s[-4:]


def telethon_public_status(shop_key: str | None = None) -> dict:
    shop = (shop_key or "").strip().lower()
    api_id, api_hash, session = telethon_creds(shop)
    configured = _creds_ok(api_id, api_hash, session)
    tpl = _template_for_shop(shop)
    user = (tpl.telethon_user or "").strip() if tpl else ""
    own_ok = _creds_ok(*_creds_from_tpl(tpl))
    if shop == "kuloloptom-2" and configured:
        src = _template_for_shop("kuloloptom")
        src_user = (src.telethon_user or "").strip() if src else ""
        user = src_user or user or "Kulol Optom"
    elif not user and shop == "kuloloptom" and configured and not own_ok:
        user = "Server akkaunti"
    return {
        "shared": False,
        "configured": configured,
        "user": user,
        "api_id": api_id if configured else "",
        "api_hash_masked": _mask_secret(api_hash) if configured else "",
        "session_set": bool(session),
    }


def _add_group(groups: dict, api_id: str, api_hash: str, session: str, shop: str) -> None:
    if not _creds_ok(api_id, api_hash, session):
        return
    shop = (shop or "").strip().lower()
    if not shop:
        return
    fp = hashlib.sha256(f"{api_id}:{session}".encode("utf-8")).hexdigest()
    row = groups.setdefault(
        fp,
        {"api_id": api_id, "api_hash": api_hash, "session": session, "shops": []},
    )
    if shop not in row["shops"]:
        row["shops"].append(shop)


def session_groups() -> list[dict]:
    """kuloloptom-2 Kulol Optom userbotida. Import/Usmon o‘z Komronida. Qolganlar alohida."""
    groups: dict[str, dict] = {}
    own_shops: set[str] = set()

    for row in DebtSmsTemplate.objects.all():
        shop = (row.shop_key or "").strip().lower()
        if not shop:
            continue
        # kuloloptom / kuloloptom-2 — bitta shared userbot (pastda qo‘shiladi)
        if shop in SHARED_TELETHON_SHOPS:
            continue
        api_id, api_hash, session = _creds_from_tpl(row)
        user = (row.telethon_user or "").lower()
        if not _creds_ok(api_id, api_hash, session):
            msg = (
                f"session_groups skip shop={shop} user={row.telethon_user or '-'} "
                f"api_id={'ha' if api_id else 'yoq'} "
                f"hash={'ha' if api_hash else 'yoq'} "
                f"session={'ha' if session else 'yoq'}"
            )
            logger.warning(msg)
            print(msg, flush=True)
            continue
        _add_group(groups, api_id, api_hash, session, shop)
        own_shops.add(shop)
        if is_usmon_family(shop) and (
            "komron" in user or "kamron" in user or is_usmon_family(shop)
        ):
            _add_group(groups, api_id, api_hash, session, "usmon")
            _add_group(groups, api_id, api_hash, session, "import")
            _add_group(groups, api_id, api_hash, session, "importproduct")
            _add_group(groups, api_id, api_hash, session, "importoptom")
    usmon_fp = None
    for fp, row in groups.items():
        if "usmon" in (row.get("shops") or []):
            usmon_fp = fp
            break
    if usmon_fp:
        extra = set(USMON_FAMILY_KEYS)
        for t in DebtSmsTemplate.objects.all().only("shop_key"):
            k = (t.shop_key or "").strip().lower()
            if k and is_usmon_family(k):
                extra.add(k)
        row = groups[usmon_fp]
        for k in extra:
            if k not in row["shops"]:
                row["shops"].append(k)
    # Kulol shared — har doim alohida guruh (tpl bo‘sh bo‘lsa ham .env)
    k_id, k_hash, k_sess = _kulol_shared_creds()
    if _creds_ok(k_id, k_hash, k_sess):
        _add_group(groups, k_id, k_hash, k_sess, "kuloloptom")
        _add_group(groups, k_id, k_hash, k_sess, "kuloloptom-2")
        own_shops.update(SHARED_TELETHON_SHOPS)
    else:
        print("session_groups: kulol shared creds yoq", flush=True)
    return list(groups.values())


def describe_sessions() -> list[str]:
    """Serverda qaysi userbot ochilishini ko‘rsatadi (sir emas)."""
    lines: list[str] = []
    g_id, g_hash, g_sess = _global_creds()
    lines.append(
        "env TELETHON: api_id="
        + ("ha" if g_id else "yoq")
        + " hash="
        + ("ha" if g_hash else "yoq")
        + " session="
        + ("ha" if g_sess else "yoq")
    )
    k_id, k_hash, k_sess = _kulol_shared_creds()
    lines.append(
        "kulol_shared: api_id="
        + ("ha" if k_id else "yoq")
        + " hash="
        + ("ha" if k_hash else "yoq")
        + " session="
        + ("ha" if k_sess else "yoq")
        + " ok="
        + str(_creds_ok(k_id, k_hash, k_sess))
    )
    for row in DebtSmsTemplate.objects.order_by("shop_key"):
        api_id, api_hash, session = _creds_from_tpl(row)
        lines.append(
            f"tpl shop={row.shop_key} user={row.telethon_user or '-'} "
            f"own_api={_clean_cred(row.telethon_api_id) or '-'} "
            f"own_hash={'ha' if _clean_cred(row.telethon_api_hash) else 'yoq'} "
            f"own_session={'ha' if _clean_cred(row.telethon_session) else 'yoq'} "
            f"ok={_creds_ok(api_id, api_hash, session)}"
        )
    for g in session_groups():
        lines.append("GROUP shops=" + ",".join(sorted(g.get("shops") or [])))
    if not session_groups():
        lines.append("GROUP yo‘q")
    return lines


def _run(coro, timeout: int = 900):
    """Sync kontekstda async ishlatish (manage.py / view)."""

    async def _wrapped():
        return await asyncio.wait_for(coro, timeout=timeout)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_wrapped())

    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _wrapped()).result(timeout=timeout + 30)


async def _client_from_creds(api_id: str, api_hash: str, session: str):
    from telethon import TelegramClient
    from telethon.errors import AuthKeyDuplicatedError, AuthKeyUnregisteredError
    from telethon.sessions import StringSession

    if not _creds_ok(str(api_id), str(api_hash), str(session)):
        raise RuntimeError("Telethon sozlanmagan")
    client = TelegramClient(
        StringSession(str(session).strip()),
        int(str(api_id).strip()),
        str(api_hash).strip(),
    )
    try:
        await client.connect()
    except (AuthKeyDuplicatedError, AuthKeyUnregisteredError) as exc:
        try:
            await client.disconnect()
        except Exception:
            pass
        raise RuntimeError(
            "String session o‘chgan (ikki joyda ochilgan). "
            "Komron uchun YANGI session yarating va saytga saqlang."
        ) from exc
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError("Telethon session avtorizatsiyadan o‘tmagan")
    return client


async def _client(shop_key: str | None = None):
    api_id, api_hash, session = await sync_to_async(telethon_creds)(shop_key)
    return await _client_from_creds(api_id, api_hash, session)


def verify_telethon_session(api_id: str, api_hash: str, session: str) -> dict[str, Any]:
    """String session + API bilan kirishni tekshiradi."""

    async def _go():
        client = await _client_from_creds(api_id, api_hash, session)
        try:
            me = await client.get_me()
            username = (getattr(me, "username", None) or "") or ""
            first = (getattr(me, "first_name", None) or "") or ""
            last = (getattr(me, "last_name", None) or "") or ""
            name = (first + " " + last).strip()
            display = ("@" + username) if username else (name or str(getattr(me, "id", "") or ""))
            return {
                "ok": True,
                "user": display,
                "user_id": str(getattr(me, "id", "") or ""),
            }
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass

    try:
        return _run(_go(), timeout=40)
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:200]}


def _uz_phone_digits(phone_n: str) -> str:
    """Faqat 998XXXXXXXXX (12). Qisqa 998386922 kabi → bo‘sh (Telegram xato bermasin)."""
    from .devsms import normalize_phone

    return normalize_phone(phone_n)


def _intl_phone(phone_n: str) -> str:
    d = _uz_phone_digits(phone_n)
    return ("+" + d) if d else ""


def normalize_phone(phone_n: str) -> str:
    """Xalqaro format: +998XXXXXXXXX. Noto‘g‘ri bo‘lsa bo‘sh."""
    return _intl_phone(phone_n)


def _tg_data_dir() -> Path:
    try:
        base = Path(getattr(settings, "BASE_DIR", "."))
    except Exception:
        base = Path(".")
    d = Path(getattr(settings, "TELETHON_DATA_DIR", "") or (base / "data" / "telethon"))
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        d = Path("/tmp")
    return d


def _sent_path() -> Path:
    return _tg_data_dir() / "sent.json"


def _not_delivered_path() -> Path:
    return _tg_data_dir() / "not_delivered.csv"


def _load_sent() -> dict:
    p = _sent_path()
    try:
        if p.is_file():
            raw = json.loads(p.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
    except Exception:
        logger.warning("sent.json o‘qilmadi", exc_info=True)
    return {}


def _save_sent(data: dict) -> None:
    try:
        _sent_path().write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        logger.warning("sent.json yozilmadi", exc_info=True)


def _sent_today_count(data: dict | None = None) -> int:
    today = date.today().isoformat()
    d = data if data is not None else _load_sent()
    n = 0
    for _phone, meta in d.items():
        if isinstance(meta, dict) and str(meta.get("day") or "") == today:
            n += 1
        elif isinstance(meta, str) and meta.startswith(today):
            n += 1
    return n


def _already_sent(phone_digits: str, data: dict | None = None) -> bool:
    d = data if data is not None else _load_sent()
    key = _uz_phone_digits(phone_digits) or phone_digits
    meta = d.get(key) or d.get("+" + key if key else "")
    if not meta:
        return False
    today = date.today().isoformat()
    if isinstance(meta, dict):
        return str(meta.get("day") or "") == today
    return str(meta).startswith(today)


def _mark_sent(phone_digits: str, status: str = "sent") -> None:
    key = _uz_phone_digits(phone_digits) or phone_digits
    if not key:
        return
    data = _load_sent()
    data[key] = {
        "day": date.today().isoformat(),
        "at": datetime.now().isoformat(timespec="seconds"),
        "status": status,
    }
    _save_sent(data)


def save_report(rows: list[dict]) -> Path:
    """not_delivered.csv: phone, reason"""
    path = _not_delivered_path()
    write_header = not path.is_file() or path.stat().st_size == 0
    try:
        with path.open("a", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["phone", "reason", "at"])
            if write_header:
                w.writeheader()
            for r in rows:
                w.writerow(
                    {
                        "phone": r.get("phone") or "",
                        "reason": r.get("reason") or r.get("status") or "",
                        "at": r.get("at") or datetime.now().isoformat(timespec="seconds"),
                    }
                )
    except Exception:
        logger.warning("not_delivered.csv yozilmadi", exc_info=True)
    return path


def _note_peer_flood() -> None:
    global _tg_peer_flood_stop
    _tg_peer_flood_stop = True
    try:
        open(_PEER_FLOOD_MARK, "w", encoding="utf-8").write(
            datetime.now().isoformat(timespec="seconds")
        )
    except Exception:
        pass
    msg = (
        "PEER_FLOOD: akkaunt spam uchun cheklangan. "
        "Jarayon TO‘XTATILDI. Keyinroq qayta urinmang — Telegram cheklovini kuting."
    )
    print(msg, flush=True)
    logger.error(msg)


def peer_flood_active() -> bool:
    global _tg_peer_flood_stop
    if _tg_peer_flood_stop:
        return True
    try:
        if Path(_PEER_FLOOD_MARK).is_file():
            _tg_peer_flood_stop = True
            return True
    except Exception:
        pass
    return False


async def import_batch(
    client,
    phones: list[str],
    *,
    name_prefix: str = "Mijoz",
    chunk: int | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """
    contacts.ImportContacts — InputPhoneContact paketi.
    Qaytaradi: (found[digits]=user, not_found_digits[]).
    """
    from telethon.errors import FloodWaitError, PeerFloodError, RPCError
    from telethon.tl.functions.contacts import ImportContactsRequest
    from telethon.tl.types import InputPhoneContact

    found: dict[str, Any] = {}
    not_found: list[str] = []
    prepared: list[tuple[int, str]] = []
    by_cid: dict[int, str] = {}
    for i, raw in enumerate(phones):
        digits = _uz_phone_digits(raw)
        intl = normalize_phone(raw)
        if not digits or not intl:
            logger.warning("normalize_phone skip: %r", raw)
            continue
        cid = random.randint(1, 0x7FFFFFFF)
        while cid in by_cid:
            cid = random.randint(1, 0x7FFFFFFF)
        by_cid[cid] = digits
        prepared.append((cid, intl))
    if not prepared:
        return found, not_found

    size = max(1, int(chunk or SEND_IMPORT_CHUNK or IMPORT_CHUNK))
    for start in range(0, len(prepared), size):
        part = prepared[start : start + size]
        part_cid = {cid: by_cid[cid] for cid, _intl in part}
        contacts = [
            InputPhoneContact(
                client_id=cid,
                phone=intl,
                first_name=f"{name_prefix}{start + i + 1}"[:32],
                last_name="",
            )
            for i, (cid, intl) in enumerate(part)
        ]
        try:
            result = await client(ImportContactsRequest(contacts))
        except PeerFloodError:
            _note_peer_flood()
            raise
        except FloodWaitError as exc:
            wait = int(getattr(exc, "seconds", 0) or 0) + 1
            _note_flood(wait)
            logger.warning("FloodWait import_batch %ss — bir marta qayta", wait)
            await asyncio.sleep(wait)
            try:
                result = await client(ImportContactsRequest(contacts))
            except PeerFloodError:
                _note_peer_flood()
                raise
            except Exception as exc2:
                logger.warning("import_batch retry fail: %s", exc2)
                not_found.extend(part_cid.values())
                continue
        except RPCError as exc:
            logger.warning("import_batch RPC: %s", exc)
            not_found.extend(part_cid.values())
            continue

        matched, _retry, _popular = _parse_import(
            result, {cid: digits for cid, digits in part_cid.items()}
        )
        hit_digits: set[str] = set()
        for cid, user in matched:
            digits = part_cid.get(cid)
            if not digits or user is None:
                continue
            found[digits] = user
            hit_digits.add(digits)
        for digits in part_cid.values():
            if digits not in hit_digits:
                not_found.append(digits)
        if start + size < len(prepared):
            await asyncio.sleep(1.0)
    return found, not_found


async def cleanup_contacts(client, users: list) -> None:
    """Import qilingan foydalanuvchilarni contacts.DeleteContacts bilan o‘chiradi."""
    from telethon.errors import FloodWaitError
    from telethon.tl.functions.contacts import DeleteContactsRequest
    from telethon.tl.types import InputUser

    inputs = []
    for user in users or []:
        if user is None:
            continue
        try:
            inputs.append(
                InputUser(int(user.id), int(getattr(user, "access_hash", 0) or 0))
            )
        except Exception:
            continue
    if not inputs:
        return
    try:
        await client(DeleteContactsRequest(inputs))
    except FloodWaitError as exc:
        await asyncio.sleep(int(getattr(exc, "seconds", 0) or 0) + 1)
        try:
            await client(DeleteContactsRequest(inputs))
        except Exception:
            logger.warning("DeleteContacts retry failed", exc_info=True)
    except Exception:
        logger.warning("DeleteContacts failed (ignore)", exc_info=True)


async def send_one(client, user, text: str) -> dict:
    """Bitta userga send_message. FloodWait — bir marta qayta. PeerFlood — stop."""
    from telethon.errors import FloodWaitError, PeerFloodError

    if peer_flood_active():
        return {
            "ok": False,
            "status": "failed",
            "error": "PEER_FLOOD: akkaunt cheklangan",
        }
    body, ents = prepare_telegram_dm(text)
    try:
        try:
            await client.send_message(
                user,
                body,
                formatting_entities=ents or None,
                link_preview=True,
            )
        except FloodWaitError:
            raise
        except Exception:
            await client.send_message(user, body, link_preview=True)
        return {"ok": True, "status": "sent", "error": ""}
    except PeerFloodError:
        _note_peer_flood()
        return {
            "ok": False,
            "status": "failed",
            "error": "PEER_FLOOD: akkaunt spam uchun cheklangan",
        }
    except FloodWaitError as exc:
        wait = int(getattr(exc, "seconds", 0) or 0) + 1
        _note_flood(wait)
        logger.warning("FloodWait send_one %ss — bir marta qayta", wait)
        await asyncio.sleep(wait)
        try:
            await client.send_message(user, body, link_preview=True)
            return {"ok": True, "status": "sent", "error": ""}
        except PeerFloodError:
            _note_peer_flood()
            return {
                "ok": False,
                "status": "failed",
                "error": "PEER_FLOOD: akkaunt spam uchun cheklangan",
            }
        except Exception as exc2:
            return {"ok": False, "status": "failed", "error": str(exc2)[:200]}
    except Exception as exc:
        err = str(exc) or type(exc).__name__
        low = err.lower()
        status = "failed"
        if "privacy" in low or "allow_payment" in low:
            status = "privacy_restricted"
        return {"ok": False, "status": status, "error": err[:200]}


async def _pause_between_sends() -> None:
    await asyncio.sleep(random.uniform(SEND_PAUSE_MIN, SEND_PAUSE_MAX))


def _user_display(u) -> tuple[str, str]:
    username = (getattr(u, "username", None) or "") or ""
    first = (getattr(u, "first_name", None) or "") or ""
    last = (getattr(u, "last_name", None) or "") or ""
    full = (first + " " + last).strip()
    low = full.lower()
    if any(x in low for x in PLACEHOLDER_NAMES) or not full:
        display = ("@" + username) if username else "Telegram bor"
    else:
        display = ("@" + username) if username else full
    return username, display


def _meta_ok(u) -> dict:
    username, display = _user_display(u)
    access = getattr(u, "access_hash", None)
    return {
        "ok": True,
        "status": "ok",
        "telegram_id": str(u.id),
        "access_hash": "" if access in (None, 0) else str(access),
        "username": username,
        "display_name": display,
        "error": "",
        "user": u,
    }


def _meta_no_tg(err: str = "Telegram topilmadi") -> dict:
    return {
        "ok": False,
        "status": "no_telegram",
        "telegram_id": "",
        "username": "",
        "display_name": "",
        "error": "Telegram topilmadi"
        if err in ("", "resolve_privacy", "resolve_empty", "import_empty", "popular")
        else (err or "Telegram topilmadi"),
        "user": None,
        "_privacy": err == "resolve_privacy",
    }


def _meta_err(err: str) -> dict:
    return {
        "ok": False,
        "status": "error",
        "telegram_id": "",
        "username": "",
        "display_name": "",
        "error": (err or "Xato")[:200],
        "user": None,
    }


def _phone_not_occupied(exc) -> bool:
    """Raqamda Telegram akkaunt yo‘q — aniq «topilmadi»."""
    name = type(exc).__name__.upper()
    msg = (getattr(exc, "message", None) or str(exc) or "").upper()
    return (
        "NOT_OCCUPIED" in name
        or "NOT_OCCUPIED" in msg
        or "PHONE_NOT_OCCUPIED" in name
        or "PHONE_NOT_OCCUPIED" in msg
        or "NOT YET BEING USED" in msg
        or "NO USER IS ASSOCIATED" in msg
        or "NO USER ASSOCIATED" in msg
        or "ASSOCIATED TO THE SPECIFIED PHONE" in msg
    )


def _phone_variants(phone_n: str) -> list[str]:
    """Mahalliy 9 xona bo‘lsa ham 998XXXXXXXXX va +998XXXXXXXXX qidiriladi."""
    digits = _uz_phone_digits(phone_n)
    if not digits:
        return []
    # Avval +998 (Telegram ko‘pincha shunday), keyin 998...
    out = ["+" + digits, digits]
    return out


async def _resolve_phone(client, phone_n: str) -> dict:
    """
    contacts.resolvePhone — raqam orqali topish.
    Avval 998XXXXXXXXX, bo‘lmasa +998XXXXXXXXX.
    """
    from telethon.errors import FloodWaitError, RPCError
    from telethon.tl.functions.contacts import ResolvePhoneRequest

    variants = _phone_variants(phone_n)
    if not variants:
        return _meta_err("Telefon yo‘q")

    floods = 0
    saw_not_occupied = False
    saw_empty = False
    last_err = ""
    for idx, phone in enumerate(variants):
        if idx:
            await asyncio.sleep(RESOLVE_PAUSE_SEC)
        while True:
            try:
                result = await client(ResolvePhoneRequest(phone=phone))
                users = list(getattr(result, "users", None) or [])
                if not users:
                    peer = getattr(result, "peer", None)
                    uid = getattr(peer, "user_id", None) if peer is not None else None
                    if uid:
                        try:
                            user = await client.get_entity(int(uid))
                            return _meta_ok(user)
                        except Exception:
                            pass
                    # Bo‘sh javob — privacy bo‘lishi mumkin, import hali topishi mumkin
                    saw_empty = True
                    break
                return _meta_ok(users[0])
            except FloodWaitError as exc:
                floods += 1
                wait = int(getattr(exc, "seconds", 0) or 0) + 2
                _note_flood(wait)
                logger.warning("FloodWait %ss — kutilyapti", wait)
                # Uzoq flood — darhol to‘xtatamiz (qayta urish FloodWait ni uzaytiradi)
                return _meta_err("FloodWait")
            except RPCError as exc:
                if _phone_not_occupied(exc):
                    saw_not_occupied = True
                    break
                logger.warning("resolvePhone RPC %s", exc)
                last_err = str(exc)[:200]
                break
            except Exception as exc:
                logger.warning("resolvePhone xato %s", exc)
                last_err = str(exc)[:200]
                break
    # Aniq «raqamda user yo‘q» → Telegram topilmadi (Tekshirilmoqda qotib qolmasin)
    if saw_not_occupied:
        return _meta_no_tg("resolve_empty")
    err_u = (last_err or "").upper()
    if (
        "NOT_OCCUPIED" in err_u
        or "NO USER IS ASSOCIATED" in err_u
        or "ASSOCIATED TO THE SPECIFIED PHONE" in err_u
    ):
        return _meta_no_tg(last_err)
    if saw_empty:
        return _meta_err("resolve_privacy")
    return _meta_err(last_err or "resolve_empty")


def _user_from_import(result):
    users = list(getattr(result, "users", None) or [])
    imported = list(getattr(result, "imported", None) or [])
    if imported and users:
        uid = int(getattr(imported[0], "user_id", 0) or 0)
        return next((u for u in users if int(u.id) == uid), users[0])
    if users:
        return users[0]
    return None


def _parse_import(result, by_cid: dict):
    """ImportContacts javobidan userlarni topadi (imported + phone match)."""
    users = {}
    for u in list(getattr(result, "users", None) or []):
        try:
            users[int(u.id)] = u
        except (TypeError, ValueError):
            continue
    found = []
    hit_cids: set[int] = set()
    for imp in list(getattr(result, "imported", None) or []):
        try:
            cid = int(getattr(imp, "client_id", 0) or 0)
            uid = int(getattr(imp, "user_id", 0) or 0)
        except (TypeError, ValueError):
            continue
        user = users.get(uid)
        if user is None or cid not in by_cid:
            continue
        found.append((cid, user))
        hit_cids.add(cid)
    # Popular/retry bo‘lsa ham users[] da phone bo‘lishi mumkin — o‘tkazib yubormaymiz
    phone_to_cid: dict[str, int] = {}
    for cid, pair in by_cid.items():
        digits = ""
        if isinstance(pair, tuple) and len(pair) >= 2:
            digits = _uz_phone_digits(pair[1]) or "".join(
                ch for ch in str(pair[1] or "") if ch.isdigit()
            )
        else:
            digits = _uz_phone_digits(pair) or "".join(
                ch for ch in str(pair or "") if ch.isdigit()
            )
        if digits:
            phone_to_cid[digits] = cid
            phone_to_cid[digits[-9:]] = cid
    for u in users.values():
        ph = "".join(ch for ch in str(getattr(u, "phone", "") or "") if ch.isdigit())
        if not ph:
            continue
        cid = phone_to_cid.get(ph) or phone_to_cid.get(ph[-9:] if len(ph) >= 9 else "")
        if cid is None or cid in hit_cids:
            continue
        found.append((cid, u))
        hit_cids.add(cid)
    if not found and len(users) == 1 and len(by_cid) == 1:
        found.append((next(iter(by_cid)), next(iter(users.values()))))
    retry = []
    for item in list(getattr(result, "retry_contacts", None) or []):
        try:
            retry.append(int(item))
        except (TypeError, ValueError):
            continue
    popular = []
    for item in list(getattr(result, "popular_invites", None) or []):
        try:
            popular.append(int(getattr(item, "client_id", item) or 0))
        except (TypeError, ValueError):
            continue
    return found, retry, popular


async def _ensure_saved_contact(client, user, phone: str = "", name: str = "") -> None:
    """Topilgan user — telefon daftariga yoziladi (DM uchun muhim)."""
    from telethon.tl.functions.contacts import AddContactRequest

    if user is None:
        return
    first = (name or "").strip()[:32] or "Mijoz"
    digits = _uz_phone_digits(phone) or "".join(ch for ch in str(phone or "") if ch.isdigit())
    phone_s = ("+" + digits) if digits else ""
    try:
        await client(
            AddContactRequest(
                id=user,
                first_name=first,
                last_name="",
                phone=phone_s,
                add_phone_privacy_exception=True,
            )
        )
    except Exception:
        logger.warning("AddContact xato", exc_info=True)


async def _import_user_by_phone(client, phone_n: str, contact_name: str = "") -> dict:
    """
    Bitta raqamni kontaktga yozadi (ImportContacts).
    retry_contacts — biroz kutib qayta urinadi (bo‘sh deb yozilmaydi).
    """
    from telethon.errors import FloodWaitError, RPCError
    from telethon.tl.functions.contacts import GetContactsRequest, ImportContactsRequest
    from telethon.tl.types import InputPhoneContact

    digits = _uz_phone_digits(phone_n)
    phones = _phone_variants(phone_n)
    if not phones:
        return _meta_err("Telefon yo‘q")
    first = (contact_name or "").strip()[:32] or "Mijoz"
    saw_popular = False
    saw_retry = False
    saw_empty = False
    last = _meta_err("Telegram vaqtincha topilmadi")

    async def _match_from_book() -> dict | None:
        """Import dan keyin GetContacts — ba’zan telefon bilan chiqadi."""
        if not digits:
            return None
        try:
            book = await client(GetContactsRequest(hash=0))
        except Exception:
            return None
        for u in list(getattr(book, "users", None) or []):
            ph = "".join(ch for ch in str(getattr(u, "phone", "") or "") if ch.isdigit())
            if not ph:
                continue
            if ph == digits or ph.endswith(digits[-9:]) or digits.endswith(ph[-9:]):
                meta = _meta_ok(u)
                meta["_imported"] = True
                await _ensure_saved_contact(client, u, digits, first)
                return meta
        return None

    # Faqat +998XXXXXXXXX — bittalab, 2 urinish
    phone = ("+" + digits) if digits else (phones[0] if phones else "")
    if not phone:
        return _meta_err("Telefon yo‘q")
    client_id = random.randint(1, 0x7FFFFFFF)
    for attempt in range(2):
        contact = InputPhoneContact(
            client_id=client_id,
            phone=phone,
            first_name=first,
            last_name="",
        )
        try:
            result = await client(ImportContactsRequest([contact]))
        except FloodWaitError as exc:
            wait = int(getattr(exc, "seconds", 0) or 0) + 2
            _note_flood(wait)
            logger.warning("FloodWait import %ss", wait)
            return _meta_err("FloodWait")
        except RPCError as exc:
            logger.warning("import RPC %s", exc)
            last = _meta_err(str(exc))
            break
        user = _user_from_import(result)
        _found, retry, popular = _parse_import(
            result, {client_id: (digits or phone, phone)}
        )
        if user is None and _found:
            user = _found[0][1]
        if user is not None:
            meta = _meta_ok(user)
            meta["_imported"] = True
            await _ensure_saved_contact(client, user, phone, first)
            print(f"telegram import ok {first} {digits}", flush=True)
            return meta
        if retry:
            saw_retry = True
            print(
                f"telegram import retry {first} {digits} urinish={attempt+1}",
                flush=True,
            )
            await asyncio.sleep(IMPORT_RETRY_WAIT_SEC)
            matched = await _match_from_book()
            if matched:
                print(f"telegram import book {first} {digits}", flush=True)
                return matched
            continue
        if popular:
            saw_popular = True
            matched = await _match_from_book()
            if matched:
                return matched
        else:
            saw_empty = True
        break
    matched = await _match_from_book()
    if matched:
        return matched
    # Import bermasa — ResolvePhone (flood bo‘lmasa)
    if not _under_flood():
        resolved = await _resolve_phone(client, digits)
        if resolved.get("ok") and resolved.get("user") is not None:
            await _ensure_saved_contact(client, resolved["user"], digits, first)
            resolved["_imported"] = True
            print(f"telegram resolve ok {first} {digits}", flush=True)
            return resolved
    if saw_popular:
        return _meta_err("popular")
    if saw_retry:
        return _meta_err("retry")
    if saw_empty:
        return _meta_err("import_empty")
    return last


async def _delete_temp_contact(client, user) -> None:
    from telethon.errors import FloodWaitError
    from telethon.tl.functions.contacts import DeleteContactsRequest
    from telethon.tl.types import InputUser

    if user is None:
        return
    try:
        await client(
            DeleteContactsRequest(
                [InputUser(int(user.id), int(user.access_hash or 0))]
            )
        )
    except FloodWaitError as exc:
        await asyncio.sleep(int(getattr(exc, "seconds", 0) or 0) + 1)
    except Exception:
        logger.warning("DeleteContacts failed (ignore)", exc_info=True)


async def _resolve_phone_for_send(client, phone_n: str, contact_name: str = "") -> dict:
    """
    Avval ImportContacts (kontaktga yozadi), keyin resolvePhone.
    Yangi raqamlar shu yo‘l bilan topilib saqlanadi.
    """
    phone_n = _uz_phone_digits(phone_n) or phone_n
    # 1) Import — kontaktga qo‘shadi (yangi mijozlar uchun asosiy yo‘l)
    imported = await _import_user_by_phone(client, phone_n, contact_name)
    if imported.get("ok") and imported.get("user") is not None:
        return imported
    # 2) Flood bo‘lsa ResolvePhone ni urmaymiz — bo‘ron kuchayadi
    if _under_flood() or (imported.get("error") or "").lower().find("flood") >= 0:
        return imported if isinstance(imported, dict) else _meta_err("FloodWait")
    resolved = await _resolve_phone(client, phone_n)
    if resolved.get("ok") and resolved.get("user") is not None:
        await _ensure_saved_contact(
            client,
            resolved["user"],
            phone_n,
            contact_name,
        )
        resolved["_imported"] = True
        return resolved
    # popular = raqamda Telegram bor (privacy) — qayta uriniladi
    if imported.get("error") == "popular":
        return _meta_err("popular")
    # Aniq yo‘q: NOT_OCCUPIED + import bo‘sh
    if (
        resolved.get("status") == "no_telegram"
        and imported.get("error") == "import_empty"
    ):
        return _meta_no_tg()
    if resolved.get("status") == "no_telegram" and imported.get("status") == "error":
        return _meta_err(imported.get("error") or "import_retry")
    if imported.get("error") == "import_empty":
        return _meta_err("pending")
    return imported if isinstance(imported, dict) else _meta_err("Telegram topilmadi")


def debtors_pending_telegram(shops, limit: int | None = None) -> list:
    """Tekshirilmoqda / xato — qotib qolmasin, doim qayta uriniladi."""
    from datetime import timedelta

    from django.db.models import F, Q

    if limit is None:
        limit = PENDING_RESOLVE_LIMIT
    keys = sorted({str(s or "").strip().lower() for s in (shops or []) if str(s or "").strip()})
    if not keys:
        return []
    # Flood paytida uzoqroq kut — aks holda «Tekshirilmoqda» aylanib floodni kuchaytiradi
    if peer_flood_active():
        return []
    if _under_flood():
        cool_sec = max(90, int(_flood_remaining()) + 10)
    else:
        cool_sec = 15
    cool = timezone.now() - timedelta(seconds=cool_sec)
    return list(
        ClientDebtor.objects.filter(shop_key__in=keys, is_active=True)
        .exclude(phone="")
        .exclude(telegram_status="ok")
        .exclude(telegram_status="no_phone")
        .exclude(telegram_status="no_telegram")
        .filter(
            Q(telegram_checked_at__isnull=True) | Q(telegram_checked_at__lt=cool)
        )
        .order_by(F("telegram_checked_at").asc(nulls_first=True), "id")[: max(1, limit)]
    )


async def _contacts_by_phone(client) -> dict[str, object]:
    """GetContacts → telefon indeks (to‘liq + oxirgi 9)."""
    from telethon.tl.functions.contacts import GetContactsRequest

    book = await client(GetContactsRequest(hash=0))
    by_phone: dict[str, object] = {}
    for u in list(getattr(book, "users", None) or []):
        ph = "".join(ch for ch in str(getattr(u, "phone", "") or "") if ch.isdigit())
        if not ph:
            continue
        by_phone[ph] = u
        if ph.startswith("998") and len(ph) == 12:
            by_phone[ph[-9:]] = u
        elif len(ph) == 9:
            by_phone["998" + ph] = u
    return by_phone


async def _batch_import_contacts(
    client, rows: list[tuple], *, chunk: int | None = None
) -> tuple[list[tuple], list[tuple], list[tuple], bool]:
    """
    Batch ImportContacts.
    Qaytaradi: (found[(row,digits,user)], empty[(row,digits)], retry[(row,digits)], hit_flood).
    empty = aniq users yo‘q (Telegramda yo‘q deb belgilash mumkin).
    retry = popular/retry_contacts — keyinroq qayta (Tekshirilmoqda).
    """
    from telethon.errors import FloodWaitError, RPCError
    from telethon.tl.functions.contacts import ImportContactsRequest
    from telethon.tl.types import InputPhoneContact

    size = max(1, min(15, int(chunk or IMPORT_CHUNK)))
    found: list[tuple] = []
    empty: list[tuple] = []
    retry_left: list[tuple] = []
    hit_flood = False
    fail_streak = 0

    for i in range(0, len(rows), size):
        if not client.is_connected() or hit_flood:
            retry_left.extend(rows[i:])
            break
        batch = rows[i : i + size]
        by_cid: dict[int, tuple] = {}
        contacts = []
        for row, digits in batch:
            cid = random.randint(1, 0x7FFFFFFF)
            by_cid[cid] = (row, digits)
            contacts.append(
                InputPhoneContact(
                    client_id=cid,
                    phone="+" + digits,
                    first_name=(str(getattr(row, "name", "") or "Mijoz"))[:32],
                    last_name="",
                )
            )
        try:
            result = await client(ImportContactsRequest(contacts))
        except FloodWaitError as exc:
            wait = int(getattr(exc, "seconds", 0) or 0) + 2
            _note_flood(wait)
            print(f"telegram batch import flood {wait}s", flush=True)
            retry_left.extend(rows[i:])
            hit_flood = True
            break
        except RPCError as exc:
            logger.warning("batch import RPC %s", exc)
            retry_left.extend(batch)
            fail_streak += 1
            if fail_streak >= IMPORT_FAIL_STREAK_MAX:
                retry_left.extend(rows[i + size :])
                break
            await asyncio.sleep(IMPORT_BETWEEN_SEC)
            continue
        except Exception as exc:
            logger.warning("batch import xato %s", exc)
            retry_left.extend(batch)
            fail_streak += 1
            if fail_streak >= IMPORT_FAIL_STREAK_MAX:
                retry_left.extend(rows[i + size :])
                break
            await asyncio.sleep(IMPORT_BETWEEN_SEC)
            continue

        got, retry_cids, popular_cids = _parse_import(result, by_cid)
        hit_cids = {cid for cid, _u in got}
        retry_set = set(retry_cids) | set(popular_cids)
        for cid, user in got:
            row, digits = by_cid[cid]
            found.append((row, digits, user))
        for cid, (row, digits) in by_cid.items():
            if cid in hit_cids:
                continue
            if cid in retry_set:
                retry_left.append((row, digits))
            else:
                empty.append((row, digits))

        n_users = len(list(getattr(result, "users", None) or []))
        print(
            f"telegram batch import size={len(batch)} users={n_users} "
            f"hit={len(got)} retry={len(retry_cids)} popular={len(popular_cids)} "
            f"empty={len(empty)}",
            flush=True,
        )
        if len(got) == 0 and n_users == 0 and not retry_cids and not popular_cids:
            fail_streak += 1
            if fail_streak >= IMPORT_FAIL_STREAK_MAX:
                # Qolganlarni empty deb emas — keyingi tsiklga retry
                retry_left.extend(rows[i + size :])
                # Shu batch empty allaqachon empty[] da
                print("telegram batch import: throttle, keyingi tsikl", flush=True)
                break
        else:
            fail_streak = 0
        await asyncio.sleep(IMPORT_BETWEEN_SEC)

    return found, empty, retry_left, hit_flood


async def resolve_pending_on_client(client, debtors, *, resolve_only: bool = False) -> int:
    """
    Eng tez yo‘l tartibi:
      1) GetContacts (allaqachon saqlangan) — FloodWait yo‘q
      2) Batch ImportContacts (chunk) — yangi raqamlar (resolve_only=False)
      3) GetContacts qayta match (import privacy)
      4) ResolvePhone — faqat flood yo‘q bo‘lsa
    popular_invites «Telegram yo‘q» qilib yozilmaydi.
    """
    from telethon.errors import FloodWaitError

    rows = []
    for row in debtors or []:
        digits = _uz_phone_digits(getattr(row, "phone", "") or "")
        if not digits:
            continue
        rows.append((row, digits))
    if not rows:
        return 0

    found = 0
    missed: list[tuple] = []
    import_flood = False

    async def _save_found(row, user, digits: str = "") -> None:
        nonlocal found
        meta = _meta_ok(user)
        meta["_imported"] = True
        await _ensure_saved_contact(
            client,
            user,
            digits or getattr(row, "phone", "") or "",
            str(getattr(row, "name", "") or ""),
        )
        clean = {k: v for k, v in meta.items() if k not in ("user", "_privacy", "_imported")}
        await apply_telegram_meta(row, clean)
        found += 1
        print(f"telegram topildi {row.name}", flush=True)

    # 1) GetContacts — eng tez
    try:
        by_phone = await _contacts_by_phone(client)
        kept = []
        for row, digits in rows:
            user = by_phone.get(digits) or by_phone.get(digits[-9:])
            if user is not None:
                await _save_found(row, user, digits)
            else:
                kept.append((row, digits))
        rows = kept
        print(f"telegram contacts match qoldi={len(rows)}", flush=True)
    except FloodWaitError as exc:
        wait = min(int(getattr(exc, "seconds", 0) or 0) + 2, 90)
        print(f"telegram contacts flood {wait}s", flush=True)
        await asyncio.sleep(wait)
    except Exception:
        logger.warning("GetContacts xato", exc_info=True)

    if not rows:
        return found

    empty_rows: list[tuple] = []
    # 2–3) Import — flooddan keyin ResolvePhone uchun kvota saqlash (resolve_only)
    if not resolve_only and not _under_flood():
        print(
            f"telegram yangi raqamlar batch_import={len(rows)} chunk={IMPORT_CHUNK}",
            flush=True,
        )
        batch_found, empty_rows, leftover, import_flood = await _batch_import_contacts(
            client, rows
        )
        for row, digits, user in batch_found:
            await _save_found(row, user, digits)
        rows = leftover

        # Bo‘sh import (users=0, popular/retry yo‘q) — «Telegram yo‘q»
        if STUCK_EMPTY_AS_NO_TG and empty_rows and not import_flood:
            for row, digits in empty_rows:
                await apply_telegram_meta(row, _meta_no_tg("import_empty"))
                print(f"telegram yo‘q (import empty) {row.name} {digits}", flush=True)
            empty_rows = []

        if rows and not import_flood:
            try:
                await asyncio.sleep(IMPORT_RETRY_WAIT_SEC)
                by_phone = await _contacts_by_phone(client)
                kept = []
                for row, digits in rows:
                    user = by_phone.get(digits) or by_phone.get(digits[-9:])
                    if user is not None:
                        await _save_found(row, user, digits)
                    else:
                        kept.append((row, digits))
                print(
                    f"telegram contacts rematch topildi={len(rows)-len(kept)} qoldi={len(kept)}",
                    flush=True,
                )
                rows = kept
            except Exception:
                logger.warning("GetContacts rematch xato", exc_info=True)
    else:
        print(
            f"telegram import o'tkazib yuborildi resolve_only={resolve_only} "
            f"pending={len(rows)}",
            flush=True,
        )

    missed = list(rows)
    # Flood paytida checked_at yozilmasin — navbatdan tushib qolmasin
    if not _under_flood():
        for row, _digits in missed:
            await apply_telegram_meta(row, _meta_err("retry"))

    # 4) ResolvePhone — flood yo‘q bo‘lsa HAMMASINI oxirigacha
    if _under_flood() or import_flood:
        print(
            f"telegram ResolvePhone o'tkazib yuborildi flood={_flood_remaining():.0f}s "
            f"pending={len(missed)}",
            flush=True,
        )
        return found

    for idx, (row, digits) in enumerate(missed, 1):
        if not client.is_connected():
            break
        if _under_flood():
            print(
                f"telegram qidiruv to'xtadi: flood cooldown qoldi={len(missed)-idx+1}",
                flush=True,
            )
            break
        try:
            meta2 = await _resolve_phone(client, digits)
            err = str(meta2.get("error") or "").lower()
            if "flood" in err or _under_flood():
                print(
                    f"telegram ResolvePhone flood meta qoldi={len(missed)-idx+1}",
                    flush=True,
                )
                break
            if meta2.get("ok") and meta2.get("user") is not None:
                await _ensure_saved_contact(
                    client,
                    meta2["user"],
                    digits,
                    str(getattr(row, "name", "") or ""),
                )
                await _save_found(row, meta2["user"], digits)
            elif meta2.get("status") == "no_telegram":
                clean = {
                    k: v
                    for k, v in meta2.items()
                    if k not in ("user", "_privacy", "_imported")
                }
                await apply_telegram_meta(row, clean)
                print(f"telegram yo‘q {row.name}", flush=True)
            else:
                clean = {
                    k: v
                    for k, v in meta2.items()
                    if k not in ("user", "_privacy", "_imported")
                }
                if clean:
                    await apply_telegram_meta(row, clean)
            if idx % 5 == 0:
                print(
                    f"telegram ResolvePhone progress {idx}/{len(missed)} topildi={found}",
                    flush=True,
                )
        except FloodWaitError as exc:
            wait = int(getattr(exc, "seconds", 0) or 0) + 2
            _note_flood(wait)
            print(f"telegram ResolvePhone flood {wait}s qoldi={len(missed)-idx+1}", flush=True)
            break
        except Exception as exc:
            logger.warning("resolve_for_send qoldiq %s", exc)
            await apply_telegram_meta(row, _meta_err(str(exc)[:120]))
        await asyncio.sleep(RESOLVE_PAUSE_SEC)
    return found


@sync_to_async
def _save_status(debtor: ClientDebtor, status: str) -> None:
    debtor.telegram_status = status
    debtor.save(update_fields=["telegram_status", "updated_at"])


@sync_to_async
def apply_telegram_meta(debtor: ClientDebtor, meta: dict) -> None:
    """Topilgan id saqlanadi. Vaqtincha xato hech qachon «Telegram topilmadi»ga aylanmaydi."""
    status = meta.get("status") or "error"
    new_id = str(meta.get("telegram_id") or "").strip()
    new_hash = str(meta.get("access_hash") or "").strip()
    new_user = str(meta.get("username") or "").strip()
    new_name = str(meta.get("display_name") or "").strip()
    if status == "ok" and new_id:
        debtor.telegram_status = "ok"
        debtor.telegram_id = new_id
        if new_hash:
            debtor.telegram_access_hash = new_hash[:32]
        if new_user:
            debtor.telegram_username = new_user
        if new_name:
            debtor.telegram_name = new_name
    elif status == "no_telegram" and not (debtor.telegram_id or "").strip():
        # Faqat aniq resolve/import «yo‘q» deganida
        debtor.telegram_status = "no_telegram"
        debtor.telegram_id = ""
        debtor.telegram_access_hash = ""
        debtor.telegram_username = ""
        debtor.telegram_name = ""
    elif status == "no_phone" and not (debtor.telegram_id or "").strip():
        debtor.telegram_status = "no_phone"
    elif not (debtor.telegram_id or "").strip():
        # flood/privacy/listener offline — Tekshirilmoqda, keyinroq qayta uriniladi
        debtor.telegram_status = "error"
    debtor.telegram_checked_at = timezone.now()
    debtor.save(
        update_fields=[
            "telegram_status",
            "telegram_id",
            "telegram_access_hash",
            "telegram_username",
            "telegram_name",
            "telegram_checked_at",
            "updated_at",
        ]
    )


@sync_to_async
def _mark_reminded(debtor: ClientDebtor, kind: str) -> None:
    debtor.tg_last_remind_kind = kind
    debtor.tg_last_remind_date = timezone.localdate()
    debtor.save(
        update_fields=["tg_last_remind_kind", "tg_last_remind_date", "updated_at"]
    )


async def resolve_debtors_batch_async(
    debtors: list[ClientDebtor], *, force: bool = False
) -> list[ClientDebtor]:
    need: list[ClientDebtor] = []
    for d in debtors:
        if not (d.phone or "").strip():
            await _save_status(d, "no_phone")
            continue
        checked = d.telegram_checked_at
        fresh = (
            checked
            and (timezone.now() - checked) < timedelta(days=7)
            and d.telegram_status in ("ok", "no_telegram")
        )
        if fresh and not force:
            continue
        need.append(d)

    if not need:
        return debtors

    by_shop: dict[str, list[ClientDebtor]] = {}
    for d in need:
        by_shop.setdefault((d.shop_key or "").strip().lower(), []).append(d)

    # Yangi Telethon client ochilmaydi (AuthKeyDuplicated).
    return debtors


def _peer_from_hash(telegram_id: str, access_hash: str):
    from telethon.tl.types import InputPeerUser

    tid = str(telegram_id or "").strip()
    raw = str(access_hash or "").strip()
    if not tid.isdigit() or not raw.lstrip("-").isdigit():
        return None
    try:
        hashed = int(raw)
    except (TypeError, ValueError):
        return None
    if hashed == 0:
        return None
    return InputPeerUser(int(tid), hashed)


async def _send_by_phone(
    client,
    phone_n: str,
    text: str,
    *,
    prefer_telegram_id: str = "",
    access_hash: str = "",
    username: str = "",
    contact_name: str = "",
) -> dict:
    """
    Telefon → ImportContacts → send_message → DeleteContacts.

    Saqlanmagan raqamlar ham ImportContacts orqali user_id+access_hash
    oladi; yuborib bo‘lgach kontakt o‘chiriladi (ro‘yxat toza qoladi).
    """
    from telethon.errors import PeerFloodError

    if peer_flood_active():
        return {
            "ok": False,
            "error": "PEER_FLOOD: akkaunt spam uchun cheklangan",
            "status": "failed",
            "meta": {},
        }

    digits = _uz_phone_digits(phone_n)
    intl = normalize_phone(phone_n)
    if not digits or not intl:
        logger.warning("normalize_phone skip send: %r", phone_n)
        return {
            "ok": False,
            "error": "Telefon noto‘g‘ri",
            "status": "failed",
            "meta": {},
        }

    sent_db = _load_sent()
    if _sent_today_count(sent_db) >= MAX_PER_DAY:
        return {
            "ok": False,
            "error": f"Kunlik limit ({MAX_PER_DAY}) tugadi",
            "status": "failed",
            "meta": {},
        }

    msg = (text or "").strip()
    if not msg:
        return {
            "ok": False,
            "error": "Matn bo‘sh",
            "status": "failed",
            "meta": {},
        }

    user = None
    meta: dict = {}
    imported_users: list = []
    log_phone = intl

    # 1) Tez yo‘l: username / saqlangan peer (access_hash majburiy)
    uname = str(username or "").strip().lstrip("@")
    if uname:
        try:
            user = await client.get_entity(uname)
            meta = _meta_ok(user)
        except Exception:
            user = None

    direct_peer = _peer_from_hash(prefer_telegram_id, access_hash)
    if user is None and direct_peer is not None:
        try:
            user = await client.get_entity(direct_peer)
            meta = _meta_ok(user)
        except Exception:
            user = None
            # access_hash bor — to‘g‘ridan InputPeerUser bilan urinib ko‘ramiz
            meta = {
                "ok": True,
                "status": "ok",
                "telegram_id": str(prefer_telegram_id).strip(),
                "access_hash": str(access_hash).strip(),
                "username": uname,
                "display_name": ("@" + uname) if uname else "Telegram bor",
                "error": "",
            }

    send_res: dict | None = None
    if user is not None or direct_peer is not None:
        target = user if user is not None else direct_peer
        send_res = await send_one(client, target, msg)
        if send_res.get("ok"):
            clean_meta = {
                k: v
                for k, v in (meta or {}).items()
                if k not in ("user", "_privacy", "_imported")
            }
            if user is not None:
                clean_meta = {
                    k: v
                    for k, v in _meta_ok(user).items()
                    if k not in ("user", "_privacy", "_imported")
                }
            _mark_sent(digits, "sent")
            logger.info(
                "tg send status=sent phone=%s via=peer", log_phone
            )
            await _pause_between_sends()
            return {
                "ok": True,
                "error": "",
                "status": "ok",
                "telegram_id": str(
                    getattr(user, "id", "") or clean_meta.get("telegram_id") or ""
                ),
                "meta": clean_meta,
            }
        if (send_res.get("error") or "").startswith("PEER_FLOOD"):
            save_report(
                [{"phone": log_phone, "reason": "peer_flood", "status": "failed"}]
            )
            return {
                "ok": False,
                "error": send_res.get("error") or "PEER_FLOOD",
                "status": "failed",
                "meta": {},
            }

    # 2) Asosiy yo‘l: ImportContacts (saqlanmagan raqamlar shu yerda ochiladi)
    try:
        found, missing = await import_batch(
            client,
            [intl],
            name_prefix=(contact_name or "Mijoz")[:20] or "Mijoz",
            chunk=SEND_IMPORT_CHUNK,
        )
    except PeerFloodError:
        save_report(
            [{"phone": log_phone, "reason": "peer_flood", "status": "failed"}]
        )
        return {
            "ok": False,
            "error": "PEER_FLOOD: akkaunt spam uchun cheklangan",
            "status": "failed",
            "meta": {},
        }

    user = found.get(digits)
    if user is None:
        status = "not_on_telegram"
        reason = "Telegramda yo‘q"
        save_report([{"phone": log_phone, "reason": reason, "status": status}])
        logger.info("tg send status=%s phone=%s", status, log_phone)
        await _pause_between_sends()
        return {
            "ok": False,
            "error": reason,
            "status": "no_telegram",
            "meta": _meta_no_tg(reason),
        }

    imported_users.append(user)
    meta = _meta_ok(user)
    meta["_imported"] = True
    try:
        send_res = await send_one(client, user, msg)
        if send_res.get("ok"):
            clean_meta = {
                k: v
                for k, v in meta.items()
                if k not in ("user", "_privacy", "_imported")
            }
            _mark_sent(digits, "sent")
            logger.info(
                "tg send status=sent phone=%s via=import", log_phone
            )
            return {
                "ok": True,
                "error": "",
                "status": "ok",
                "telegram_id": str(user.id),
                "meta": clean_meta,
            }
        status = send_res.get("status") or "failed"
        err = send_res.get("error") or "Yuborilmadi"
        save_report([{"phone": log_phone, "reason": err, "status": status}])
        logger.info(
            "tg send status=%s phone=%s err=%s", status, log_phone, err[:120]
        )
        return {
            "ok": False,
            "error": err,
            "status": status if status != "sent" else "error",
            "meta": {
                k: v
                for k, v in meta.items()
                if k not in ("user", "_privacy", "_imported")
            },
        }
    finally:
        # Kontaktlar toza qolsin
        try:
            await cleanup_contacts(client, imported_users)
        except Exception:
            logger.warning("cleanup_contacts failed", exc_info=True)
        await _pause_between_sends()


async def send_jobs_by_phone_async(
    jobs: list[tuple[ClientDebtor, str, str]],
) -> list[dict]:
    """jobs: [(debtor, kind, text), ...] — har biri raqam orqali."""
    if not jobs:
        return []
    by_shop: dict[str, list[tuple[ClientDebtor, str, str]]] = {}
    for job in jobs:
        by_shop.setdefault((job[0].shop_key or "").strip().lower(), []).append(job)

    out: list[dict] = []
    for shop, shop_jobs in by_shop.items():
        if not await sync_to_async(telethon_configured)(shop):
            for debtor, _kind, _text in shop_jobs:
                out.append(
                    {
                        "ok": False,
                        "error": "Telethon sozlanmagan",
                        "debtor_id": debtor.pk,
                        "name": debtor.name,
                    }
                )
            continue
        for debtor, kind, text in shop_jobs:
            res = await sync_to_async(enqueue_text_by_phone)(debtor, text)
            if res.get("ok"):
                await _mark_reminded(debtor, kind)
            out.append(
                {
                    "ok": bool(res.get("ok")),
                    "error": res.get("error") or "",
                    "queued": bool(res.get("queued")),
                    "debtor_id": debtor.pk,
                    "name": debtor.name,
                }
            )
    return out


def resolve_debtors_batch(
    debtors: Iterable[ClientDebtor], *, force: bool = False
) -> list[ClientDebtor]:
    rows = list(debtors)
    return _run(resolve_debtors_batch_async(rows, force=force), timeout=3600)


def send_text_by_phone(
    phone: str, text: str, *, debtor: ClientDebtor | None = None
) -> dict[str, Any]:
    """Listener orqali yuboradi — yangi Telethon client ochilmaydi."""
    shop_key = (getattr(debtor, "shop_key", "") or "") if debtor is not None else ""
    if not telethon_configured(shop_key or None):
        return {"ok": False, "error": "Telethon sozlanmagan"}
    phone_n = devsms.normalize_phone(phone)
    if not phone_n:
        return {"ok": False, "error": "Telefon yo‘q"}
    msg = (text or "").strip()
    if not msg:
        return {"ok": False, "error": "Matn bo‘sh"}
    if debtor is not None:
        return enqueue_text_by_phone(debtor, msg)
    from .tg_outbox import write_job
    from .tg_send_local import send_via_listener

    job = {
        "type": "dm",
        "shop": (shop_key or "").strip().lower(),
        "phone": phone_n,
        "telegram_id": "",
        "text": msg,
    }
    res = send_via_listener(job, timeout=40)
    if res.get("ok"):
        return res
    write_job(job)
    return {"ok": False, "queued": True, "error": res.get("error") or "navbatda"}


_GROUP_LINK_PRIVATE = re.compile(
    r"^(?:https?://)?(?:www\.)?t(?:elegram)?\.me/c/(\d+)(?:/(\d+))?(?:/(\d+))?/?(?:\?.*)?$",
    re.IGNORECASE,
)
_GROUP_LINK_PUBLIC = re.compile(
    r"^(?:https?://)?(?:www\.)?t(?:elegram)?\.me/([A-Za-z][A-Za-z0-9_]{3,})(?:/(\d+))?(?:/(\d+))?/?(?:\?.*)?$",
    re.IGNORECASE,
)
_RESERVED_TG_PATHS = {"c", "s", "joinchat", "share", "addstickers", "proxy", "socks", "iv"}


def parse_group_link(link: str) -> dict | None:
    """
    https://t.me/c/4446533637/3 → {"chat": 4446533637, "topic": 3, ...}
    https://t.me/guruh/5       → {"chat": "guruh", "topic": 5, ...}
    """
    s = (link or "").strip()
    m = _GROUP_LINK_PRIVATE.match(s)
    if m:
        cid, a, _b = m.groups()
        topic = int(a) if a else None
        norm = f"https://t.me/c/{cid}" + (f"/{topic}" if topic else "")
        return {"chat": int(cid), "topic": topic, "normalized": norm}
    m = _GROUP_LINK_PUBLIC.match(s)
    if m:
        username, a, _b = m.groups()
        if username.lower() in _RESERVED_TG_PATHS:
            return None
        topic = int(a) if a else None
        norm = f"https://t.me/{username}" + (f"/{topic}" if topic else "")
        return {"chat": username, "topic": topic, "normalized": norm}
    return None


async def _resolve_group_entity(client, info: dict):
    from telethon.tl.types import PeerChannel

    chat = info["chat"]
    if isinstance(chat, int):
        candidates: list = [PeerChannel(chat), int(f"-100{chat}"), chat]
    else:
        candidates = [chat]
    last: Exception | None = None
    for target in candidates:
        try:
            return await client.get_entity(target)
        except Exception as exc:
            last = exc
    try:
        await client.get_dialogs(limit=800)
    except Exception as exc:
        last = exc
    for target in candidates:
        try:
            return await client.get_entity(target)
        except Exception as exc:
            last = exc
    raise last or RuntimeError("Guruh topilmadi")


def _sent_topic_id(msg) -> int | None:
    rt = getattr(msg, "reply_to", None)
    if not rt:
        return None
    top = getattr(rt, "reply_to_top_id", None) or getattr(rt, "reply_to_msg_id", None)
    try:
        return int(top) if top else None
    except (TypeError, ValueError):
        return None


async def send_group_on_client(client, link: str, text: str) -> dict[str, Any]:
    info = parse_group_link(link)
    if not info:
        return {"ok": False, "error": "Telegram havola noto‘g‘ri"}
    try:
        entity = await _resolve_group_entity(client, info)
    except Exception as exc:
        logger.exception("guruh entity topilmadi")
        return {"ok": False, "error": f"Guruh topilmadi: {exc}"[:220]}
    topic = info.get("topic")
    base: dict[str, Any] = {"parse_mode": "html", "link_preview": False}

    async def _try_send(**extra):
        kw = {**base, **extra}
        try:
            return await client.send_message(entity, text, **kw)
        except TypeError:
            kw.pop("top_msg_id", None)
            return await client.send_message(entity, text, **kw)

    title = getattr(entity, "title", "") or ""
    if topic:
        tid = int(topic)
        variants: list[dict[str, Any]] = []
        try:
            from telethon.tl.types import InputReplyToMessage

            try:
                variants.append(
                    {
                        "reply_to": InputReplyToMessage(
                            reply_to_msg_id=tid, top_msg_id=tid
                        )
                    }
                )
            except TypeError:
                variants.append(
                    {"reply_to": InputReplyToMessage(reply_to_msg_id=tid)}
                )
        except Exception:
            pass
        variants.append({"reply_to": tid, "top_msg_id": tid})
        variants.append({"reply_to": tid})
        last_err = "Mavzuga yozilmadi"
        for extra in variants:
            try:
                msg = await _try_send(**extra)
            except Exception as exc:
                last_err = str(exc)[:200]
                logger.warning(
                    "guruh topic send fail title=%s topic=%s err=%s",
                    title,
                    tid,
                    exc,
                )
                continue
            landed = _sent_topic_id(msg)
            logger.info(
                "guruh yuborildi title=%s want_topic=%s landed=%s",
                title,
                tid,
                landed,
            )
            return {
                "ok": True,
                "message_id": getattr(msg, "id", None),
                "title": title,
                "topic": tid,
                "landed_topic": landed,
            }
        return {
            "ok": False,
            "error": f"Mavzu {tid} ga yozilmadi: {last_err}",
        }

    try:
        msg = await _try_send()
    except Exception as exc:
        logger.warning("guruh send fail title=%s err=%s", title, exc)
        return {"ok": False, "error": str(exc)[:200]}
    return {
        "ok": True,
        "message_id": getattr(msg, "id", None),
        "title": title,
        "topic": None,
    }


async def _send_group_async(link: str, text: str, shop_key: str = "") -> dict[str, Any]:
    client = await _client(shop_key or None)
    try:
        return await send_group_on_client(client, link, text)
    except Exception as exc:
        logger.exception("send_group_async failed shop=%s", shop_key)
        return {"ok": False, "error": str(exc)[:200]}
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


def send_group_message(
    link: str, text: str, *, timeout: int = 60, shop_key: str = ""
) -> dict[str, Any]:
    """Avval listener (tez), bo‘lmasa navbat — xabar yo‘qolmasin."""
    if not telethon_configured(shop_key or None):
        return {"ok": False, "error": "Telethon sozlanmagan"}
    if not (text or "").strip():
        return {"ok": False, "error": "Matn bo‘sh"}
    if not parse_group_link(link):
        return {"ok": False, "error": "Telegram havola noto‘g‘ri"}
    from .tg_send_local import send_via_listener

    job = {
        "type": "group",
        "shop": (shop_key or "").strip().lower(),
        "link": link,
        "text": text,
    }
    res = send_via_listener(job, timeout=min(12, timeout))
    if res.get("ok"):
        return res
    enqueue_group_message(link, text, shop_key)
    return {
        "ok": True,
        "queued": True,
        "error": res.get("error") or "",
    }


def enqueue_group_message(link: str, text: str, shop_key: str = "") -> None:
    """Listener jarayoniga yozadi — gunicorn sessionni ikkinchi marta ochmasin."""
    from .tg_outbox import write_job

    write_job(
        {
            "type": "group",
            "shop": (shop_key or "").strip().lower(),
            "link": link,
            "text": text,
        }
    )


def enqueue_text_by_phone(
    debtor: ClientDebtor, text: str, *, wait_listener: bool = True
) -> dict:
    """
    Qarz DM: peer bor bo‘lsa qisqa kutadi; yo‘q / wait_listener=False —
    darhol outbox (SMS kutmasin, TG fonida).
    """
    if debtor is None or not (text or "").strip():
        return {"ok": False, "error": "Matn yoki mijoz yo‘q"}
    shop = (getattr(debtor, "shop_key", "") or "").strip().lower()
    if is_usmon_family(shop):
        shop = "usmon"
    phone_n = _uz_phone_digits(getattr(debtor, "phone", "") or "")
    if not phone_n:
        return {
            "ok": False,
            "error": "Telefon noto‘g‘ri — 9 xona yoki 998XXXXXXXXX yozing",
        }
    job = {
        "type": "dm",
        "shop": shop,
        "phone": phone_n,  # doim 998XXXXXXXXX — +998 bilan qidiriladi
        "debtor_id": int(debtor.pk),
        "telegram_id": str(getattr(debtor, "telegram_id", "") or ""),
        "telegram_access_hash": str(getattr(debtor, "telegram_access_hash", "") or ""),
        "telegram_username": str(getattr(debtor, "telegram_username", "") or ""),
        "contact_name": str(getattr(debtor, "name", "") or "")[:32],
        "text": (text or "").strip(),
    }
    from .tg_outbox import write_job
    from .tg_send_local import send_via_listener

    has_peer = bool(job["telegram_id"] and job["telegram_access_hash"])
    # TG topilmagan / SMS yo‘lida — listener kutmasdan navbat
    if not wait_listener or not has_peer:
        write_job(job)
        logger.info(
            "Telegram DM navbatga (tez) shop=%s phone=%s peer=%s",
            job["shop"],
            job["phone"],
            int(has_peer),
        )
        return {
            "ok": True,
            "queued": True,
            "channel": "telegram",
            "fast_queue": True,
        }

    res = send_via_listener(job, timeout=4)
    if res.get("ok"):
        logger.info(
            "Telegram DM ketdi shop=%s phone=%s",
            job["shop"],
            job["phone"],
        )
        return {**res, "ok": True, "queued": False, "channel": "telegram"}

    if res.get("timeout"):
        write_job(job)
        logger.warning(
            "Telegram DM listener timeout shop=%s phone=%s — navbatda",
            job["shop"],
            job["phone"],
        )
        return {
            "ok": True,
            "queued": True,
            "channel": "telegram",
            "listener_timeout": True,
        }

    write_job(job)
    logger.warning(
        "Telegram DM navbatga shop=%s phone=%s err=%s",
        job["shop"],
        job["phone"],
        (res.get("error") or "")[:160],
    )
    return {
        "ok": True,
        "queued": True,
        "channel": "telegram",
        "listener_error": (res.get("error") or "")[:200],
    }


def ensure_telegram_resolved(debtor: ClientDebtor, *, force: bool = False) -> ClientDebtor:
    resolve_debtors_batch([debtor], force=force)
    debtor.refresh_from_db()
    return debtor


def telegram_display(debtor: ClientDebtor) -> str:
    st = debtor.telegram_status or ""
    if st == "ok":
        if debtor.telegram_username:
            return "@" + debtor.telegram_username.lstrip("@")
        if debtor.telegram_name and debtor.telegram_name.lower() not in PLACEHOLDER_NAMES:
            if "tezpos" not in debtor.telegram_name.lower():
                return debtor.telegram_name
        return "Telegram bor"
    if st == "no_telegram":
        return "Telegram topilmadi"
    if st == "no_phone":
        return "Telefon yo‘q"
    if st == "error":
        # popular/privacy — hali bor bo‘lishi mumkin, yolg‘on «topilmadi» yo‘q
        return "Tekshirilmoqda"
    return "Tekshirilmagan"


def send_debt_reminder(debtor: ClientDebtor, kind: str) -> dict[str, Any]:
    bal = debtor.balance()
    if bal <= 0 or not debtor.due_date:
        return {"ok": False, "skipped": True, "error": "Qarz yoki sana yo‘q"}
    overdue_days = max(0, (timezone.localdate() - debtor.due_date).days)
    text = build_reminder_text(
        kind=kind,
        shop=_shop_template_label(debtor.shop_key),
        amount=bal,
        due=debtor.due_date,
        overdue_days=overdue_days,
    )
    results = _run(send_jobs_by_phone_async([(debtor, kind, text)]))
    res = results[0] if results else {"ok": False, "error": "Yuborilmadi"}
    debtor.refresh_from_db()
    res["display"] = telegram_display(debtor)
    res["text_preview"] = text[:120]
    return res


def send_debt_reminders_batch(jobs: list[tuple[ClientDebtor, str]]) -> list[dict]:
    """jobs: [(debtor, kind), ...] — har safar raqam bilan qidirib yuboradi."""
    prepared: list[tuple[ClientDebtor, str, str]] = []
    for debtor, kind in jobs:
        bal = debtor.balance()
        if bal <= 0 or (kind != KIND_BALANCE and not debtor.due_date):
            continue
        overdue_days = (
            max(0, (timezone.localdate() - debtor.due_date).days)
            if debtor.due_date
            else 0
        )
        text = build_reminder_text(
            kind=kind,
            shop=_shop_template_label(debtor.shop_key),
            amount=bal,
            due=debtor.due_date,
            overdue_days=overdue_days,
        )
        prepared.append((debtor, kind, text))

    return _run(send_jobs_by_phone_async(prepared), timeout=3600)
