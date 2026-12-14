"""
String sessionni SHU serverda yaratadi (bir IP).
Contabo:

  cd /opt/tezpos_site && source .venv/bin/activate
  python manage.py telegram_login --shop usmon          # Komron
  python manage.py telegram_login --shop kuloloptom     # Kulol Optom shared
  python manage.py telegram_login --shop kuloloptomuz   # kuloloptomuz

Telefon kodi shu akkaunt Telegramiga keladi. 2FA bo‘lsa parol so‘raydi.
Keyin: systemctl restart tezpos-debt-listener
"""
from __future__ import annotations

from django.core.management.base import BaseCommand

from accounts.models import DebtSmsTemplate
from accounts.telethon_debt import (
    SHARED_TELETHON_SHOPS,
    _clean_cred,
    _creds_from_tpl,
    _creds_ok,
    _global_creds,
)


class Command(BaseCommand):
    help = "Userbot uchun yangi String sessionni serverda yaratadi"

    def add_arguments(self, parser):
        parser.add_argument("--shop", default="usmon")

    def handle(self, *args, **options):
        shop = (options.get("shop") or "usmon").strip().lower()
        if shop == "kuloloptom-2":
            shop = "kuloloptom"
        if shop in ("import", "importproduct", "importoptom") or shop.startswith("import"):
            shop = "usmon"
        tpl = DebtSmsTemplate.objects.filter(shop_key__iexact=shop).first()
        if tpl is None and shop != "usmon":
            tpl = DebtSmsTemplate.objects.filter(shop_key__iexact="usmon").first()
            if tpl is not None:
                shop = "usmon"
        if tpl is None:
            tpl = DebtSmsTemplate(shop_key=shop)
        api_id, api_hash, _old = _creds_from_tpl(tpl)
        g_id, g_hash, _g = _global_creds()
        if not api_id or not str(api_id).isdigit():
            api_id = _clean_cred(tpl.telethon_api_id) or g_id
        if not api_hash:
            api_hash = _clean_cred(tpl.telethon_api_hash) or g_hash
        if not api_id or not api_hash or not str(api_id).isdigit():
            self.stderr.write(
                "API ID/Hash yo‘q. Avval saytda Usmon Shabloniga API ni yozing."
            )
            return

        from telethon.sessions import StringSession
        from telethon.sync import TelegramClient

        hint = "Kulol Optom" if shop in SHARED_TELETHON_SHOPS or shop == "kuloloptom" else (
            "kuloloptomuz" if shop == "kuloloptomuz" else "Komron"
        )
        self.stdout.write(
            f"shop={shop} ({hint}) api_id={api_id}. Telefon +998... formatida."
        )
        self.stdout.write("Kod faqat shu serverda kiritiladi. Boshqa joyda session ochilmasin.")
        client = TelegramClient(StringSession(), int(api_id), str(api_hash))
        client.start()
        session = client.session.save()
        me = client.get_me()
        client.disconnect()
        username = (getattr(me, "username", None) or "") or ""
        first = (getattr(me, "first_name", None) or "") or ""
        last = (getattr(me, "last_name", None) or "") or ""
        display = ("@" + username) if username else (first + " " + last).strip() or hint
        tpl.telethon_api_id = str(api_id)[:32]
        tpl.telethon_api_hash = str(api_hash)[:80]
        tpl.telethon_session = session
        tpl.telethon_user = display[:180]
        tpl.save()
        if not _creds_ok(str(api_id), str(api_hash), session):
            self.stderr.write("Session saqlanmadi.")
            return
        # Kulol shared: .env TELETHON_SESSION ni ham yangilash (env fallback)
        if shop in SHARED_TELETHON_SHOPS or shop == "kuloloptom":
            try:
                from pathlib import Path

                env_path = Path("/opt/tezpos_site/.env")
                if env_path.is_file():
                    raw = env_path.read_text(encoding="utf-8", errors="ignore")
                    lines = []
                    seen = False
                    for ln in raw.splitlines():
                        if ln.startswith("TELETHON_SESSION="):
                            lines.append("TELETHON_SESSION=" + session)
                            seen = True
                        else:
                            lines.append(ln)
                    if not seen:
                        lines.append("TELETHON_SESSION=" + session)
                    if str(api_id).isdigit():
                        found_id = False
                        out = []
                        for ln in lines:
                            if ln.startswith("TELETHON_API_ID="):
                                out.append("TELETHON_API_ID=" + str(api_id))
                                found_id = True
                            else:
                                out.append(ln)
                        lines = out
                        if not found_id:
                            lines.append("TELETHON_API_ID=" + str(api_id))
                    if api_hash:
                        found_h = False
                        out = []
                        for ln in lines:
                            if ln.startswith("TELETHON_API_HASH="):
                                out.append("TELETHON_API_HASH=" + str(api_hash))
                                found_h = True
                            else:
                                out.append(ln)
                        lines = out
                        if not found_h:
                            lines.append("TELETHON_API_HASH=" + str(api_hash))
                    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                    self.stdout.write(".env TELETHON_SESSION yangilandi")
            except Exception as exc:
                self.stderr.write(f".env yozilmadi: {exc}")
        self.stdout.write(self.style.SUCCESS(f"Saqlandi: {display}"))
        self.stdout.write("Keyin: systemctl restart tezpos-debt-listener")
