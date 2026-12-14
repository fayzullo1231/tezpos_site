"""Mijoz qarzlari + DevSMS shablon."""

from __future__ import annotations

import html
import json
import logging
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation

import time

logger = logging.getLogger(__name__)

from django.contrib.auth.decorators import login_required
from django.db import OperationalError, transaction
from django.db.models import Count, DecimalField, Sum, Value
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

# 0017 migratsiyasi bo‘lmasa ham ro‘yxat ochilsin
_REMIND_DEFER = (
    "remind_weekdays",
    "remind_overdue_days",
    "remind_soon",
    "remind_due_today",
)


def _tpl_qs():
    """DebtSmsTemplate — remind ustunlari yo‘q bo‘lsa ham SELECT ishlasin."""
    return DebtSmsTemplate.objects.defer(*_REMIND_DEFER)

from . import devsms, tezpos_api
from .auth_views import SESSION_DISPLAY, SESSION_SERVER
from .models import ClientDebtor, ClientDebtorLedger, DebtSmsTemplate, TenantProfile
from .telethon_debt import (
    enqueue_group_message,
    enqueue_text_by_phone,
    ensure_telegram_resolved,
    is_usmon_family,
    parse_group_link,
    related_debt_shops,
    send_group_message,
    telethon_configured,
    telethon_public_status,
    uses_shared_telethon,
)


def _group_notice_text(debtor: ClientDebtor, entry: ClientDebtorLedger, bal) -> str:
    def esc(s):
        return html.escape(s, quote=False)

    add = entry.kind == ClientDebtorLedger.KIND_ADD
    amt = _fmt_money(abs(entry.amount))
    try:
        b = Decimal(str(bal or 0))
    except (InvalidOperation, TypeError, ValueError):
        b = Decimal("0")
    if b < 0:
        bal_line = f"🟢 Qoldiq: <b>+{_fmt_money(abs(b))}</b> so‘m"
    elif b > 0:
        bal_line = f"🔴 Qoldiq: <b>{_fmt_money(b)}</b> so‘m"
    else:
        bal_line = "Qoldiq: <b>0</b> so‘m"
    if add:
        head = f"🔴 Qarz: <b>{amt}</b> so‘m"
    else:
        head = f"🟢 To‘lov: <b>{amt}</b> so‘m"
    lines = [f"<b>{esc(debtor.name)}</b>", head, bal_line]
    if (entry.note or "").strip():
        lines.append(f"Izoh: {esc(entry.note.strip())}")
    lines.append(_fmt_dt(entry.created_at))
    return "\n".join(lines)


def debt_group_link(shop: str) -> str:
    keys = related_debt_shops(shop)
    if not keys:
        return ""
    rows = DebtSmsTemplate.objects.filter(shop_key__in=keys).values_list(
        "shop_key", "telegram_group_link"
    )
    by = {
        str(k or "").strip().lower(): (v or "").strip() for k, v in rows
    }
    for key in keys:
        link = by.get(key, "")
        if link and parse_group_link(link):
            return link
    return ""


def debtors_summary_chunks(shop: str, limit: int = 3800) -> list[str]:
    """Birinchi qator — sof jami, keyin har bir qarzdor (ortiqcha to‘lov +summa)."""
    rows = [r for r in _debtors_qs(shop) if Decimal(str(r.bal or 0)) != 0]
    rows.sort(key=lambda r: r.pk)
    total = sum((Decimal(str(r.bal or 0)) for r in rows), Decimal("0"))
    lines = []
    for r in rows:
        bal = Decimal(str(r.bal or 0))
        amt = f"+{_fmt_money(abs(bal))}" if bal < 0 else _fmt_money(bal)
        lines.append(f"{html.escape(r.name, quote=False)}  {amt}")
    chunks: list[str] = []
    cur = f"<b>{_fmt_money(total)}</b>"
    for line in lines:
        if len(cur) + len(line) + 1 > limit:
            chunks.append(cur)
            cur = line
        else:
            cur += "\n" + line
    chunks.append(cur)
    return chunks


def send_shift_debt_summary(shop: str, shift_id: str) -> dict:
    """Smena yopilganda guruhga qarzdorlar ro‘yxati — har smenaga bir marta."""
    shop = (shop or "").strip().lower()
    key = str(shift_id or "").strip()
    link = debt_group_link(shop)
    if not key or not link or not telethon_configured(shop):
        return {"ok": False, "skipped": True}
    with transaction.atomic():
        row = DebtSmsTemplate.objects.select_for_update().filter(shop_key=shop).first()
        if row is None:
            return {"ok": False, "skipped": True}
        sent = dict(row.group_notified or {})
        if key in sent:
            return {"ok": True, "duplicate": True}
        sent[key] = timezone.now().isoformat()
        if len(sent) > 60:
            sent = dict(sorted(sent.items(), key=lambda x: x[1])[-40:])
        row.group_notified = sent
        row.save(update_fields=["group_notified"])

    err = ""
    for chunk in debtors_summary_chunks(shop):
        res = send_group_message(link, chunk, shop_key=shop)
        if not res.get("ok"):
            err = str(res.get("error") or "yuborilmadi")
            break
    if err:
        with transaction.atomic():
            row = DebtSmsTemplate.objects.select_for_update().filter(shop_key=shop).first()
            if row is not None:
                sent = dict(row.group_notified or {})
                sent.pop(key, None)
                row.group_notified = sent
                row.save(update_fields=["group_notified"])
        return {"ok": False, "error": err}
    return {"ok": True}


def _notify_group(shop: str, debtor: ClientDebtor, entry: ClientDebtorLedger | None) -> None:
    """Qarz qo‘shilsa/ayirilsa — Shablonda saqlangan Telegram guruhga."""
    if entry is None:
        return
    try:
        link = debt_group_link(shop)
        if not link:
            return
        if not telethon_configured(shop):
            logger.warning("Guruh xabari: userbot sozlanmagan shop=%s", shop)
            return
        text = _group_notice_text(debtor, entry, debtor.balance())

        def _go(l=link, t=text, s=shop):
            res = send_group_message(l, t, shop_key=s)
            if res.get("ok"):
                logger.info("Guruhga qarz xabari ketdi shop=%s", s)
            else:
                logger.warning(
                    "Guruhga qarz xabari xato shop=%s err=%s queued=%s",
                    s,
                    res.get("error"),
                    res.get("queued"),
                )

        if transaction.get_connection().in_atomic_block:
            transaction.on_commit(_go)
        else:
            _go()
    except Exception:
        logger.exception("Guruhga qarz xabari yozilmadi shop=%s", shop)


def _maybe_resolve_telegram(row: ClientDebtor) -> None:
    try:
        if not (row.phone or "").strip():
            return
        # Faqat hali tekshirilmaganlar — FloodWait dan saqlanish
        if row.telegram_checked_at and row.telegram_status in (
            "ok",
            "no_telegram",
            "no_phone",
        ):
            return
        ensure_telegram_resolved(row, force=False)
    except Exception:
        pass


def shop_blocks_devsms(shop: str) -> bool:
    """Usmon / Importproduct: DevSMS yo‘q, qarz xabari faqat Komron userboti."""
    return is_usmon_family(shop)


def shop_devsms_on(shop: str) -> bool:
    """Faqat kuloloptomuz. Boshqa serverlar o‘z holicha qoladi."""
    return (shop or "").strip().lower() == "kuloloptomuz"


def _kulol_sms_label() -> str:
    """Eskizda tasdiqlangan Kulol Optom sarlavhasi. Boshqa do‘kon yozuvi o‘zgarmaydi."""
    row = (
        DebtSmsTemplate.objects.filter(shop_key="kuloloptom")
        .only("shop_label")
        .first()
    )
    label = ((row.shop_label if row else "") or "").strip()
    return label or "Kulol Optom"


def _force_sms_head(text: str, head: str) -> str:
    lines = (text or "").split("\n")
    for i, ln in enumerate(lines):
        if ln.strip():
            lines[i] = head
            return "\n".join(lines)
    return head


def _sms_enabled_for(shop: str) -> bool:
    shop = (shop or "").strip().lower()
    if not shop or shop_blocks_devsms(shop):
        return False
    if not devsms.resolve_token():
        return False
    if shop_devsms_on(shop) or uses_shared_telethon(shop):
        DebtSmsTemplate.objects.filter(shop_key=shop, sms_enabled=False).update(
            sms_enabled=True
        )
        return True
    return bool(
        DebtSmsTemplate.objects.filter(shop_key=shop, sms_enabled=True).exists()
    )


def _deliver_debt_notice(
    debtor: ClientDebtor, text: str, *, allow_sms: bool | None = None
) -> dict:
    """
    Avval DevSMS (tez), keyin Telegram navbat (TG topilmasa ham SMS kutmaydi).
    """
    msg = (text or "").strip()
    if not msg:
        return {"ok": False, "error": "Matn bo‘sh", "channel": "none"}
    if not (debtor.phone or "").strip():
        return {"ok": False, "error": "Telefon yo‘q", "channel": "none"}
    phone_n = devsms.normalize_phone(debtor.phone)
    if not phone_n:
        return {
            "ok": False,
            "error": "Telefon noto‘g‘ri — 998XXXXXXXXX (12 xona) yozing",
            "channel": "none",
        }
    # Saqlangan qisqa/noto‘g‘ri raqamni to‘g‘rilab qo‘yamiz
    if str(debtor.phone or "").strip() != phone_n:
        try:
            debtor.phone = phone_n
            debtor.save(update_fields=["phone", "updated_at"])
        except Exception:
            pass

    shop = (getattr(debtor, "shop_key", "") or "").strip().lower()
    if allow_sms is None:
        allow_sms = _sms_enabled_for(shop)

    sms: dict = {"ok": False, "skipped": True}
    sms_ok = False
    sms_err = ""
    if allow_sms and _sms_enabled_for(shop):
        try:
            sms = devsms.send_dev_sms(
                phone=debtor.phone,
                message=devsms.to_approved_sms(msg),
            )
            sms_ok = bool(sms.get("ok"))
            sms_err = "" if sms_ok else str(sms.get("error") or "SMS yuborilmadi")
            if not sms_ok:
                logger.warning(
                    "DevSMS xato shop=%s phone=%s err=%s",
                    shop,
                    debtor.phone,
                    sms_err,
                )
        except Exception as exc:
            logger.exception("DevSMS yuborilmadi shop=%s", shop)
            sms = {"ok": False, "error": str(exc)[:200]}
            sms_err = str(exc)[:200]
    else:
        sms = {"ok": False, "skipped": True, "error": ""}

    tg_ok = False
    tg_queued = False
    tg_err = ""
    tg_id = ""
    # TG alohida — topilmasa SMS allaqachon ketgan; navbatga tez yoziladi
    if telethon_configured(shop) or shop_blocks_devsms(shop):
        try:
            tg_res = enqueue_text_by_phone(debtor, msg, wait_listener=False)
            tg_queued = bool(tg_res.get("queued"))
            tg_ok = bool(tg_res.get("ok") or tg_queued)
            tg_err = "" if tg_ok else str(tg_res.get("error") or "Telegram yuborilmadi")
        except Exception as exc:
            logger.warning("Telegram yuborilmadi: %s", exc)
            tg_err = str(exc)[:200]
    else:
        tg_err = "Telethon sozlanmagan"

    if tg_ok and sms_ok:
        channel = "both"
    elif tg_ok:
        channel = "telegram"
    elif sms_ok:
        channel = "sms"
    else:
        channel = "none"

    ok = tg_ok or sms_ok
    err_parts = []
    if not tg_ok and tg_err:
        err_parts.append("TG: " + tg_err)
    if not sms_ok and sms_err:
        err_parts.append("SMS: " + sms_err)

    return {
        "ok": ok,
        "queued": bool(tg_queued or sms.get("queued")),
        "channel": channel,
        "telegram_ok": tg_ok,
        "sms_ok": sms_ok,
        "telegram_id": tg_id,
        "telegram_error": tg_err,
        "sms_error": sms_err,
        "error": "" if ok else (" | ".join(err_parts) or ""),
        "id": sms.get("id") if isinstance(sms, dict) else None,
    }


def _normalize_ledger_items(raw) -> list[dict]:
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    for it in raw[:40]:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or it.get("product") or "").strip()[:180]
        if not name:
            continue
        qty = it.get("qty")
        if qty in (None, ""):
            qty = it.get("quantity")
        price = it.get("price") if it.get("price") not in (None, "") else it.get("unit_price")
        total = it.get("total") if it.get("total") not in (None, "") else it.get("sum")
        row = {"name": name}
        if qty not in (None, ""):
            row["qty"] = qty
            row["quantity"] = qty
        if price not in (None, ""):
            row["price"] = price
        if total not in (None, ""):
            row["total"] = total
        out.append(row)
    return out


def _chek_ref_from_note(note: str) -> str:
    m = re.search(r"(?i)(?:chek|чек)\s*[:#№]?\s*(\d+)", str(note or ""))
    return m.group(1) if m else ""


def _fetch_sale_check_items(shop: str, ref: str) -> list[dict]:
    ref = str(ref or "").strip()
    shop = (shop or "").strip().lower()
    if not ref or not shop:
        return []
    try:
        data = tezpos_api.api_request(
            "GET",
            f"/api/public/check/{shop}/{ref}/",
            timeout=8,
        )
    except Exception:
        data = None
    if not isinstance(data, dict):
        return []
    return _normalize_ledger_items(data.get("items"))


def _resolve_sale_items(
    shop: str, body: dict, note: str, *, fetch_remote: bool = False
) -> tuple[list[dict], str]:
    items = _normalize_ledger_items((body or {}).get("items"))
    ref = str(
        (body or {}).get("sale_ref")
        or (body or {}).get("receipt_number")
        or ""
    ).strip()
    if not ref:
        ref = _chek_ref_from_note(note)
    link = str((body or {}).get("check_link") or "").strip()
    # Yuborishni to‘xtatmaslik: backend chekni so‘ramaymiz (timeout/500)
    if fetch_remote and not items and ref:
        items = _fetch_sale_check_items(shop, ref)
    if not link and ref:
        link = f"https://tez-pos.uz/check/{shop}/{ref}/"
    return items, link


def _attach_entry_items(shop: str, entry: ClientDebtorLedger, body: dict, note: str) -> tuple[list[dict], str]:
    try:
        items, link = _resolve_sale_items(shop, body or {}, note, fetch_remote=False)
        if items:
            try:
                entry.items = items
                entry.save(update_fields=["items"])
            except Exception:
                logger.warning("ledger items saqlanmadi shop=%s", shop, exc_info=True)
        return items, link
    except Exception:
        logger.exception("attach items xato shop=%s", shop)
        return [], ""


def _ready_text(body: dict | None) -> str:
    return str(
        (body or {}).get("message")
        or (body or {}).get("sms_text")
        or (body or {}).get("text")
        or ""
    ).strip()


def _maybe_deliver_personal(
    *,
    shop: str,
    debtor: ClientDebtor,
    amount,
    balance,
    name: str,
    note: str,
    check_url: str,
    request,
    kind: str,
    tenant: TenantProfile | None = None,
    send_sms: bool = False,
    entry: ClientDebtorLedger | None = None,
    items=None,
    ready_text: str = "",
) -> dict | None:
    """Userbot orqali raqamga Dev SMS shabloni; SMS faqat sayt yoqiq bo‘lsa."""
    if not (debtor.phone or "").strip():
        return {"ok": False, "error": "Telefon yo‘q", "channel": "none"}
    if shop_blocks_devsms(shop):
        allow_sms = False
    elif shop_devsms_on(shop):
        # kuloloptomuz — Dev SMS
        allow_sms = _sms_enabled_for(shop)
    elif uses_shared_telethon(shop):
        # kuloloptom / kuloloptom-2 — Telegram + DevSMS (token bo‘lsa)
        allow_sms = _sms_enabled_for(shop)
    else:
        allow_sms = bool(send_sms) and _sms_enabled_for(shop)
    allow_tg = telethon_configured(shop) or shop_blocks_devsms(shop)
    if not allow_sms and not allow_tg:
        _maybe_resolve_telegram(debtor)
        return None
    try:
        raw_items = items
        if raw_items is None:
            try:
                raw_items = list(getattr(entry, "items", None) or [])
            except Exception:
                raw_items = []
        raw_items = _normalize_ledger_items(raw_items)
        tpl = _get_or_create_template(shop, tenant)
        # Usmon: mahsulot ro‘yxati faqat ochiladigan chekda
        usmon = shop_blocks_devsms(shop)
        msg_items = [] if usmon else raw_items
        text = "" if usmon else (ready_text or "").strip()
        if not text:
            text = _render_sms(
                tpl,
                amount=amount,
                balance=balance,
                name=name,
                note=note,
                check_link=check_url,
                request=request,
                kind=kind,
                due=getattr(debtor, "due_date", None),
                items=msg_items,
            )
        elif msg_items:
            item_block = devsms._format_item_lines(msg_items)
            if item_block and item_block not in text:
                lines = text.split("\n")
                out = []
                inserted = False
                for ln in lines:
                    if not inserted and ln.startswith("Qarz:"):
                        out.extend([item_block, "", ln])
                        inserted = True
                    else:
                        out.append(ln)
                text = "\n".join(out if inserted else lines + ["", item_block])
        if shop_devsms_on(shop) or uses_shared_telethon(shop):
            text = _force_sms_head(text, _kulol_sms_label())
        if len(text) > 3900:
            text = text[:3890] + "\n…"
        logger.info(
            "Qarz xabari: shop=%s phone=%s tg=%s sms=%s items=%s",
            shop,
            debtor.phone,
            allow_tg,
            allow_sms,
            len(raw_items or []),
        )
        res = _deliver_debt_notice(debtor, text, allow_sms=allow_sms)
        if (res.get("ok") or res.get("queued")) and entry is not None:
            try:
                entry.sms_sent = True
                entry.save(update_fields=["sms_sent"])
            except Exception:
                pass
        return res
    except Exception:
        logger.exception("qarz xabari yuborilmadi shop=%s", shop)
        return {"ok": False, "error": "Xabar yuborilmadi", "channel": "none"}


def _shop(request) -> str:
    server = (request.session.get(SESSION_SERVER) or "").strip()
    if server:
        return server.lower()
    return f"user:{request.user.pk}"


def _dec(value, default="0") -> Decimal:
    """'+100 000' → -100000 (biz mijozga qarzdormiz); aks holda oddiy Decimal."""
    raw = str(value if value is not None else default).strip().replace(" ", "").replace(",", ".")
    if not raw:
        raw = str(default)
    credit = raw.startswith("+")
    if credit:
        raw = raw[1:] or "0"
    try:
        n = Decimal(raw).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        try:
            n = Decimal(str(default)).quantize(Decimal("0.01"))
        except (InvalidOperation, TypeError, ValueError):
            n = Decimal("0.00")
    if credit and n > 0:
        return -abs(n)
    return n


def _fmt_money(n) -> str:
    """Manfiy → '-5 000', musbat qarz → '5 000' (minussiz)."""
    try:
        v = float(n or 0)
    except (TypeError, ValueError):
        v = 0.0
    sign = "-" if v < 0 else ""
    return f"{sign}{abs(v):,.0f}".replace(",", " ")


def _fmt_dt(dt) -> str:
    if not dt:
        return ""
    return timezone.localtime(dt).strftime("%d.%m.%Y %H:%M")


def _parse_due_date(value):
    """'2026-09-11' yoki '11.09.2026' → date | None."""
    if value is None or value == "":
        return None
    if hasattr(value, "year") and hasattr(value, "month"):
        return value
    s = str(value).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    return None


def _due_meta(due) -> dict:
    """
    Rang:
      yashil — qaytarish kunigacha (shu kun ham)
      ko'k   — 1 kun oldin
      sariq  — kun o'tgach (1–2 kun)
      qizil  — 3+ kun o'tgach
    """
    if not due:
        return {
            "due_date": "",
            "due_date_display": "",
            "due_status": "",
            "due_tone": "",
        }
    today = timezone.localdate()
    delta = (due - today).days
    if delta > 1:
        tone, status = "green", "ok"
    elif delta == 1:
        tone, status = "blue", "soon"
    elif delta >= 0:
        tone, status = "green", "due_today"
    elif delta > -3:
        tone, status = "yellow", "overdue"
    else:
        tone, status = "red", "critical"
    return {
        "due_date": due.isoformat(),
        "due_date_display": due.strftime("%d.%m.%Y"),
        "due_status": status,
        "due_tone": tone,
    }


def _apply_due_date(row: ClientDebtor, body: dict, *, kind: str | None = None) -> None:
    """Qarz qo'shilganda due_date yangilanadi; balans 0 bo'lsa tozalanadi."""
    if "due_date" in body or "qaytarish_sanasi" in body:
        raw = body.get("due_date", body.get("qaytarish_sanasi"))
        parsed = _parse_due_date(raw)
        row.due_date = parsed
        row.save(update_fields=["due_date", "updated_at"])
        return
    if kind == ClientDebtorLedger.KIND_SUB:
        bal = row.balance()
        if bal <= 0 and row.due_date:
            row.due_date = None
            row.save(update_fields=["due_date", "updated_at"])


def _tenant(request):
    tenant, _ = TenantProfile.objects.get_or_create(
        user=request.user,
        defaults={"business_name": request.user.get_full_name() or request.user.username},
    )
    return tenant


IMPORT_PRODUCT_LABEL = "Import Product"
_WEAK_SHOP_LABELS = frozenset(
    {"", "tezpos", "product", "produkt", "продукт", "import", "usmon"}
)


def _default_shop_label(shop: str, tenant: TenantProfile | None = None) -> str:
    if is_usmon_family(shop):
        return IMPORT_PRODUCT_LABEL
    if shop_devsms_on(shop):
        return _kulol_sms_label()
    name = (tenant.business_name if tenant else "") or ""
    return name.strip() or "TezPOS"


def _ensure_shop_label(tpl: DebtSmsTemplate, shop: str) -> DebtSmsTemplate:
    cur = (tpl.shop_label or "").strip()
    if is_usmon_family(shop) and cur.lower() in _WEAK_SHOP_LABELS:
        tpl.shop_label = IMPORT_PRODUCT_LABEL
        try:
            tpl.save(update_fields=["shop_label", "updated_at"])
        except Exception:
            pass
        return tpl
    if shop_devsms_on(shop):
        want = _kulol_sms_label()
        weak = cur.lower() in _WEAK_SHOP_LABELS or cur.lower().replace("-", "") in {
            "kuloloptomuz",
            "kuloloptom",
        }
        if cur != want and (not cur or weak):
            tpl.shop_label = want
            try:
                tpl.save(update_fields=["shop_label", "updated_at"])
            except Exception:
                pass
    return tpl


def _get_or_create_template(shop: str, tenant: TenantProfile | None = None) -> DebtSmsTemplate:
    row = _tpl_qs().filter(shop_key=shop).first()
    if row:
        row = _ensure_shop_label(row, shop)
        if (
            (uses_shared_telethon(shop) or shop_devsms_on(shop))
            and not shop_blocks_devsms(shop)
            and not row.sms_enabled
            and devsms.resolve_token()
        ):
            row.sms_enabled = True
            row.save(update_fields=["sms_enabled", "updated_at"])
        return row
    shop_label = _default_shop_label(shop, tenant)
    return DebtSmsTemplate.objects.create(
        shop_key=shop,
        title=f"{shop_label} qarzdorlik",
        shop_label=shop_label,
        body=DebtSmsTemplate.DEFAULT_BODY,
        is_approved=True,
        sms_enabled=(uses_shared_telethon(shop) or shop_devsms_on(shop))
        and bool(devsms.resolve_token()),
    )


def _split_shop_branch(label: str) -> tuple[str, str]:
    """'Kulol Optom - Oziq ovqat' yoki 'Kulol Optom-Oziq ovqat'."""
    text = (label or "").strip()
    if not text:
        return "Kulol Optom", "Oziq ovqat"
    if " - " in text:
        shop, branch = text.split(" - ", 1)
        return shop.strip() or "Kulol Optom", branch.strip()
    if "-" in text[1:]:
        shop, branch = text.split("-", 1)
        return shop.strip() or "Kulol Optom", branch.strip()
    return text, ""


def _canonical_shop_label(label: str) -> str:
    shop, branch = _split_shop_branch(label)
    return f"{shop} - {branch}" if branch else shop


def _resolve_sms_shop_branch(
    tpl: DebtSmsTemplate,
    *,
    note: str = "",
    request=None,
) -> tuple[str, str]:
    """Saqlangan «Do'kon nomi» birinchi; admin username ishlatilmaydi."""
    label = (tpl.shop_label or "").strip()
    if is_usmon_family(tpl.shop_key) and label.lower() in _WEAK_SHOP_LABELS:
        label = IMPORT_PRODUCT_LABEL
    if not label and request is not None:
        display = (request.session.get(SESSION_DISPLAY) or "").strip()
        label = display
    if not label:
        label = _default_shop_label(tpl.shop_key)
    # To'liq yorliqni bir qator qilib qoldiramiz (branch qo'shilmasin)
    label = _canonical_shop_label(label)
    return label, ""


def _render_sms(
    tpl: DebtSmsTemplate,
    *,
    amount,
    balance=None,
    name: str = "",
    note: str = "",
    check_link: str = "",
    request=None,
    kind: str = "add",
    due=None,
    items=None,
) -> str:
    shop, branch = _resolve_sms_shop_branch(tpl, note=note, request=request)
    # To'lov (sub) → minusli summa; qarz qo'shish → musbat
    tx = amount
    try:
        from decimal import Decimal

        raw = Decimal(str(amount or 0))
        if str(kind).lower() == ClientDebtorLedger.KIND_SUB:
            tx = -abs(raw)
        else:
            tx = abs(raw)
    except Exception:
        pass
    return devsms.build_client_debt_message(
        shop=shop,
        branch=branch,
        transaction_amount=tx,
        balance=balance if balance is not None else amount,
        check_link=check_link or devsms.DEFAULT_CLIENT_CHECK,
        due_date=due,
        items=items,
    )


def _serialize_ledger(row: ClientDebtorLedger) -> dict:
    labels = dict(ClientDebtorLedger.KIND_CHOICES)
    signed = float(row.signed_amount)
    return {
        "id": row.pk,
        "kind": row.kind,
        "kind_label": labels.get(row.kind, row.kind),
        "amount": float(row.amount),
        "amount_display": _fmt_money(signed),
        "signed_amount": signed,
        "note": row.note or "",
        "created_by": row.created_by or "",
        "created_at": row.created_at.isoformat() if row.created_at else "",
        "created_display": _fmt_dt(row.created_at),
        "sms_sent": bool(row.sms_sent),
        "tone": "red" if row.kind == ClientDebtorLedger.KIND_ADD else "green",
    }


def _serialize_debtor(row: ClientDebtor, *, with_ledger=False, limit=80) -> dict:
    bal = getattr(row, "bal", None)
    if bal is None:
        bal = row.balance()
    ledger = []
    if with_ledger:
        ledger = [_serialize_ledger(x) for x in row.ledger.all()[:limit]]
    due = _due_meta(row.due_date)
    tg_user = (row.telegram_username or "").strip()
    tg_name = (row.telegram_name or "").strip()
    tg_status = (row.telegram_status or "").strip()
    tg_id = str(getattr(row, "telegram_id", "") or "").strip()
    phone_n = devsms.normalize_phone(row.phone or "")
    phone_ok = bool(phone_n)
    # Qisqa raqamni 998… ga tekislash (qidiruv uchun)
    if phone_n and str(row.phone or "").strip() != phone_n:
        try:
            row.phone = phone_n
            row.save(update_fields=["phone", "updated_at"])
        except Exception:
            pass
    # Id/username qolgan bo‘lsa — status tozalangan bo‘lsa ham nomni ko‘rsat
    if tg_id and tg_status not in ("no_telegram", "no_phone"):
        if tg_status != "ok":
            tg_status = "ok"
    low_name = tg_name.lower()
    name_ok = bool(tg_name) and not any(
        x in low_name for x in ("tezpos", "qarz", "mijoz")
    )
    if tg_status == "ok" or (
        (tg_user or name_ok) and tg_status not in ("no_telegram", "no_phone")
    ):
        tg_display = (
            ("@" + tg_user.lstrip("@"))
            if tg_user
            else (tg_name if name_ok else "Telegram bor")
        )
    elif tg_status == "no_phone" or (
        (row.phone or "").strip() and not phone_ok
    ):
        tg_display = (
            "Telefon noto‘g‘ri (998XXXXXXXXX)"
            if (row.phone or "").strip() and not phone_ok
            else "Telefon yo‘q"
        )
    elif tg_status == "no_telegram":
        tg_display = "Telegram topilmadi"
    elif tg_status == "error" or (phone_ok and not tg_status):
        # Vaqtincha xato / hali resolve — yolg‘on «topilmadi» ko‘rsatilmasin
        tg_display = "Tekshirilmoqda"
    else:
        tg_display = ""
        if (row.phone or "").strip() and not phone_ok:
            tg_display = "Telefon noto‘g‘ri (998XXXXXXXXX)"
    return {
        "id": row.pk,
        "name": row.name,
        "phone": row.phone or "",
        "note": row.note or "",
        "balance": float(bal or 0),
        # Mijoz qarzi: minusiz. Biz qarzdor (bal < 0): +bilan
        "balance_display": (
            f"+{_fmt_money(abs(float(bal or 0)))}"
            if float(bal or 0) < 0
            else _fmt_money(abs(float(bal or 0)))
        ),
        "due_date": due["due_date"],
        "due_date_display": due["due_date_display"],
        "due_status": due["due_status"],
        "due_tone": due["due_tone"],
        "telegram_status": tg_status,
        "telegram_username": tg_user,
        "telegram_name": tg_name,
        "telegram_display": tg_display,
        "ledger": ledger,
        "created_at": row.created_at.isoformat() if row.created_at else "",
    }


def _related_shop_keys(shop: str) -> list[str]:
    """Server nomi o‘zgaganda ham eski usmon qarzdorlari ko‘rinsin."""
    shop = (shop or "").strip().lower()
    keys: list[str] = []
    if shop:
        keys.append(shop)
    usmon_like = bool(shop) and (
        shop_blocks_devsms(shop) or "usmon" in shop
    )
    if usmon_like:
        extra = (
            ClientDebtor.objects.filter(shop_key__icontains="usmon")
            .values_list("shop_key", flat=True)
            .distinct()
        )
        for k in extra:
            k = (k or "").strip().lower()
            if k and k not in keys:
                keys.append(k)
        if "usmon" not in keys:
            keys.append("usmon")
    komron_shops = list(
        DebtSmsTemplate.objects.filter(telethon_user__icontains="komron")
        .values_list("shop_key", flat=True)
    )
    komron_shops += list(
        DebtSmsTemplate.objects.filter(telethon_user__icontains="kamron")
        .values_list("shop_key", flat=True)
    )
    komron_l = [(str(x) or "").strip().lower() for x in komron_shops if x]
    if usmon_like or (shop and shop in komron_l):
        for k in komron_l:
            if k and k not in keys:
                keys.append(k)
        if "usmon" not in keys:
            keys.append("usmon")
    # Server nomi umuman o‘zgagan: yangi do‘kon bo‘sh, usmon qarzdorlari qolgan
    if (
        shop
        and not shop.startswith("kulol")
        and not ClientDebtor.objects.filter(shop_key=shop, is_active=True).exists()
    ):
        extra = (
            ClientDebtor.objects.filter(shop_key__icontains="usmon")
            .values_list("shop_key", flat=True)
            .distinct()
        )
        for k in extra:
            k = (k or "").strip().lower()
            if k and k not in keys:
                keys.append(k)
        if "usmon" not in keys:
            keys.append("usmon")
    return keys


def _request_shop_keys(request, shop: str) -> list[str]:
    keys = list(_related_shop_keys(shop))
    header = (
        (getattr(request, "META", {}) or {}).get("HTTP_X_SERVER_NAME")
        or (getattr(request, "META", {}) or {}).get("HTTP_X_TEZPOS_SERVER")
        or (getattr(request, "GET", {}) or {}).get("server")
        or ""
    )
    header = str(header).strip().lower()
    if header:
        for k in _related_shop_keys(header):
            if k not in keys:
                keys.append(k)
    return keys


def _get_debtor(shop: str, pk, extra_keys=None) -> ClientDebtor:
    keys = list(_related_shop_keys(shop))
    for k in extra_keys or []:
        k = (k or "").strip().lower()
        if k and k not in keys:
            keys.append(k)
    return ClientDebtor.objects.get(
        pk=int(pk), shop_key__in=keys, is_active=True
    )


def _debtors_qs(shop: str, extra_keys=None):
    keys = list(_related_shop_keys(shop))
    for k in extra_keys or []:
        k = (k or "").strip().lower()
        if k and k not in keys:
            keys.append(k)
    return (
        ClientDebtor.objects.filter(shop_key__in=keys, is_active=True)
        .annotate(
            bal=Coalesce(
                Sum("ledger__signed_amount"),
                Value(0, output_field=DecimalField(max_digits=14, decimal_places=2)),
            )
        )
        .order_by("name")
    )


def _list_payload(shop: str, extra_keys=None) -> dict:
    rows = list(_debtors_qs(shop, extra_keys=extra_keys))
    total = Decimal("0")
    out = []
    for r in rows:
        item = _serialize_debtor(r)
        if item["balance"] > 0:
            total += Decimal(str(item["balance"]))
        out.append(item)
    out.sort(key=lambda x: x["balance"], reverse=True)
    if shop_devsms_on(shop) and devsms.resolve_token():
        try:
            _get_or_create_template(shop, None)
        except OperationalError:
            logger.exception("sms template create skipped (migration?)")
    try:
        tpl = _tpl_qs().filter(shop_key=shop).first()
    except OperationalError:
        logger.exception("DebtSmsTemplate read failed")
        tpl = None
    if shop_blocks_devsms(shop) and tpl and tpl.sms_enabled:
        tpl.sms_enabled = False
        tpl.save(update_fields=["sms_enabled", "updated_at"])
    elif (
        (uses_shared_telethon(shop) or shop_devsms_on(shop))
        and tpl
        and not tpl.sms_enabled
        and devsms.resolve_token()
    ):
        tpl.sms_enabled = True
        tpl.save(update_fields=["sms_enabled", "updated_at"])
    if tpl:
        tpl = _ensure_shop_label(tpl, shop)
    shop_label = ""
    if tpl and (tpl.shop_label or "").strip():
        shop_label = _canonical_shop_label(tpl.shop_label)
    elif is_usmon_family(shop):
        shop_label = IMPORT_PRODUCT_LABEL
    return {
        "ok": True, 
        "debtors": out,
        "count": len(out),
        "total_debt": float(total),
        "total_display": _fmt_money(total),
        "shop_label": shop_label,
        # DevSMS: kuloloptomuz + kuloloptom (token) + boshqa yoqiq do‘konlar
        "sms_enabled": (
            bool(devsms.resolve_token())
            and not shop_blocks_devsms(shop)
            and (
                shop_devsms_on(shop)
                or uses_shared_telethon(shop)
                or bool(tpl and tpl.sms_enabled)
            )
        ),
        "devsms_blocked": shop_blocks_devsms(shop),
    }


def _apply_balance_target(
    row: ClientDebtor, target: Decimal, *, who: str, note: str = ""
) -> ClientDebtorLedger | None:
    cur = row.balance()
    diff = (target - cur).quantize(Decimal("0.01"))
    if diff == 0:
        return None
    kind = ClientDebtorLedger.KIND_ADD if diff > 0 else ClientDebtorLedger.KIND_SUB
    amt = abs(diff)
    return ClientDebtorLedger.objects.create(
        debtor=row,
        kind=kind,
        amount=amt,
        signed_amount=ClientDebtorLedger.sign_for(kind, amt),
        note=note or "Qarz tahrirlandi",
        created_by=str(who)[:180],
    )


def _serialize_template(row: DebtSmsTemplate) -> dict:
    preview = _render_sms(row, amount=865000, balance=2140500, name="Mijoz")
    preview_credit = _render_sms(
        row,
        amount=500000,
        balance=-100000,
        name="Mijoz",
        kind=ClientDebtorLedger.KIND_SUB,
    )
    return {
        "id": row.pk,
        "title": row.title,
        "shop_label": row.shop_label,
        "body": row.body,
        "is_approved": bool(row.is_approved),
        "updated_display": _fmt_dt(row.updated_at),
        "preview": preview,
        "preview_credit": preview_credit,
        "placeholders": ["{shop}", "{amount}", "{balance}", "{check_link}"],
        "telegram_group_link": row.telegram_group_link or "",
        "sms_enabled": (not shop_blocks_devsms(row.shop_key))
        and bool(row.sms_enabled)
        and bool(devsms.resolve_token()),
        "devsms_ready": bool(devsms.resolve_token()) and not shop_blocks_devsms(row.shop_key),
        "devsms_blocked": shop_blocks_devsms(row.shop_key),
        "telethon": telethon_public_status(row.shop_key),
        "remind_weekdays": _remind_weekdays_safe(row),
        "remind_overdue_days": _remind_int_safe(row, "remind_overdue_days", 1),
        "remind_soon": _remind_bool_safe(row, "remind_soon", True),
        "remind_due_today": _remind_bool_safe(row, "remind_due_today", True),
    }


def _remind_weekdays_safe(row) -> list[int]:
    try:
        raw = getattr(row, "remind_weekdays", None)
    except OperationalError:
        raw = None
    days = [
        int(x)
        for x in str(raw or "0,1,2,3,4,5,6").split(",")
        if str(x).strip().isdigit() and 0 <= int(str(x).strip()) <= 6
    ]
    return days or [0, 1, 2, 3, 4, 5, 6]


def _remind_int_safe(row, field: str, default: int) -> int:
    try:
        return int(getattr(row, field, None) or default)
    except (OperationalError, TypeError, ValueError):
        return default


def _remind_bool_safe(row, field: str, default: bool) -> bool:
    try:
        return bool(getattr(row, field, default))
    except OperationalError:
        return default


@login_required
@require_GET
def cabinet_client_debts(request):
    shop = _shop(request)
    detail_id = request.GET.get("id")
    if detail_id:
        try:
            row = _get_debtor(shop, detail_id)
        except (ClientDebtor.DoesNotExist, TypeError, ValueError):
            return JsonResponse({"error": "Topilmadi"}, status=404)
        return JsonResponse(
            {
                "ok": True,
                "debtor": _serialize_debtor(row, with_ledger=True, limit=300),
            }
        )
    return JsonResponse(_list_payload(shop))


@login_required
@require_GET
def cabinet_client_debts_calendar(request):
    shop = _shop(request)
    base = ClientDebtorLedger.objects.filter(
        debtor__shop_key__in=_related_shop_keys(shop),
        debtor__is_active=True,
    )

    def _parse_day(raw):
        try:
            return datetime.strptime(str(raw or "").strip(), "%Y-%m-%d").date()
        except ValueError:
            return None

    day_raw = (request.GET.get("date") or "").strip()
    from_raw = (request.GET.get("from") or day_raw).strip()
    to_raw = (request.GET.get("to") or from_raw).strip()
    if from_raw:
        start = _parse_day(from_raw)
        end = _parse_day(to_raw)
        if not start or not end:
            return JsonResponse({"error": "Sana noto‘g‘ri"}, status=400)
        if end < start:
            start, end = end, start
        entries = (
            base.filter(created_at__date__gte=start, created_at__date__lte=end)
            .select_related("debtor")
            .order_by("-created_at", "-id")
        )
        out = []
        days: dict[str, dict] = {}
        add_sum = Decimal("0")
        sub_sum = Decimal("0")
        for e in entries:
            local = timezone.localtime(e.created_at)
            item = _serialize_ledger(e)
            item["debtor_id"] = e.debtor_id
            item["debtor_name"] = e.debtor.name
            item["day"] = local.date().isoformat()
            item["time_display"] = local.strftime("%H:%M")
            out.append(item)
            d = days.setdefault(
                item["day"],
                {"count": 0, "add": 0, "sub": 0, "add_total": 0.0, "sub_total": 0.0},
            )
            d["count"] += 1
            if e.kind == ClientDebtorLedger.KIND_ADD:
                add_sum += e.amount
                d["add"] += 1
                d["add_total"] += float(e.amount)
            else:
                sub_sum += e.amount
                d["sub"] += 1
                d["sub_total"] += float(e.amount)
        return JsonResponse(
            {
                "ok": True,
                "from": start.isoformat(),
                "to": end.isoformat(),
                "date_display": start.strftime("%d.%m.%Y")
                if start == end
                else f"{start.strftime('%d.%m.%Y')} — {end.strftime('%d.%m.%Y')}",
                "count": len(out),
                "add_total": float(add_sum),
                "sub_total": float(sub_sum),
                "days": days,
                "entries": out,
            }
        )

    month_raw = (request.GET.get("month") or "").strip()
    try:
        first = datetime.strptime(month_raw, "%Y-%m").date() if month_raw else None
    except ValueError:
        first = None
    if first is None:
        first = timezone.localdate().replace(day=1)
    if first.month == 12:
        nxt = first.replace(year=first.year + 1, month=1)
    else:
        nxt = first.replace(month=first.month + 1)

    days: dict[str, dict] = {}
    for e in base.filter(created_at__date__gte=first, created_at__date__lt=nxt).only(
        "kind", "amount", "created_at"
    ):
        key = timezone.localtime(e.created_at).date().isoformat()
        d = days.setdefault(key, {"count": 0, "add": 0, "sub": 0, "add_total": 0.0, "sub_total": 0.0})
        d["count"] += 1
        if e.kind == ClientDebtorLedger.KIND_ADD:
            d["add"] += 1
            d["add_total"] += float(e.amount)
        else:
            d["sub"] += 1
            d["sub_total"] += float(e.amount)

    return JsonResponse(
        {
            "ok": True,
            "month": first.strftime("%Y-%m"),
            "days": days,
            "total_count": sum(d["count"] for d in days.values()),
        }
    )


@login_required
@require_POST
def cabinet_client_debtor_save(request):
    shop = _shop(request)
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Noto‘g‘ri JSON"}, status=400)

    name = str(body.get("name") or "").strip()[:180]
    if not name:
        return JsonResponse({"error": "Mijoz ismi majburiy"}, status=400)
    phone_raw = str(body.get("phone") or "").strip()[:40]
    phone = devsms.normalize_phone(phone_raw) or phone_raw
    if phone_raw and not devsms.normalize_phone(phone_raw):
        return JsonResponse(
            {"error": "Telefon noto‘g‘ri. Masalan: 998901234567 (12 xona)"},
            status=400,
        )
    note = str(body.get("note") or "").strip()[:180]
    sid = body.get("id")

    if sid:
        try:
            row = _get_debtor(shop, sid)
        except (ClientDebtor.DoesNotExist, TypeError, ValueError):
            return JsonResponse({"error": "Topilmadi"}, status=404)
        row.name = name
        row.phone = phone
        row.note = note
        row.save(update_fields=["name", "phone", "note", "updated_at"])
    else:
        row = ClientDebtor.objects.create(
            shop_key=shop, name=name, phone=phone, note=note
        )

    tenant = _tenant(request)
    who = tenant.business_name or request.user.username

    # Ixtiyoriy: birinchi qarz summasi
    amount = _dec(body.get("amount"))
    if amount > 0 and not sid:
        first = ClientDebtorLedger.objects.create(
            debtor=row,
            kind=ClientDebtorLedger.KIND_ADD,
            amount=amount,
            signed_amount=ClientDebtorLedger.sign_for(ClientDebtorLedger.KIND_ADD, amount),
            note=note,
            created_by=str(who)[:180],
        )
        _attach_entry_items(shop, first, body, note)
        _notify_group(shop, row, first)

    if "debt" in body or "balance" in body:
        target = _dec(body.get("debt", body.get("balance")))
        _notify_group(shop, row, _apply_balance_target(row, target, who=who))

    _apply_due_date(row, body)

    # Yangi mijoz + boshlang‘ich qarz: Telegram (raqam) + ixtiyoriy DevSMS
    sms_res = None
    send_sms = bool(body.get("send_sms", False))
    if not sid and amount > 0 and row.phone:
        entry = row.ledger.order_by("-id").first()
        items, sale_link = ([], "")
        if entry:
            items, sale_link = _attach_entry_items(shop, entry, body, note)
        check_url = sale_link or (
            f"https://tez-pos.uz/check/debt/{shop}/{entry.pk}/"
            if entry
            else "https://tez-pos.uz/"
        )
        sms_res = _maybe_deliver_personal(
            shop=shop,
            debtor=row,
            amount=amount,
            balance=row.balance(),
            name=row.name,
            note=note,
            check_url=check_url,
            request=request,
            kind=ClientDebtorLedger.KIND_ADD,
            tenant=tenant,
            send_sms=send_sms,
            entry=entry,
            items=items,
            ready_text=_ready_text(body),
        )
    else:
        _maybe_resolve_telegram(row)

    out = {"ok": True, "debtor": _serialize_debtor(row, with_ledger=True)}
    if sms_res is not None:
        out["sms"] = sms_res
    return JsonResponse(out)


@login_required
@require_POST
def cabinet_client_debtor_delete(request):
    shop = _shop(request)
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
        row = _get_debtor(shop, body.get("id"))
    except (json.JSONDecodeError, ClientDebtor.DoesNotExist, TypeError, ValueError):
        return JsonResponse({"error": "Topilmadi"}, status=404)
    row.is_active = False
    row.save(update_fields=["is_active", "updated_at"])
    return JsonResponse({"ok": True})


@login_required
@require_POST
def cabinet_client_debt_adjust(request):
    """Qarz qo‘shish yoki ayirish (ixtiyoriy SMS)."""
    shop = _shop(request)
    tenant = _tenant(request)
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Noto‘g‘ri JSON"}, status=400)

    kind = str(body.get("kind") or "add").strip().lower()
    if kind not in (ClientDebtorLedger.KIND_ADD, ClientDebtorLedger.KIND_SUB):
        return JsonResponse({"error": "Amal noto‘g‘ri"}, status=400)
    amount = _dec(body.get("amount"))
    if amount <= 0:
        return JsonResponse({"error": "Summa 0 dan katta bo‘lishi kerak"}, status=400)

    try:
        debtor = _get_debtor(shop, body.get("debtor_id"))
    except (ClientDebtor.DoesNotExist, TypeError, ValueError):
        return JsonResponse({"error": "Mijoz topilmadi"}, status=404)

    note = str(body.get("note") or "").strip()[:255]
    send_sms = bool(body.get("send_sms"))
    who = tenant.business_name or request.user.username

    with transaction.atomic():
        entry = ClientDebtorLedger.objects.create(
            debtor=debtor,
            kind=kind,
            amount=amount,
            signed_amount=ClientDebtorLedger.sign_for(kind, amount),
            note=note or debtor.note,
            created_by=str(who)[:180],
        )
        bal = debtor.balance()
        _apply_due_date(debtor, body, kind=kind)
    items, sale_link = _attach_entry_items(shop, entry, body, note or debtor.note)
    _notify_group(shop, debtor, entry)

    sms_res = None
    check_url = sale_link or f"https://tez-pos.uz/check/debt/{shop}/{entry.pk}/"
    sms_res = _maybe_deliver_personal(
        shop=shop,
        debtor=debtor,
        amount=amount,
        balance=bal,
        name=debtor.name,
        note=note or debtor.note,
        check_url=check_url,
        request=request,
        kind=kind,
        tenant=tenant,
        send_sms=send_sms,
        entry=entry,
        items=items,
        ready_text=_ready_text(body),
    )

    return JsonResponse(
        {
            "ok": True,
            "entry": _serialize_ledger(entry),
            "debtor": _serialize_debtor(debtor, with_ledger=True, limit=120),
            "sms": sms_res,
            "check_url": check_url,
        }
    )


@login_required
@require_GET
def cabinet_sms_template(request):
    shop = _shop(request)
    tenant = _tenant(request)
    tpl = _get_or_create_template(shop, tenant)
    return JsonResponse({"ok": True, "template": _serialize_template(tpl)})


@login_required
@require_POST
def cabinet_sms_template_save(request):
    shop = _shop(request)
    tenant = _tenant(request)
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Noto‘g‘ri JSON"}, status=400)

    tpl = _get_or_create_template(shop, tenant)
    shop_label = str(body.get("shop_label") or "").strip()[:180]
    if shop_label:
        tpl.shop_label = _canonical_shop_label(shop_label)
    tpl.body = DebtSmsTemplate.DEFAULT_BODY
    tpl.is_approved = True
    tpl.save(update_fields=["shop_label", "body", "is_approved", "updated_at"])

    label = tpl.shop_label or shop_label
    sample = devsms.sample_debt_template(label)
    credit_sample = devsms.sample_client_credit_template(label)
    # Moderatsiya API sekin — saqlashni bloklamaslik
    tpl_res = devsms.submit_template(sample, quick=True)
    credit_tpl_res = devsms.submit_template(credit_sample, quick=True)
    return JsonResponse(
        {
            "ok": True,
            "saved": True,
            "template": _serialize_template(tpl),
            "moderation": tpl_res,
            "moderation_credit": credit_tpl_res,
            "sample_sms": sample,
            "sample_sms_credit": credit_sample,
        }
    )


@login_required
@require_POST
def cabinet_remind_settings_save(request):
    """Qarz eslatma kunlari va kechikish chegarasi."""
    shop = _shop(request)
    tenant = _tenant(request)
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Noto‘g‘ri JSON"}, status=400)

    tpl = _get_or_create_template(shop, tenant)
    raw_days = body.get("remind_weekdays")
    if isinstance(raw_days, str):
        parts = [p.strip() for p in raw_days.split(",") if p.strip()]
    elif isinstance(raw_days, (list, tuple)):
        parts = [str(p).strip() for p in raw_days]
    else:
        parts = []
    days: list[int] = []
    for p in parts:
        try:
            d = int(p)
        except (TypeError, ValueError):
            continue
        if 0 <= d <= 6 and d not in days:
            days.append(d)
    if not days:
        return JsonResponse(
            {"error": "Kamida bitta eslatma kuni tanlang (Du–Ya)."},
            status=400,
        )
    try:
        overdue = int(body.get("remind_overdue_days", tpl.remind_overdue_days))
    except (TypeError, ValueError):
        return JsonResponse({"error": "Kechikish kuni noto‘g‘ri"}, status=400)
    overdue = max(0, min(365, overdue))

    tpl.remind_weekdays = ",".join(str(d) for d in sorted(days))
    tpl.remind_overdue_days = overdue
    tpl.remind_soon = bool(body.get("remind_soon", tpl.remind_soon))
    tpl.remind_due_today = bool(body.get("remind_due_today", tpl.remind_due_today))
    tpl.save(
        update_fields=[
            "remind_weekdays",
            "remind_overdue_days",
            "remind_soon",
            "remind_due_today",
            "updated_at",
        ]
    )
    names = ["Du", "Se", "Ch", "Pa", "Ju", "Sh", "Ya"]
    day_txt = ", ".join(names[d] for d in sorted(days))
    return JsonResponse(
        {
            "ok": True,
            "template": _serialize_template(tpl),
            "message": (
                f"Saqlandi. Kunlar: {day_txt}. "
                f"Kechikish: {overdue} kun"
                + ("dan." if overdue else " (muddat kuni ham).")
            ),
        }
    )


@login_required
@require_POST
def cabinet_sms_toggle(request):
    """DevSMS yoqish/o‘chirish — faqat foydalanuvchi tanlovi, avtomatik yoqilmaydi."""
    shop = _shop(request)
    tenant = _tenant(request)
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Noto‘g‘ri JSON"}, status=400)

    raw = body.get("sms_enabled")
    if isinstance(raw, str):
        enabled = raw.strip().lower() in {"1", "true", "on", "yes"}
    else:
        enabled = bool(raw)

    tpl = _get_or_create_template(shop, tenant)
    if shop_blocks_devsms(shop):
        tpl.sms_enabled = False
        tpl.save(update_fields=["sms_enabled", "updated_at"])
        return JsonResponse(
            {
                "ok": True,
                "sms_enabled": False,
                "devsms_blocked": True,
                "template": _serialize_template(tpl),
                "message": "Usmon uchun Dev SMS o‘chiq. Qarz xabari faqat Telegram (Komron) orqali ketadi.",
            }
        )
    if enabled and not devsms.resolve_token():
        tpl.sms_enabled = False
        tpl.save(update_fields=["sms_enabled", "updated_at"])
        return JsonResponse(
            {
                "error": "DevSMS token serverda yo‘q. Yoqib bo‘lmaydi.",
                "template": _serialize_template(tpl),
            },
            status=400,
        )
    tpl.sms_enabled = bool(enabled)
    tpl.save(update_fields=["sms_enabled", "updated_at"])
    return JsonResponse(
        {
            "ok": True,
            "sms_enabled": bool(tpl.sms_enabled),
            "template": _serialize_template(tpl),
            "message": "Dev SMS yoqildi." if tpl.sms_enabled else "Dev SMS o‘chirildi.",
        }
    )


@login_required
@require_POST
def cabinet_telethon_save(request):
    """Boshqa serverlar o‘z API ID / Hash / String sessionini kiritadi."""
    shop = _shop(request)
    tenant = _tenant(request)
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Noto‘g‘ri JSON"}, status=400)

    tpl = _get_or_create_template(shop, tenant)

    if body.get("clear"):
        tpl.telethon_api_id = ""
        tpl.telethon_api_hash = ""
        tpl.telethon_session = ""
        tpl.telethon_user = ""
        tpl.save(
            update_fields=[
                "telethon_api_id",
                "telethon_api_hash",
                "telethon_session",
                "telethon_user",
                "updated_at",
            ]
        )
        return JsonResponse(
            {
                "ok": True,
                "cleared": True,
                "template": _serialize_template(tpl),
                "message": "Telegram userbot o‘chirildi.",
            }
        )

    api_id = str(body.get("api_id") or tpl.telethon_api_id or "").strip()
    api_hash = str(body.get("api_hash") or tpl.telethon_api_hash or "").strip()
    session = str(body.get("session") or tpl.telethon_session or "").strip()
    session = session.strip('"').strip("'")
    if not api_id or not api_id.isdigit():
        return JsonResponse({"error": "API ID raqam bo‘lishi kerak (my.telegram.org)."}, status=400)
    if not api_hash:
        return JsonResponse({"error": "API Hash kiriting."}, status=400)
    if not session:
        return JsonResponse({"error": "String session kiriting."}, status=400)

    tpl.telethon_api_id = api_id[:32]
    tpl.telethon_api_hash = api_hash[:80]
    tpl.telethon_session = session
    if not (tpl.telethon_user or "").strip():
        tpl.telethon_user = "Komron" if shop_blocks_devsms(shop) else "Userbot"
    tpl.save(
        update_fields=[
            "telethon_api_id",
            "telethon_api_hash",
            "telethon_session",
            "telethon_user",
            "updated_at",
        ]
    )
    group_ok = ""
    link = (tpl.telegram_group_link or "").strip()
    if link:
        enqueue_group_message(link, f"{tpl.telethon_user or shop}\nUserbot saqlandi.", shop)
        group_ok = " Guruh xabari navbatga yozildi."
    return JsonResponse(
        {
            "ok": True,
            "template": _serialize_template(tpl),
            "message": (
                "Saqlandi. Session faqat server listenerda ochiladi. "
                "Eski session ikki joyda ochilgan bo‘lsa — YANGI String session yozing."
                + (f" ({tpl.telethon_user})" if tpl.telethon_user else "")
                + "."
                + group_ok
            ),
        }
    )


@login_required
@require_POST
def cabinet_client_debts_telegram_group(request):
    """Guruh havolasini tekshiradi (sinov xabari) va faqat muvaffaqiyatli bo‘lsa saqlaydi."""
    shop = _shop(request)
    tenant = _tenant(request)
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Noto‘g‘ri JSON"}, status=400)

    tpl = _get_or_create_template(shop, tenant)
    raw = str(body.get("link") or "").strip()
    if not raw:
        tpl.telegram_group_link = ""
        tpl.save(update_fields=["telegram_group_link", "updated_at"])
        return JsonResponse({"ok": True, "link": "", "message": "Guruh havolasi o‘chirildi."})

    info = parse_group_link(raw)
    if not info:
        return JsonResponse(
            {"error": "Havola noto‘g‘ri. Masalan: https://t.me/c/4446533637/3"},
            status=400,
        )
    link = info["normalized"]
    if not telethon_configured(shop):
        return JsonResponse(
            {
                "error": (
                    "Telegram userbot sozlanmagan. Shablon bo‘limida API ID, "
                    "API Hash va String session ni kiriting."
                    if not uses_shared_telethon(shop)
                    else "Telegram (Telethon) serverda sozlanmagan"
                )
            },
            status=400,
        )

    label = _canonical_shop_label(tpl.shop_label or tenant.business_name or "TezPOS")
    test = send_group_message(
        link,
        f"<b>{html.escape(label)}</b>\n"
        "Qarz qo‘shilganda va ayirilganda xabarlar shu guruhga yuboriladi.",
        shop_key=shop,
    )
    if not test.get("ok"):
        return JsonResponse(
            {
                "error": "Guruhga yuborib bo‘lmadi: "
                + str(test.get("error") or "noma’lum xato")
                + ". Telegram akkaunt guruh a’zosi ekanini tekshiring."
            },
            status=400,
        )
    tpl.telegram_group_link = link
    tpl.save(update_fields=["telegram_group_link", "updated_at"])
    title = test.get("title") or ""
    return JsonResponse(
        {
            "ok": True,
            "link": link,
            "title": title,
            "message": "Saqlandi. Guruhga sinov xabari yuborildi"
            + (f" ({title})" if title else "")
            + ".",
        }
    )


_SHOP_CACHE: dict[str, tuple[float, str]] = {}


def _cors(resp: JsonResponse) -> JsonResponse:
    resp["Access-Control-Allow-Origin"] = "*"
    resp["Access-Control-Allow-Headers"] = (
        "Authorization, Content-Type, X-Server-Name, X-TezPOS-Token, X-TezPOS-Server"
    )
    resp["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp


def _token_shop(request) -> str:
    auth = request.META.get("HTTP_AUTHORIZATION") or ""
    token = ""
    if auth.lower().startswith("token "):
        token = auth[6:].strip()
    elif auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    token = (
        token
        or (request.META.get("HTTP_X_TEZPOS_TOKEN") or "").strip()
    )
    server = (
        (request.META.get("HTTP_X_SERVER_NAME") or "")
        or (request.META.get("HTTP_X_TEZPOS_SERVER") or "")
        or (request.GET.get("server") or "")
    ).strip().lower()
    if not token:
        raise PermissionError("Token yo‘q")
    cache_key = token[:48]
    hit = _SHOP_CACHE.get(cache_key)
    if hit and hit[0] > time.time():
        return hit[1]
    shop = server
    try:
        me = tezpos_api.api_request(
            "GET",
            "/api/auth/me/",
            token=token,
            server_name=server,
            timeout=5,
        )
        if isinstance(me, dict):
            shop = str(
                me.get("server_name")
                or (me.get("tenant") or {}).get("server_name")
                or server
            ).strip().lower()
    except Exception:
        if not server:
            raise
        shop = server
    if not shop:
        raise PermissionError("Server topilmadi")
    _SHOP_CACHE[cache_key] = (time.time() + 300, shop)
    return shop


def _json_body(request) -> dict:
    try:
        return json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return {}


def _request_token(request) -> str:
    auth = request.META.get("HTTP_AUTHORIZATION") or ""
    if auth.lower().startswith("token "):
        return auth[6:].strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.META.get("HTTP_X_TEZPOS_TOKEN") or "").strip()


def _import_pos_customers(shop: str, request) -> int:
    """POS /api/sales/customers ni sayt Qarzdorlarga ko‘chiradi (rename/bo‘sh do‘kon)."""
    token = _request_token(request)
    server = (
        (request.META.get("HTTP_X_SERVER_NAME") or "")
        or (request.META.get("HTTP_X_TEZPOS_SERVER") or "")
        or shop
    ).strip()
    if not token or not shop:
        return 0
    try:
        data = tezpos_api.api_request(
            "GET",
            "/api/sales/customers/?all=true",
            token=token,
            server_name=server,
            timeout=12,
        )
    except Exception:
        logger.exception("POS customers import failed shop=%s", shop)
        return 0
    rows = data if isinstance(data, list) else (data or {}).get("results") or []
    existing_phones: set[str] = set()
    existing_names: set[str] = set()
    for d in ClientDebtor.objects.filter(
        shop_key__in=_related_shop_keys(shop), is_active=True
    ):
        digits = "".join(ch for ch in (d.phone or "") if ch.isdigit())
        if len(digits) >= 9:
            existing_phones.add(digits[-9:])
        existing_names.add((d.name or "").strip().lower())
    n = 0
    for r in rows:
        if not isinstance(r, dict):
            continue
        name = str(r.get("name") or "").strip()[:180]
        if not name or name.lower() == "tashrif buyuruvchi":
            continue
        phone = str(r.get("phone") or "").strip()[:40]
        digits = "".join(ch for ch in phone if ch.isdigit())
        if len(digits) >= 9 and digits[-9:] in existing_phones:
            continue
        if (not digits or len(digits) < 9) and name.lower() in existing_names:
            continue
        row = ClientDebtor.objects.create(shop_key=shop, name=name, phone=phone)
        debt = _dec(r.get("debt"))
        if debt != 0:
            kind = (
                ClientDebtorLedger.KIND_ADD
                if debt > 0
                else ClientDebtorLedger.KIND_SUB
            )
            ClientDebtorLedger.objects.create(
                debtor=row,
                kind=kind,
                amount=abs(debt),
                signed_amount=ClientDebtorLedger.sign_for(kind, abs(debt)),
                note="POS dan ko‘chirildi",
                created_by=shop[:180],
            )
        n += 1
        if len(digits) >= 9:
            existing_phones.add(digits[-9:])
        existing_names.add(name.lower())
    if n:
        logger.info("POS customers imported shop=%s count=%s", shop, n)
    return n


@csrf_exempt
@require_http_methods(["GET", "OPTIONS"])
def api_client_debts_shift_stats(request):
    """Smena uchun: +qarz = nasiya savdo, −to‘lov = nasiya undirildi."""
    if request.method == "OPTIONS":
        return _cors(JsonResponse({"ok": True}))
    try:
        shop = _token_shop(request)
    except PermissionError as exc:
        return _cors(JsonResponse({"error": str(exc)}, status=401))
    except tezpos_api.TezPosApiError as exc:
        return _cors(JsonResponse({"error": str(exc)}, status=exc.status or 401))
    keys = _request_shop_keys(request, shop) or [shop]
    qs = ClientDebtorLedger.objects.filter(
        debtor__shop_key__in=keys,
        debtor__is_active=True,
    )
    since_raw = (request.GET.get("since") or "").strip()
    if since_raw:
        try:
            since_dt = datetime.fromisoformat(since_raw.replace("Z", "+00:00"))
            if timezone.is_naive(since_dt):
                since_dt = timezone.make_aware(since_dt, timezone.get_current_timezone())
            qs = qs.filter(created_at__gte=since_dt)
        except (TypeError, ValueError):
            pass
    adds = qs.filter(kind=ClientDebtorLedger.KIND_ADD).aggregate(
        total=Coalesce(Sum("amount"), Value(0), output_field=DecimalField()),
        n=Count("id"),
    )
    subs = qs.filter(kind=ClientDebtorLedger.KIND_SUB).aggregate(
        total=Coalesce(Sum("amount"), Value(0), output_field=DecimalField()),
        n=Count("id"),
    )
    debt_total = float(adds.get("total") or 0)
    collected = float(subs.get("total") or 0)
    return _cors(
        JsonResponse(
            {
                "ok": True,
                "shop": shop,
                "debt_total": debt_total,
                "collected_total": collected,
                "credit_sales_count": int(adds.get("n") or 0),
                "collected_count": int(subs.get("n") or 0),
            }
        )
    )


@csrf_exempt
@require_http_methods(["GET", "OPTIONS"])
def api_client_debts(request):
    if request.method == "OPTIONS":
        return _cors(JsonResponse({"ok": True}))
    try:
        shop = _token_shop(request)
    except PermissionError as exc:
        return _cors(JsonResponse({"error": str(exc)}, status=401))
    except tezpos_api.TezPosApiError as exc:
        return _cors(JsonResponse({"error": str(exc)}, status=exc.status or 401))
    detail_id = request.GET.get("id")
    if detail_id:
        try:
            row = _get_debtor(shop, detail_id, extra_keys=_request_shop_keys(request, shop))
        except (ClientDebtor.DoesNotExist, TypeError, ValueError):
            return _cors(JsonResponse({"error": "Topilmadi"}, status=404))
        return _cors(
            JsonResponse(
                {
                    "ok": True,
                    "debtor": _serialize_debtor(row, with_ledger=True, limit=200),
                }
            )
        )
    keys = _request_shop_keys(request, shop)
    if not ClientDebtor.objects.filter(shop_key=shop, is_active=True).exists():
        _import_pos_customers(shop, request)
    return _cors(JsonResponse(_list_payload(shop, extra_keys=_request_shop_keys(request, shop))))


@csrf_exempt
@require_http_methods(["POST", "OPTIONS"])
def api_client_debtor_save(request):
    if request.method == "OPTIONS":
        return _cors(JsonResponse({"ok": True}))
    try:
        shop = _token_shop(request)
    except PermissionError as exc:
        return _cors(JsonResponse({"error": str(exc)}, status=401))
    body = _json_body(request)
    name = str(body.get("name") or "").strip()[:180]
    if not name:
        return _cors(JsonResponse({"error": "Mijoz ismi majburiy"}, status=400))
    phone_raw = str(body.get("phone") or "").strip()[:40]
    phone = devsms.normalize_phone(phone_raw) or phone_raw
    if phone_raw and not devsms.normalize_phone(phone_raw):
        return _cors(
            JsonResponse(
                {
                    "error": "Telefon noto‘g‘ri. Masalan: 998901234567 (12 xona)",
                },
                status=400,
            )
        )
    note = str(body.get("note") or "").strip()[:180]
    sid = body.get("id")
    who = shop
    keys = _request_shop_keys(request, shop)
    if sid:
        try:
            row = _get_debtor(shop, sid, extra_keys=keys)
        except (ClientDebtor.DoesNotExist, TypeError, ValueError):
            return _cors(JsonResponse({"error": "Topilmadi"}, status=404))
        old_phone = (row.phone or "").strip()
        row.name = name
        row.phone = phone
        row.note = note
        upd = ["name", "phone", "note", "updated_at"]
        if old_phone != (phone or "").strip():
            row.telegram_status = ""
            row.telegram_id = ""
            row.telegram_access_hash = ""
            row.telegram_username = ""
            row.telegram_name = ""
            row.telegram_checked_at = None
            upd += [
                "telegram_status",
                "telegram_id",
                "telegram_access_hash",
                "telegram_username",
                "telegram_name",
                "telegram_checked_at",
            ]
        row.save(update_fields=upd)
    else:
        row = None
        digits = "".join(ch for ch in phone if ch.isdigit())
        if digits:
            for cand in ClientDebtor.objects.filter(
                shop_key__in=keys, is_active=True
            ).exclude(phone=""):
                if "".join(ch for ch in (cand.phone or "") if ch.isdigit())[-9:] == digits[-9:]:
                    row = cand
                    break
        if row is None:
            row = ClientDebtor.objects.create(
                shop_key=shop, name=name, phone=phone, note=note
            )
    amount = _dec(body.get("amount"))
    if amount > 0 and not sid:
        first = ClientDebtorLedger.objects.create(
            debtor=row,
            kind=ClientDebtorLedger.KIND_ADD,
            amount=amount,
            signed_amount=ClientDebtorLedger.sign_for(
                ClientDebtorLedger.KIND_ADD, amount
            ),
            note=note,
            created_by=who[:180],
        )
        _attach_entry_items(shop, first, body, note)
        _notify_group(shop, row, first)
    if "debt" in body or "balance" in body:
        _notify_group(
            shop,
            row,
            _apply_balance_target(
                row, _dec(body.get("debt", body.get("balance"))), who=who
            ),
        )
    _apply_due_date(row, body)
    sms_res = None
    send_sms = bool(body.get("send_sms", False))
    if not sid and amount > 0 and row.phone:
        entry = row.ledger.order_by("-id").first()
        items, sale_link = ([], "")
        if entry:
            items, sale_link = _attach_entry_items(shop, entry, body, note)
        check_url = sale_link or (
            f"https://tez-pos.uz/check/debt/{shop}/{entry.pk}/"
            if entry
            else "https://tez-pos.uz/"
        )
        sms_res = _maybe_deliver_personal(
            shop=shop,
            debtor=row,
            amount=amount,
            balance=row.balance(),
            name=row.name,
            note=note,
            check_url=check_url,
            request=request,
            kind=ClientDebtorLedger.KIND_ADD,
            send_sms=send_sms,
            entry=entry,
            items=items,
            ready_text=_ready_text(body),
        )
    else:
        _maybe_resolve_telegram(row)
    payload = {"ok": True, "debtor": _serialize_debtor(row, with_ledger=True)}
    if sms_res is not None:
        payload["sms"] = sms_res
    return _cors(JsonResponse(payload))


@csrf_exempt
@require_http_methods(["POST", "OPTIONS"])
def api_client_debt_adjust(request):
    if request.method == "OPTIONS":
        return _cors(JsonResponse({"ok": True}))
    try:
        shop = _token_shop(request)
    except PermissionError as exc:
        return _cors(JsonResponse({"error": str(exc)}, status=401))
    body = _json_body(request)
    kind = str(body.get("kind") or "add").strip().lower()
    if kind not in (ClientDebtorLedger.KIND_ADD, ClientDebtorLedger.KIND_SUB):
        return _cors(JsonResponse({"error": "Amal noto‘g‘ri"}, status=400))
    amount = _dec(body.get("amount"))
    if amount <= 0:
        return _cors(JsonResponse({"error": "Summa 0 dan katta bo‘lishi kerak"}, status=400))
    try:
        debtor = _get_debtor(
            shop,
            body.get("debtor_id") or body.get("id"),
            extra_keys=_request_shop_keys(request, shop),
        )
    except (ClientDebtor.DoesNotExist, TypeError, ValueError):
        return _cors(JsonResponse({"error": "Mijoz topilmadi"}, status=404))
    note = str(body.get("note") or "").strip()[:255]
    send_sms = bool(body.get("send_sms"))
    with transaction.atomic():
        entry = ClientDebtorLedger.objects.create(
            debtor=debtor,
            kind=kind,
            amount=amount,
            signed_amount=ClientDebtorLedger.sign_for(kind, amount),
            note=note or debtor.note,
            created_by=shop[:180],
        )
        bal = debtor.balance()
        _apply_due_date(debtor, body, kind=kind)
    items, sale_link = _attach_entry_items(shop, entry, body, note or debtor.note)
    _notify_group(shop, debtor, entry)
    sms_res = None
    check_url = sale_link or f"https://tez-pos.uz/check/debt/{shop}/{entry.pk}/"
    sms_res = _maybe_deliver_personal(
        shop=shop,
        debtor=debtor,
        amount=amount,
        balance=bal,
        name=debtor.name,
        note=note or debtor.note,
        check_url=check_url,
        request=request,
        kind=kind,
        send_sms=send_sms,
        entry=entry,
        items=items,
        ready_text=_ready_text(body),
    )
    return _cors(
        JsonResponse(
            {
                "ok": True,
                "entry": _serialize_ledger(entry),
                "debtor": _serialize_debtor(debtor, with_ledger=True, limit=80),
                "sms": sms_res,
                "check_url": check_url,
            }
        )
    )


@csrf_exempt
@require_http_methods(["POST", "OPTIONS"])
def api_client_debts_notify(request):
    """POS rasxod / maxsus xabar — qarzdorlar Telegram guruhiga (userbot)."""
    if request.method == "OPTIONS":
        return _cors(JsonResponse({"ok": True}))
    try:
        shop = _token_shop(request)
    except PermissionError as exc:
        return _cors(JsonResponse({"error": str(exc)}, status=401))
    body = _json_body(request)
    message = str(body.get("message") or body.get("text") or "").strip()
    if not message:
        cat = str(body.get("category") or "").strip()
        party = str(body.get("party") or "").strip()
        note = str(body.get("note") or "").strip()
        pay = str(body.get("pay") or body.get("payment") or "").strip()
        amt = _dec(body.get("amount"))
        esc = lambda s: html.escape(str(s or ""), quote=False)
        lines = ["💸 <b>Rasxod</b>"]
        if cat:
            lines.append(f"Toifa: <b>{esc(cat)}</b>")
        if party:
            lines.append(f"Kim: <b>{esc(party)}</b>")
        if amt > 0:
            lines.append(f"Summa: <b>{_fmt_money(amt)}</b> so‘m")
        if pay:
            lines.append(f"To‘lov: {esc(pay)}")
        if note:
            lines.append(f"Izoh: {esc(note)}")
        lines.append(_fmt_dt(timezone.now()))
        message = "\n".join(lines)
    if not message:
        return _cors(JsonResponse({"ok": False, "error": "Matn yo‘q"}, status=400))
    link = debt_group_link(shop)
    if not link:
        return _cors(
            JsonResponse({"ok": False, "error": "Qarzdorlar guruh bog‘lanmagan"}, status=400)
        )
    if not telethon_configured(shop):
        return _cors(
            JsonResponse({"ok": False, "error": "Userbot sozlanmagan"}, status=400)
        )
    res = send_group_message(link, message, shop_key=shop)
    ok = bool(res.get("ok"))
    return _cors(
        JsonResponse(
            {
                "ok": ok,
                "queued": bool(res.get("queued")),
                "sms": {
                    "ok": ok,
                    "channel": "telegram",
                    "telegram_ok": ok,
                    "queued": bool(res.get("queued")),
                    "error": res.get("error") or "",
                },
                "error": res.get("error") or ("" if ok else "Yuborilmadi"),
            }
        )
    )


@require_GET
def public_client_debt_check(request, shop, pk):
    from sales.public_check import _logo_url

    shop = str(shop or "").strip().lower()
    logo = _logo_url(request)
    try:
        entry = ClientDebtorLedger.objects.select_related("debtor").get(
            pk=int(pk), debtor__shop_key__in=_related_shop_keys(shop)
        )
    except (ClientDebtorLedger.DoesNotExist, TypeError, ValueError):
        return render(
            request,
            "sales/public_check.html",
            {
                "logo_url": logo,
                "title": "Chek topilmadi",
                "store_name": "TezPOS",
                "subtitle": "Elektron chek",
                "kind": "not_found",
                "empty_title": "Chek topilmadi",
                "empty_detail": shop,
                "meta_rows": [],
                "items": [],
                "is_payment": False,
                "show_debt": False,
            },
            status=404,
        )
    debtor = entry.debtor
    bal = debtor.balance()
    add = entry.kind == ClientDebtorLedger.KIND_ADD
    raw_items = _normalize_ledger_items(getattr(entry, "items", None) or [])
    if not raw_items:
        ref = _chek_ref_from_note(entry.note)
        if ref:
            raw_items = _fetch_sale_check_items(shop, ref)
    view_items = []
    for it in raw_items:
        view_items.append(
            {
                "name": it.get("name") or "",
                "qty": it.get("qty") or it.get("quantity") or "",
                "price": it.get("price") or "",
                "total": it.get("total") or "",
            }
        )
    tpl = DebtSmsTemplate.objects.filter(shop_key=shop).only("shop_label").first()
    store = ((tpl.shop_label if tpl else "") or "").strip() or shop
    return render(
        request,
        "sales/public_check.html",
        {
            "logo_url": logo,
            "title": f"{debtor.name} — qarz",
            "store_name": store,
            "subtitle": "Qarzga " + ("qo'shildi" if add else "to'landi"),
            "kind": "sale" if view_items else "payment",
            "is_payment": True,
            "show_debt": True,
            "meta_rows": [
                {"label": "Sana", "value": _fmt_dt(entry.created_at)},
                {"label": "Mijoz", "value": debtor.name},
                {"label": "Telefon", "value": debtor.phone or "—"},
                {"label": "Turi", "value": "Qarz qo'shish" if add else "Qarz to'lovi"},
            ],
            "items": view_items,
            "total": f"{_fmt_money(entry.amount)} so'm",
            "paid": "0 so'm" if add else f"{_fmt_money(entry.amount)} so'm",
            "debt_amount": _fmt_money(entry.amount if add else -entry.amount),
            "debt_balance": (
                f"+{_fmt_money(abs(float(bal or 0)))}"
                if float(bal or 0) < 0
                else _fmt_money(abs(float(bal or 0)))
            ),
        },
    )
