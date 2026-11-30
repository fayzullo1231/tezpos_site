"""
Qarzdor telefonlarini bittalab Telegram kontaktga yozadi.

  python manage.py save_debtor_contacts --shop kuloloptom
  python manage.py save_debtor_contacts --shop kuloloptom --limit 30
  python manage.py save_debtor_contacts --shop kuloloptom --force

Eslatma: debt_group_listener ni to‘xtating (bir xil session).
"""
from __future__ import annotations

import asyncio

from asgiref.sync import sync_to_async
from django.core.management.base import BaseCommand

from accounts.models import ClientDebtor
from accounts.telethon_debt import (
    IMPORT_BETWEEN_SEC,
    _client_from_creds,
    _import_user_by_phone,
    _uz_phone_digits,
    apply_telegram_meta,
    telethon_configured,
    telethon_creds,
    telegram_display,
)


class Command(BaseCommand):
    help = "Qarzdor raqamlarini bittalab Telegram kontaktga saqlaydi"

    def add_arguments(self, parser):
        parser.add_argument("--shop", default="kuloloptom")
        parser.add_argument("--limit", type=int, default=0, help="0 = hammasi")
        parser.add_argument(
            "--force",
            action="store_true",
            help="ok bo‘lganlarni ham qayta import",
        )
        parser.add_argument(
            "--pause",
            type=float,
            default=IMPORT_BETWEEN_SEC,
            help="Raqamlar orasidagi sekund",
        )

    def handle(self, *args, **options):
        shop = str(options.get("shop") or "").strip().lower()
        if not shop or not telethon_configured(shop):
            self.stderr.write(self.style.ERROR(f"Telethon yo‘q: {shop}"))
            return
        asyncio.run(self._run(shop, options))

    async def _run(self, shop: str, options: dict):
        force = bool(options.get("force"))
        limit = int(options.get("limit") or 0)
        pause = float(options.get("pause") or IMPORT_BETWEEN_SEC)

        def _load():
            qs = ClientDebtor.objects.filter(shop_key=shop, is_active=True).exclude(
                phone=""
            )
            if not force:
                qs = qs.exclude(telegram_status="ok")
            qs = qs.order_by("telegram_checked_at", "id")
            if limit > 0:
                qs = qs[:limit]
            return list(qs)

        rows = await sync_to_async(_load)()
        self.stdout.write(f"Navbat: {len(rows)} ta ({shop}), pauza={pause}s")
        if not rows:
            return

        api_id, api_hash, session = await sync_to_async(telethon_creds)(shop)
        client = await _client_from_creds(api_id, api_hash, session)
        ok_n = 0
        fail_n = 0
        try:
            for i, row in enumerate(rows, 1):
                digits = _uz_phone_digits(row.phone)
                if not digits:
                    self.stdout.write(f"[{i}/{len(rows)}] skip phone {row.name}")
                    continue
                self.stdout.write(
                    f"[{i}/{len(rows)}] {row.name} {digits} ...", ending=" "
                )
                try:
                    meta = await _import_user_by_phone(
                        client, digits, str(row.name or "")
                    )
                except Exception as exc:
                    fail_n += 1
                    self.stdout.write(self.style.ERROR(f"xato {exc}"))
                    await asyncio.sleep(pause)
                    continue
                clean = {
                    k: v
                    for k, v in meta.items()
                    if k not in ("user", "_privacy", "_imported")
                }
                await apply_telegram_meta(row, clean)
                await sync_to_async(row.refresh_from_db)()
                if meta.get("ok"):
                    ok_n += 1
                    self.stdout.write(
                        self.style.SUCCESS(telegram_display(row) or "ok")
                    )
                else:
                    fail_n += 1
                    self.stdout.write(
                        self.style.WARNING(str(meta.get("error") or meta.get("status")))
                    )
                    if "flood" in str(meta.get("error") or "").lower():
                        self.stdout.write("FloodWait — to‘xtatildi")
                        break
                await asyncio.sleep(pause)
        finally:
            await client.disconnect()
        self.stdout.write(self.style.SUCCESS(f"Tayyor. ok={ok_n} fail={fail_n}"))
