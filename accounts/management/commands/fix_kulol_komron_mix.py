"""
Kulol Optom sessionini Komron (usmon/import) shablonlaridan chiqaradi.
Komron qayta login qilishi kerak: python manage.py telegram_login --shop usmon

  cd /opt/tezpos_site && .venv/bin/python manage.py fix_kulol_komron_mix
  systemctl restart tezpos-debt-listener
"""
from __future__ import annotations

from django.core.management.base import BaseCommand

from accounts.models import DebtSmsTemplate
from accounts.telethon_debt import USMON_FAMILY_KEYS, _kulol_shared_creds, _creds_ok


class Command(BaseCommand):
    help = "Komron shop sessionidan Kulol Optom userbotini olib tashlaydi"

    def handle(self, *args, **options):
        kulol = DebtSmsTemplate.objects.filter(shop_key__iexact="kuloloptom").first()
        if kulol is None:
            kulol = DebtSmsTemplate(shop_key="kuloloptom")

        # Kulol shared creds (.env yoki usmonda qolib ketgan) → kuloloptom ga
        shared = _kulol_shared_creds()
        donor = None
        for key in ("usmon", "import", "importproduct", "importoptom"):
            row = DebtSmsTemplate.objects.filter(shop_key__iexact=key).first()
            if not row:
                continue
            user = (row.telethon_user or "").lower()
            if "kulol" in user or "kuloloptom" in user:
                donor = row
                break

        if donor and (donor.telethon_session or "").strip():
            kulol.telethon_api_id = (donor.telethon_api_id or "")[:32]
            kulol.telethon_api_hash = (donor.telethon_api_hash or "")[:80]
            kulol.telethon_session = donor.telethon_session
            kulol.telethon_user = (donor.telethon_user or "@kuloloptom_admin")[:180]
            kulol.save()
            self.stdout.write(
                self.style.SUCCESS(
                    f"kuloloptom saqlandi: {kulol.telethon_user}"
                )
            )
        elif _creds_ok(*shared) and not (kulol.telethon_session or "").strip():
            kulol.telethon_api_id = str(shared[0])[:32]
            kulol.telethon_api_hash = str(shared[1])[:80]
            kulol.telethon_session = shared[2]
            kulol.telethon_user = "@kuloloptom_admin"
            kulol.save()
            self.stdout.write(
                self.style.SUCCESS("kuloloptom .env sessiondan to'ldirildi")
            )
        elif (kulol.telethon_session or "").strip():
            self.stdout.write(f"kuloloptom allaqachon: {kulol.telethon_user or '-'}")
        else:
            self.stderr.write("Kulol session topilmadi — avval telegram_login --shop kuloloptom")

        cleared = []
        keys = set(USMON_FAMILY_KEYS) | {"usmon", "import", "importproduct", "importoptom"}
        for row in DebtSmsTemplate.objects.filter(shop_key__in=keys):
            user = (row.telethon_user or "").lower()
            sess = (row.telethon_session or "").strip()
            if not sess:
                continue
            if "kulol" in user or "kuloloptom" in user:
                row.telethon_session = ""
                row.telethon_user = ""
                # API juftligini qoldiramiz — Komron qayta login uchun
                row.save(update_fields=["telethon_session", "telethon_user"])
                cleared.append(row.shop_key)

        if cleared:
            self.stdout.write(
                self.style.WARNING(
                    "Komron shablonlaridan Kulol chiqarildi: " + ", ".join(sorted(cleared))
                )
            )
            self.stdout.write(
                "Keyin: python manage.py telegram_login --shop usmon  (Komron telefoni)"
            )
        else:
            self.stdout.write("Komron shablonlarida Kulol session yo'q edi")

        self.stdout.write("Keyin: systemctl restart tezpos-debt-listener")
