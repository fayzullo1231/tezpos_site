"""
Qarzdor raqamlarini VCF qilib chiqaradi — telefon Telegramiga import qilish uchun.

  python manage.py export_debtor_vcf --shop kuloloptom --out /tmp/kuloloptom-debtors.vcf
"""
from __future__ import annotations

from pathlib import Path

from django.core.management.base import BaseCommand

from accounts.models import ClientDebtor
from accounts.telethon_debt import _uz_phone_digits


class Command(BaseCommand):
    help = "Qarzdor telefonlarini .vcf fayliga yozadi"

    def add_arguments(self, parser):
        parser.add_argument("--shop", default="kuloloptom")
        parser.add_argument("--out", default="/tmp/kuloloptom-debtors.vcf")
        parser.add_argument(
            "--pending-only",
            action="store_true",
            help="Faqat Telegram topilmaganlar",
        )

    def handle(self, *args, **options):
        shop = str(options["shop"]).strip().lower()
        out = Path(str(options["out"]))
        qs = ClientDebtor.objects.filter(shop_key=shop, is_active=True).exclude(
            phone=""
        )
        if options.get("pending_only"):
            qs = qs.exclude(telegram_status="ok")
        lines: list[str] = []
        n = 0
        for row in qs.order_by("name", "id"):
            digits = _uz_phone_digits(row.phone)
            if not digits:
                continue
            name = (row.name or "Mijoz").replace("\n", " ").strip()[:60] or "Mijoz"
            lines.append("BEGIN:VCARD")
            lines.append("VERSION:3.0")
            lines.append(f"FN:{name}")
            lines.append(f"N:{name};;;")
            lines.append(f"TEL;TYPE=CELL:+{digits}")
            lines.append("END:VCARD")
            n += 1
        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.stdout.write(self.style.SUCCESS(f"{n} ta kontakt → {out}"))
