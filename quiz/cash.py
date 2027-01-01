"""الصندوق: يومية المداخيل والمصاريف بدل ملف Excel (Brouillard de caisse). للمدير (الأدمن) فقط.

المداخيل اليومية من الأوصال لا تُكتب: تُحسب من وصولات الصباح والمساء المسجلة في التطبيق حسب تاريخها.
المصاريف والمداخيل الأخرى والسحب من البنك والإيداع فيه تُسجَّل هنا، والرصيد يُحسب وحده:
الرصيد = الوصولات + المداخيل الأخرى + السحب من البنك − المصاريف − الإيداع في البنك.
"""
import datetime
import io
from collections import defaultdict

from django import forms
from django.contrib import messages
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font

from .evening import _parse_date
from .excel import HEADER_FILL, HEADER_FONT, _clean
from .models import (
    CASH_BANK_IN, CASH_BANK_OUT, CASH_IN, CASH_KIND_CHOICES, CASH_OUT, CASH_PLUS, CASH_RECEIPTS_CODE,
    CashAccount, CashEntry, CashSettings, EveningPayment, TuitionPayment,
)
from .views import admin_required, xlsx_response

KIND_LABELS = dict(CASH_KIND_CHOICES)
IMPORT_KEY = "cash_import"
MONTHS_AR = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]


# ───────────── الحساب ─────────────

def receipts_by_day(start=None, end=None, settings=None):
    """{التاريخ: [الصباح، المساء]} لوصولات تدخل الصندوق بين التاريخين (شاملين)."""
    settings = settings or CashSettings.get()
    lo = settings.receipts_from
    if start and (lo is None or start > lo):
        lo = start
    out = defaultdict(lambda: [0, 0])
    for idx, (on, model) in enumerate([(settings.include_morning, TuitionPayment),
                                       (settings.include_evening, EveningPayment)]):
        if not on:
            continue
        qs = model.objects.all()
        if lo:
            qs = qs.filter(paid_on__gte=lo)
        if end:
            qs = qs.filter(paid_on__lte=end)
        for row in qs.values("paid_on").annotate(total=Sum("amount")):
            out[row["paid_on"]][idx] += row["total"] or 0
    return out


def _entry_totals(qs):
    """مجموع كل نوع من الحركات: {in, out, wd, dep}."""
    tot = {k: 0 for k in (CASH_IN, CASH_OUT, CASH_BANK_OUT, CASH_BANK_IN)}
    for row in qs.values("kind").annotate(total=Sum("amount")):
        tot[row["kind"]] = row["total"] or 0
    return tot


def balance_before(day, settings=None):
    """الرصيد في بداية يوم معيّن (كل ما قبله)."""
    settings = settings or CashSettings.get()
    t = _entry_totals(CashEntry.objects.filter(date__lt=day))
    rec = sum(m + e for m, e in receipts_by_day(None, day - datetime.timedelta(days=1), settings).values())
    return rec + t[CASH_IN] + t[CASH_BANK_OUT] - t[CASH_OUT] - t[CASH_BANK_IN]


def _period(request, settings):
    today = timezone.localdate()
    first = CashEntry.objects.order_by("date").values_list("date", flat=True).first()
    default_start = settings.receipts_from or first or today.replace(day=1)
    start = _parse_date(request.GET.get("from")) or default_start
    end = _parse_date(request.GET.get("to")) or max(today, start)
    if end < start:
        start, end = end, start
    return start, end


def summary(start, end, settings=None):
    settings = settings or CashSettings.get()
    opening = balance_before(start, settings)
    rec = receipts_by_day(start, end, settings)
    morning = sum(v[0] for v in rec.values())
    evening = sum(v[1] for v in rec.values())
    t = _entry_totals(CashEntry.objects.filter(date__gte=start, date__lte=end))
    closing = opening + morning + evening + t[CASH_IN] + t[CASH_BANK_OUT] - t[CASH_OUT] - t[CASH_BANK_IN]
    return {"opening": opening, "morning": morning, "evening": evening, "receipts": morning + evening,
            "other_in": t[CASH_IN], "out": t[CASH_OUT], "withdrawals": t[CASH_BANK_OUT], "deposits": t[CASH_BANK_IN],
            "closing": closing, "rec": rec}


def journal_rows(start, end, settings, account=None, q=""):
    """أسطر اليومية بالترتيب، مع سطر «الدخل اليومي من الأوصال» في بداية كل يوم فيه وصولات، والرصيد بعد كل سطر."""
    s = summary(start, end, settings)
    entries = CashEntry.objects.filter(date__gte=start, date__lte=end).select_related("account")
    filtered = bool(account or q)
    if account:
        entries = entries.filter(account=account)
    if q:
        entries = entries.filter(Q(note__icontains=q) | Q(account__name__icontains=q) | Q(account__code=q))
    by_day = defaultdict(list)
    for e in entries:
        by_day[e.date].append(e)
    days = sorted(set(by_day) | (set() if filtered else set(s["rec"])))
    rows, bal = [], s["opening"]
    for d in days:
        if not filtered and d in s["rec"]:
            m, ev = s["rec"][d]
            if m or ev:
                bal += m + ev
                rows.append({"date": d, "receipts": True, "morning": m, "evening": ev, "amount": m + ev,
                             "credit": m + ev, "balance": bal})
        for e in by_day[d]:
            bal += e.signed
            rows.append({"date": d, "entry": e, "amount": e.amount, "balance": bal,
                         "credit": e.amount if e.kind == CASH_IN else "", "debit": e.amount if e.kind == CASH_OUT else "",
                         "wd": e.amount if e.kind == CASH_BANK_OUT else "", "dep": e.amount if e.kind == CASH_BANK_IN else ""})
    return s, rows, filtered


# ───────────── النماذج ─────────────

class CashEntryForm(forms.ModelForm):
    account_code = forms.CharField(label="رمز الحساب", max_length=20)

    class Meta:
        model = CashEntry
        fields = ["date", "kind", "amount", "note"]
        widgets = {"date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and not self.is_bound:
            self.initial["account_code"] = self.instance.account.code

    def clean_account_code(self):
        raw = _clean(self.cleaned_data["account_code"])
        code = raw.split("—")[0].split(" ")[0].strip()
        acc = CashAccount.objects.filter(code=code).first()
        if not acc:
            raise forms.ValidationError("لا يوجد حساب بهذا الرمز. أضفه أولاً في «دليل الحسابات».")
        if acc.code == CASH_RECEIPTS_CODE:
            raise forms.ValidationError("الدخل اليومي من الأوصال يُحسب وحده من الوصولات، فلا يُكتب هنا.")
        return acc

    def save(self, commit=True):
        self.instance.account = self.cleaned_data["account_code"]
        return super().save(commit)


class CashAccountForm(forms.ModelForm):
    class Meta:
        model = CashAccount
        fields = ["code", "name", "default_kind", "active"]


class CashSettingsForm(forms.ModelForm):
    class Meta:
        model = CashSettings
        fields = ["receipts_from", "include_morning", "include_evening"]
        widgets = {"receipts_from": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")}


def _accounts_ctx():
    return list(CashAccount.objects.filter(active=True).exclude(code=CASH_RECEIPTS_CODE))


# ───────────── الصفحات ─────────────

@admin_required
def cash_home(request):
    settings = CashSettings.get()
    if request.method == "POST":
        form = CashEntryForm(request.POST)
        if form.is_valid():
            entry = form.save(commit=False)
            entry.recorded_by = request.user
            entry.save()
            messages.success(request, f"سُجّل: {entry.account.name} — {entry.amount} ({entry.get_kind_display()}).")
            return redirect(f"{reverse('cash_home')}?{request.GET.urlencode()}")
    else:
        form = CashEntryForm(initial={"date": timezone.localdate()})
    start, end = _period(request, settings)
    account = CashAccount.objects.filter(code=_clean(request.GET.get("account"))).first() if request.GET.get("account") else None
    q = _clean(request.GET.get("q"))
    s, rows, filtered = journal_rows(start, end, settings, account, q)
    if request.GET.get("export") == "xlsx":
        return _export(start, end, s, rows, filtered)
    return render(request, "quiz/cash/home.html", {
        "tab": "home", "form": form, "s": s, "rows": rows, "filtered": filtered, "start": start, "end": end,
        "account": account, "q": q, "accounts": _accounts_ctx(), "all_accounts": CashAccount.objects.all(),
        "settings": settings, "has_entries": CashEntry.objects.exists(),
        "kind_defaults": {a.code: a.default_kind for a in _accounts_ctx()},
    })


@admin_required
def cash_entry_edit(request, pk):
    entry = get_object_or_404(CashEntry.objects.select_related("account"), pk=pk)
    form = CashEntryForm(request.POST or None, instance=entry)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "حُفظ التعديل.")
        return redirect(request.POST.get("next") or "cash_home")
    return render(request, "quiz/cash/entry_edit.html", {"tab": "home", "form": form, "entry": entry,
                                                          "accounts": _accounts_ctx(), "next": request.GET.get("next", "")})


@admin_required
@require_POST
def cash_entry_delete(request, pk):
    entry = get_object_or_404(CashEntry, pk=pk)
    entry.delete()
    messages.success(request, "حُذف السطر.")
    return redirect(request.POST.get("next") or "cash_home")


@admin_required
def cash_report(request):
    """تقرير الفترة: مجموع كل حساب، وملخص كل شهر."""
    settings = CashSettings.get()
    start, end = _period(request, settings)
    s = summary(start, end, settings)
    by_acc = defaultdict(lambda: {k: 0 for k in (CASH_IN, CASH_OUT, CASH_BANK_OUT, CASH_BANK_IN)})
    names = {}
    for row in (CashEntry.objects.filter(date__gte=start, date__lte=end)
                .values("account__code", "account__name", "kind").annotate(total=Sum("amount"))):
        by_acc[row["account__code"]][row["kind"]] += row["total"] or 0
        names[row["account__code"]] = row["account__name"]
    accounts = [{"code": c, "name": names[c], "count": 0, **v, "net": v[CASH_IN] + v[CASH_BANK_OUT] - v[CASH_OUT] - v[CASH_BANK_IN]}
                for c, v in sorted(by_acc.items(), key=lambda kv: -(kv[1][CASH_OUT] + kv[1][CASH_BANK_IN]))]
    for a in accounts:
        a["count"] = CashEntry.objects.filter(date__gte=start, date__lte=end, account__code=a["code"]).count()
    months = []
    bal = s["opening"]
    cur = start.replace(day=1)
    while cur <= end:
        nxt = (cur.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
        lo, hi = max(cur, start), min(nxt - datetime.timedelta(days=1), end)
        rec = [v for d, v in s["rec"].items() if lo <= d <= hi]
        t = _entry_totals(CashEntry.objects.filter(date__gte=lo, date__lte=hi))
        m = {"label": f"{MONTHS_AR[cur.month - 1]} {cur.year}", "morning": sum(v[0] for v in rec),
             "evening": sum(v[1] for v in rec), "other_in": t[CASH_IN], "out": t[CASH_OUT],
             "withdrawals": t[CASH_BANK_OUT], "deposits": t[CASH_BANK_IN]}
        bal += m["morning"] + m["evening"] + m["other_in"] + m["withdrawals"] - m["out"] - m["deposits"]
        m["balance"] = bal
        months.append(m)
        cur = nxt
    if request.GET.get("export") == "xlsx":
        return _export_report(start, end, s, accounts, months)
    return render(request, "quiz/cash/report.html", {"tab": "report", "s": s, "start": start, "end": end,
                                                     "accounts": accounts, "months": months})


@admin_required
def cash_accounts(request):
    """دليل الحسابات: إضافة وتعديل، والإعدادات."""
    settings = CashSettings.get()
    edit = CashAccount.objects.filter(pk=request.GET.get("edit")).first() if request.GET.get("edit") else None
    form = CashAccountForm(instance=edit)
    sform = CashSettingsForm(instance=settings)
    if request.method == "POST":
        if request.POST.get("what") == "settings":
            sform = CashSettingsForm(request.POST, instance=settings)
            if sform.is_valid():
                sform.save()
                messages.success(request, "حُفظت إعدادات الصندوق.")
                return redirect("cash_accounts")
        else:
            inst = CashAccount.objects.filter(pk=request.POST.get("pk")).first() if request.POST.get("pk") else None
            form = CashAccountForm(request.POST, instance=inst)
            if form.is_valid():
                acc = form.save()
                messages.success(request, f"حُفظ الحساب {acc}.")
                return redirect("cash_accounts")
            edit = inst
    counts = dict(CashEntry.objects.values("account_id").annotate(n=Count("id")).values_list("account_id", "n"))
    accounts = list(CashAccount.objects.all())
    for a in accounts:
        a.n = counts.get(a.id, 0)
    return render(request, "quiz/cash/accounts.html", {"tab": "accounts", "form": form, "edit": edit,
                                                       "accounts": accounts, "sform": sform,
                                                       "receipts_code": CASH_RECEIPTS_CODE})


@admin_required
@require_POST
def cash_account_delete(request, pk):
    acc = get_object_or_404(CashAccount, pk=pk)
    if acc.entries.exists():
        messages.error(request, "لا يُحذف حساب عليه حركات. يمكنك إخفاؤه من القائمة بدل ذلك.")
    else:
        acc.delete()
        messages.success(request, "حُذف الحساب.")
    return redirect("cash_accounts")


# ───────────── استيراد ملف الصندوق ─────────────

HEADERS = {
    "date": ("date", "التاريخ"),
    "label": ("libellé", "libelle", "البيان"),
    "code": ("cpte", "compte", "الحساب", "الرمز"),
    "credit": ("credit", "crédit", "مدخول"),
    "debit": ("debit", "débit", "مصروف"),
    "wd": ("retrait", "سحب"),
    "dep": ("versmt b", "versmt", "versement", "إيداع"),
}
KIND_BY_COL = {"credit": CASH_IN, "debit": CASH_OUT, "wd": CASH_BANK_OUT, "dep": CASH_BANK_IN}


class ImportError_(Exception):
    pass


def open_workbook(data, password=""):
    """يفتح ملف Excel، ويفك حمايته بكلمة المرور إن كان محمياً."""
    if data[:4] == b"\xd0\xcf\x11\xe0":  # ملف مشفّر (أو xls قديم)
        if not password:
            raise ImportError_("الملف محمي بكلمة مرور: اكتبها في الخانة ثم أعد الرفع.")
        try:
            import msoffcrypto
        except ImportError:
            raise ImportError_("فك كلمة المرور غير متاح على الخادم. احفظ نسخة بلا كلمة مرور وارفعها.")
        try:
            office = msoffcrypto.OfficeFile(io.BytesIO(data))
            office.load_key(password=password)
            out = io.BytesIO()
            office.decrypt(out)
        except Exception:
            raise ImportError_("لم يُفتح الملف: كلمة المرور غير صحيحة، أو الملف ليس بصيغة xlsx.")
        data = out.getvalue()
    try:
        return load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    except Exception:
        raise ImportError_("تعذّرت قراءة الملف. ارفع ملف Excel بصيغة xlsx.")


def _norm(v):
    return _clean(v).lower().strip()


def _find_journal(wb):
    """الورقة التي فيها عناوين Cpte و Debit، ورقم سطر العناوين، وأرقام الأعمدة."""
    for ws in wb.worksheets:
        for r_idx, row in enumerate(ws.iter_rows(min_row=1, max_row=15, values_only=True), start=1):
            cells = [_norm(v) for v in row]
            cols = {}
            for key, names in HEADERS.items():
                for i, c in enumerate(cells):
                    if c in names and key not in cols:
                        cols[key] = i
            if "code" in cols and "debit" in cols and "date" in cols:
                return ws, r_idx, cols
    raise ImportError_("لم أجد ورقة اليومية: يجب أن يكون فيها سطر عناوين فيه Date و Cpte و Debit.")


def _amount(v):
    if v in (None, ""):
        return 0
    if isinstance(v, (int, float)):
        return int(round(v))
    txt = _clean(v).replace(" ", "").replace("\u00a0", "").replace(",", ".")
    try:
        return int(round(float(txt)))
    except ValueError:
        return 0


def _code(v):
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return _clean(v)


def parse_cash_workbook(wb):
    """يقرأ يومية الصندوق ودليل الحسابات. يرجع dict جاهزاً للمعاينة والحفظ."""
    ws, hdr, cols = _find_journal(wb)
    all_rows = list(ws.iter_rows(values_only=True))
    # مجاميع الملف نفسه (السطر الأول فوق العناوين) للمقارنة
    file_totals = {}
    for key in ("credit", "debit", "wd", "dep"):
        if key in cols:
            for row in all_rows[:hdr - 1]:
                v = row[cols[key]] if cols[key] < len(row) else None
                if isinstance(v, (int, float)):
                    file_totals[key] = int(round(v))
                    break
    note_cols = [i for i in range(cols.get("label", cols["code"])) if i not in (cols["date"],)]
    first_col = min(cols.values())
    entries, labels = [], {}
    skipped_receipts, receipts_credit, no_code = 0, 0, 0
    last_date = None
    for row in all_rows[hdr:]:
        row = list(row) + [None] * 30
        d = _parse_date(row[cols["date"]])
        code = _code(row[cols["code"]])
        amounts = {k: _amount(row[cols[k]]) for k in KIND_BY_COL if k in cols}
        if d:
            last_date = d
        if not code:
            if any(amounts.values()):
                no_code += 1
            continue
        if "label" in cols:
            lab = _clean(row[cols["label"]])
            if lab and not lab.startswith("#"):
                labels.setdefault(code, lab)
        if code == CASH_RECEIPTS_CODE:
            skipped_receipts += 1
            receipts_credit += amounts.get("credit", 0)
            continue
        day = d or last_date
        if not day:
            continue
        note = " — ".join(_clean(row[i]) for i in note_cols if i != first_col and _clean(row[i]) and not isinstance(row[i], (datetime.date, int, float)))
        for key, amt in amounts.items():
            if amt > 0:
                entries.append([day.isoformat(), code, KIND_BY_COL[key], amt, note[:255]])
            elif amt < 0:
                entries.append([day.isoformat(), code, CASH_OUT if key == "credit" else CASH_IN, -amt, note[:255]])
    # دليل الحسابات
    names = {}
    for sheet in wb.worksheets:
        if _norm(sheet.title).replace(" ", "") in ("listecaisse", "دليلالحسابات"):
            for row in sheet.iter_rows(values_only=True):
                if not row or len(row) < 2:
                    continue
                code, name = _code(row[0]), _clean(row[1])
                if code and name and code.isdigit():
                    names[code] = name
    for code, lab in labels.items():
        names.setdefault(code, lab)
    used = defaultdict(lambda: defaultdict(int))
    for _, code, kind, _, _ in entries:
        used[code][kind] += 1
    for code in {e[1] for e in entries}:
        names.setdefault(code, f"حساب {code}")
    kinds = {}
    for code in names:
        if used.get(code):
            kinds[code] = max(used[code].items(), key=lambda kv: kv[1])[0]
        else:
            kinds[code] = {"5502": CASH_BANK_OUT, "5506": CASH_BANK_IN, "5504": CASH_IN, "5505": CASH_IN,
                           "5511": CASH_IN}.get(code, CASH_OUT)
    totals = {k: 0 for k in (CASH_IN, CASH_OUT, CASH_BANK_OUT, CASH_BANK_IN)}
    for e in entries:
        totals[e[2]] += e[3]
    dates = [e[0] for e in entries]
    return {"sheet": ws.title, "entries": entries, "accounts": names, "kinds": kinds, "totals": totals,
            "file_totals": file_totals, "skipped_receipts": skipped_receipts, "receipts_credit": receipts_credit,
            "no_code": no_code, "first": min(dates) if dates else None, "last": max(dates) if dates else None}


@admin_required
def cash_import(request):
    preview = request.session.get(IMPORT_KEY)
    if request.method == "POST" and request.POST.get("action") == "upload":
        f = request.FILES.get("file")
        if not f:
            messages.error(request, "اختر ملف Excel.")
            return redirect("cash_import")
        try:
            wb = open_workbook(f.read(), request.POST.get("password", ""))
            preview = parse_cash_workbook(wb)
        except ImportError_ as exc:
            messages.error(request, str(exc))
            return redirect("cash_import")
        preview["filename"] = f.name
        request.session[IMPORT_KEY] = preview
        return redirect("cash_import")
    if request.method == "POST" and request.POST.get("action") == "cancel":
        request.session.pop(IMPORT_KEY, None)
        return redirect("cash_import")
    if request.method == "POST" and request.POST.get("action") == "confirm" and preview:
        n_acc, n_ent = _apply_import(preview, request.user)
        request.session.pop(IMPORT_KEY, None)
        messages.success(request, f"اكتمل الاستيراد: {n_ent} سطراً في اليومية، و{n_acc} حساباً جديداً.")
        return redirect("cash_home")
    ctx = {"tab": "import", "preview": preview, "imported_count": CashEntry.objects.filter(imported=True).count(),
           "manual_count": CashEntry.objects.filter(imported=False).count()}
    if preview:
        t, ft = preview["totals"], preview["file_totals"]
        ctx["checks"] = [
            ("المصاريف (Debit)", t[CASH_OUT], ft.get("debit")),
            ("المداخيل الأخرى (Credit دون الأوصال)", t[CASH_IN], None if ft.get("credit") is None else ft["credit"] - preview["receipts_credit"]),
            ("السحب من البنك (Retrait)", t[CASH_BANK_OUT], ft.get("wd")),
            ("الإيداع في البنك (Versmt B)", t[CASH_BANK_IN], ft.get("dep")),
        ]
        existing = set(CashAccount.objects.values_list("code", flat=True))
        ctx["new_accounts"] = sorted(c for c in preview["accounts"] if c not in existing)
        ctx["sample"] = preview["entries"][:15]
        ctx["kind_labels"] = KIND_LABELS
    return render(request, "quiz/cash/import.html", ctx)


@transaction.atomic
def _apply_import(preview, user):
    existing = {a.code: a for a in CashAccount.objects.all()}
    n_acc = 0
    for code, name in preview["accounts"].items():
        if code not in existing:
            existing[code] = CashAccount.objects.create(code=code, name=name[:150],
                                                        default_kind=preview["kinds"].get(code, CASH_OUT))
            n_acc += 1
    CashEntry.objects.filter(imported=True).delete()
    CashEntry.objects.bulk_create([
        CashEntry(date=datetime.date.fromisoformat(d), account=existing[code], kind=kind, amount=amt, note=note,
                  imported=True, recorded_by=user)
        for d, code, kind, amt, note in preview["entries"]
    ])
    settings = CashSettings.get()
    if not settings.receipts_from and preview["first"]:
        settings.receipts_from = datetime.date.fromisoformat(preview["first"])
        settings.save()
    return n_acc, len(preview["entries"])


# ───────────── Excel ─────────────

def _sheet_header(ws, headers, widths):
    ws.sheet_view.rightToLeft = True
    ws.append(headers)
    for i, c in enumerate(ws[ws.max_row], start=1):
        c.fill, c.font = HEADER_FILL, HEADER_FONT
        c.alignment = Alignment(horizontal="center")
        ws.column_dimensions[c.column_letter].width = widths[i - 1]


def _export(start, end, s, rows, filtered):
    wb = Workbook()
    ws = wb.active
    ws.title = "Brouillard de caisse"
    ws.append([f"الصندوق من {start:%d/%m/%Y} إلى {end:%d/%m/%Y}"])
    ws.append([])
    _sheet_header(ws, ["Numero", "Remarques", "Date", "Libellé", "Cpte", "Credit", "Debit", "Retrait", "Versmt B", "Solde"],
                  [8, 24, 12, 34, 8, 12, 12, 12, 12, 14])
    if not filtered:
        ws.append(["", "", start, "الرصيد في بداية الفترة", "", "", "", "", "", s["opening"]])
    for n, r in enumerate(rows, start=1):
        if r.get("receipts"):
            ws.append([n, f"صباح {r['morning']} / مساء {r['evening']}", r["date"], "الدخل اليومي من الأوصال",
                       CASH_RECEIPTS_CODE, r["amount"], "", "", "", "" if filtered else r["balance"]])
        else:
            e = r["entry"]
            ws.append([n, e.note, r["date"], e.account.name, e.account.code, r["credit"], r["debit"], r["wd"], r["dep"],
                       "" if filtered else r["balance"]])
        ws.cell(ws.max_row, 3).number_format = "DD/MM/YYYY"
    ws.append([])
    ws.append(["", "", "", "المجموع", "", s["receipts"] + s["other_in"], s["out"], s["withdrawals"], s["deposits"],
               "" if filtered else s["closing"]])
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    al = wb.create_sheet("ListeCaisse")
    _sheet_header(al, ["Code", "الحساب", "النوع المعتاد"], [10, 40, 30])
    for a in CashAccount.objects.all():
        al.append([int(a.code) if a.code.isdigit() else a.code, a.name, a.get_default_kind_display()])
    return xlsx_response(wb, f"caisse_{start:%Y%m%d}_{end:%Y%m%d}.xlsx")


def _export_report(start, end, s, accounts, months):
    wb = Workbook()
    ws = wb.active
    ws.title = "حسب الحساب"
    _sheet_header(ws, ["الرمز", "الحساب", "عدد الأسطر", "مصاريف", "مداخيل أخرى", "سحب من البنك", "إيداع في البنك"],
                  [10, 36, 10, 14, 14, 14, 14])
    for a in accounts:
        ws.append([a["code"], a["name"], a["count"], a[CASH_OUT], a[CASH_IN], a[CASH_BANK_OUT], a[CASH_BANK_IN]])
    ms = wb.create_sheet("حسب الشهر")
    _sheet_header(ms, ["الشهر", "وصولات الصباح", "وصولات المساء", "مداخيل أخرى", "سحب من البنك", "مصاريف",
                       "إيداع في البنك", "الرصيد آخر الشهر"], [16, 14, 14, 14, 14, 14, 14, 16])
    for m in months:
        ms.append([m["label"], m["morning"], m["evening"], m["other_in"], m["withdrawals"], m["out"], m["deposits"], m["balance"]])
    return xlsx_response(wb, f"caisse_rapport_{start:%Y%m%d}_{end:%Y%m%d}.xlsx")
