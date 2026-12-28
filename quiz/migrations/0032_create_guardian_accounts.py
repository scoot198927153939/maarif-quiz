"""ينشئ حسابات الوكلاء المؤكدين الذين ليس لهم حساب (طلب المشرف: لا يبقى إلا الإرسال على الواتساب)."""
import secrets

from django.contrib.auth.hashers import make_password
from django.db import migrations
from django.db.models import Count


def _norm(raw):
    d = "".join(ch for ch in (raw or "") if ch.isdigit())
    if d.startswith("00"):
        d = d[2:]
    if d.startswith("222") and len(d) == 11:
        d = d[3:]
    return d if len(d) >= 7 else ""


def create_accounts(apps, schema_editor):
    Guardian = apps.get_model("quiz", "Guardian")
    User = apps.get_model("quiz", "User")
    for g in Guardian.objects.annotate(n=Count("students")).filter(n__gt=0, user__isnull=True):
        number = _norm(g.whatsapp) or _norm(g.phone)
        if not number or User.objects.filter(username=number).exists():
            continue
        pin = f"{secrets.randbelow(10000):04d}"
        user = User.objects.create(username=number, role="guardian", full_name=(g.name or "")[:150],
                                   password=make_password(pin), is_active=True)
        g.user, g.pin, g.sent_at = user, pin, None
        g.save(update_fields=["user", "pin", "sent_at"])


class Migration(migrations.Migration):
    dependencies = [("quiz", "0031_guardian_accounts")]
    operations = [migrations.RunPython(create_accounts, migrations.RunPython.noop)]
