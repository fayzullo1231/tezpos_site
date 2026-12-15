"""
Sotuv paytidagi sotib olish narxi.

Katalogdagi cost_price — faqat hozirgi narx. Narx o‘zgargach eski sotuvlar
yangi narx bilan hisoblanib foyda noto‘g‘ri chiqadi (masalan 9300 da olinib
9500 da sotilgan tovar, keyin narx 9900 ga ko‘tarilsa — «zarar»).
Shuning uchun har bir sotuv qatoriga shu vaqtgacha bo‘lgan oxirgi kirim narxi
`unit_cost` sifatida yoziladi.
"""
from __future__ import annotations

import bisect
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.utils import timezone
from django.utils.dateparse import parse_datetime

logger = logging.getLogger(__name__)

TIMELINE_TTL = 30 * 60
LOOKBACK_DAYS = 400
DETAIL_FETCH_CAP = 120

_timelines: dict[str, tuple[float, dict[str, tuple[list[float], list[Decimal]]]]] = {}
_loading: set[str] = set()
_lock = threading.Lock()


def _ts(raw) -> float | None:
    if not raw:
        return None
    if isinstance(raw, datetime):
        dt = raw
    else:
        dt = parse_datetime(str(raw).replace("Z", "+00:00"))
        if dt is None:
            return None
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt.timestamp()


def _money(raw) -> Decimal:
    try:
        return Decimal(str(raw or 0))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0")


def _receipt_line_items(r: dict) -> list:
    for key in ("items", "lines", "products", "details", "receipt_items"):
        rows = r.get(key)
        if isinstance(rows, list) and rows:
            return [x for x in rows if isinstance(x, dict)]
    return []


def _line_product_id(it: dict) -> str:
    nested = it.get("product")
    if isinstance(nested, dict):
        return str(nested.get("id") or "").strip()
    return str(it.get("product_id") or it.get("product") or "").strip()


def _build_timeline(receipts: list) -> dict[str, tuple[list[float], list[Decimal]]]:
    points: dict[str, list[tuple[float, Decimal]]] = {}
    for r in receipts:
        if not isinstance(r, dict):
            continue
        st = str(r.get("status") or "completed").lower()
        if st and st not in ("completed", "done", "posted", "active", ""):
            continue
        at = _ts(
            r.get("completed_at")
            or r.get("received_at")
            or r.get("created_at")
            or r.get("date")
            or r.get("posted_at")
        )
        if at is None:
            continue
        for it in _receipt_line_items(r):
            pid = _line_product_id(it)
            cost = _money(
                it.get("cost_price")
                or it.get("unit_cost")
                or it.get("purchase_price")
                or it.get("buy_price")
                or it.get("price")
            )
            if pid and cost > 0:
                points.setdefault(pid, []).append((at, cost))
    out = {}
    for pid, rows in points.items():
        rows.sort(key=lambda x: x[0])
        out[pid] = ([t for t, _ in rows], [c for _, c in rows])
    return out


def _enrich_receipt_items(token: str, server: str, receipts: list) -> list:
    """Ro‘yxatda items bo‘lmasa — cheklangan sonli detail yuklaydi."""
    from . import tezpos_api

    need_ids: list[str] = []
    for r in receipts:
        if not isinstance(r, dict):
            continue
        if _receipt_line_items(r):
            continue
        rid = str(r.get("id") or r.get("uuid") or "").strip()
        if rid:
            need_ids.append(rid)
    if not need_ids:
        return receipts
    need_ids = need_ids[:DETAIL_FETCH_CAP]
    details: dict[str, dict] = {}

    def _one(rid: str):
        try:
            return rid, tezpos_api.get_stock_receipt(token, server, rid)
        except Exception:
            return rid, None

    workers = min(8, max(2, len(need_ids)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for fut in as_completed([pool.submit(_one, rid) for rid in need_ids]):
            try:
                rid, data = fut.result()
            except Exception:
                continue
            if isinstance(data, dict) and _receipt_line_items(data):
                details[rid] = data
    if not details:
        return receipts
    merged: list = []
    for r in receipts:
        if not isinstance(r, dict):
            merged.append(r)
            continue
        rid = str(r.get("id") or r.get("uuid") or "").strip()
        merged.append(details.get(rid) or r)
    return merged


def _load(token: str, server: str) -> None:
    from . import tezpos_api

    key = server.lower()
    try:
        today = timezone.localdate()
        receipts = (
            tezpos_api.get_stock_receipts(
                token,
                server,
                date_from=(today - timedelta(days=LOOKBACK_DAYS)).isoformat(),
                date_to=today.isoformat(),
                timeout=30,
                max_pages=400,
            )
            or []
        )
        receipts = _enrich_receipt_items(token, server, receipts)
        timeline = _build_timeline(receipts)
        with _lock:
            _timelines[key] = (time.time(), timeline)
        logger.info(
            "cost timeline server=%s products=%s receipts=%s",
            key,
            len(timeline),
            len(receipts),
        )
    except Exception:
        logger.exception("cost timeline load failed server=%s", key)
    finally:
        with _lock:
            _loading.discard(key)


def get_timeline(token: str, server: str):
    """Keshdagi tarix; eskirgan/yo‘q bo‘lsa fonda yangilaydi (so‘rovni kutdirmaydi)."""
    if not token or not server:
        return None
    key = server.lower()
    with _lock:
        hit = _timelines.get(key)
        stale = not hit or time.time() - hit[0] > TIMELINE_TTL
        if stale and key not in _loading:
            _loading.add(key)
            threading.Thread(
                target=_load, args=(token, server), name=f"cost-tl-{key[:20]}", daemon=True
            ).start()
    return hit[1] if hit else None


def ensure_timeline(token: str, server: str, *, wait: float = 18.0):
    """
    Tannarx tarixi tayyor bo‘lsin — tops/Excel uchun.
    Kesh bo‘sh yoki eskirgan bo‘lsa sinxron yuklaydi (yoki fondagi yuklashni kutadi).
    """
    if not token or not server:
        return None
    key = server.lower()
    with _lock:
        hit = _timelines.get(key)
        if hit and hit[1] and time.time() - hit[0] <= TIMELINE_TTL:
            return hit[1]
        already = key in _loading
        if not already:
            _loading.add(key)
    if not already:
        _load(token, server)
    else:
        deadline = time.time() + max(0.5, float(wait))
        while time.time() < deadline:
            with _lock:
                hit = _timelines.get(key)
                if hit and hit[1]:
                    return hit[1]
                if key not in _loading:
                    break
            time.sleep(0.25)
    with _lock:
        hit = _timelines.get(key)
        return hit[1] if hit else None


def cost_at(timeline, product_id: str, at: float | None) -> Decimal | None:
    """Sotuv vaqtigacha (shu kun/vaqt) bo‘lgan oxirgi kirim narxi."""
    if not timeline or not product_id or at is None:
        return None
    row = timeline.get(str(product_id))
    if not row:
        return None
    times, costs = row
    if not times or not costs:
        return None
    i = bisect.bisect_right(times, at)
    if i == 0:
        # Sotuv birinchi kirimdan oldin — eng erta ma’lum tannarx
        return costs[0]
    # i == len(times) ham: oxirgi kirimdan keyingi sotuv → oxirgi tannarx
    return costs[i - 1]


def _sale_items_for_cost(sale: dict) -> list:
    for key in ("items", "lines", "sale_items", "products", "details"):
        rows = sale.get(key)
        if isinstance(rows, list) and rows:
            return [x for x in rows if isinstance(x, dict)]
    return []


def annotate_sales(sales, token: str, server: str, *, wait_timeline: float = 0.0):
    """Sotuv qatorlariga sotuv paytidagi tannarxni (unit_cost) yozadi."""
    if not sales:
        return sales
    if wait_timeline and wait_timeline > 0:
        timeline = ensure_timeline(token, server, wait=wait_timeline)
    else:
        timeline = get_timeline(token, server)
    if not timeline:
        return sales
    rows = sales if isinstance(sales, list) else [sales]
    for sale in rows:
        if not isinstance(sale, dict):
            continue
        at = _ts(sale.get("completed_at") or sale.get("created_at") or sale.get("sold_at"))
        for it in _sale_items_for_cost(sale):
            if it.get("batch_allocations") or it.get("batches"):
                continue
            if any(
                it.get(k)
                for k in ("unit_cost", "cost_price", "purchase_price", "buy_price")
            ):
                # Placeholder 1 so‘m va h.k. ni tarixiy tannarx bilan almashtirish
                existing = _money(
                    it.get("unit_cost")
                    or it.get("cost_price")
                    or it.get("purchase_price")
                    or it.get("buy_price")
                )
                if existing > 1:
                    continue
            pid = it.get("product_id") or it.get("product")
            if isinstance(pid, dict):
                pid = pid.get("id")
            cost = cost_at(timeline, str(pid or ""), at)
            if cost is not None and cost > 0:
                it["unit_cost"] = str(cost)
    return sales
