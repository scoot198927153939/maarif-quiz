"""محاسبة الحصص المسائية: صفحة الدفع (مبلغ + رقم وصل + الأشهر التي يخصّها، يُقسم بالتساوي)
وصفحة العرض لكل قسم (التلميذ وأرقامه، والأشهر من منتصف أكتوبر حتى منتصف يوليو، ومجموع ما دفع).
للمدير (الأدمن) فقط مثل باقي الحصص المسائية."""
from urllib.parse import quote

from django.contrib import messages
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from .attendance import _date
from .excel import HEADER_FILL, HEADER_FONT, _clean
from .models import (
    EVENING_PERIODS, EveningGroup, EveningMonthFee, EveningPayment, EveningStudent, evening_period_dates, evening_school_year,
)
from .views import admin_required, xlsx_response

SCHOOL = "مدارس المعارف الحرة"


def _year(request):
    try:
        return int(request.GET.get("year") or request.POST.get("year"))
    except (TypeError, ValueError):
        return evening_school_year()


def _year_ctx(year):
    return {"year": year, "year_label": f"{year}-{year + 1}", "prev_year": year - 1, "next_year": year + 1}


def _periods(year):
    out = []
    for i, name in enumerate(EVENING_PERIODS):
        start, end = evening_period_dates(year, i)
        last = end - timezone.timedelta(days=1)
        out.append({"index": i, "name": name, "start": start, "end": end,
                    "range": f"{start:%d/%m}–{last:%d/%m}"})
    return out


def _due_periods(student, periods, today):
    """الأشهر التي بدأت ولم يكن التلميذ قد سجّل بعد نهايتها."""
    reg = student.registered_on
    return [p["index"] for p in periods if p["start"] <= today and (reg is None or reg < p["end"])]


def _month_fees(students, year):
    """{رقم التلميذ: {رقم الشهر: المطلوب}} للأشهر التي غُيّر مطلوبها أو أُلغيت."""
    out = {}
    for mf in EveningMonthFee.objects.filter(student__in=students, year=year):
        out.setdefault(mf.student_id, {})[mf.month] = mf.amount
    return out


def _month_due(fee, overrides, n, half_first=False):
    """المطلوب في كل شهر: رسوم الشهر الخاصة إن وُجدت، وإلا الرسوم المعتادة
    (ونصفها في الشهر الأول لأقسام الباكالوريا)."""
    return [overrides.get(i, fee // 2 if half_first and i == 0 else fee) for i in range(n)]


def _account_rows(group, year):
    """لكل تلميذ: المدفوع في كل شهر، المجموع، المطلوب حتى اليوم، المتبقي، والأشهر غير المسدّدة."""
    periods = _periods(year)
    today = timezone.localdate()
    payments = list(EveningPayment.objects.filter(student__group=group, year=year))
    paid_ids = {p.student_id for p in payments}
    students = list(group.students.filter(Q(is_active=True) | Q(id__in=paid_ids)))
    overrides = _month_fees(students, year)
    by_student = {}
    for p in payments:
        cells = by_student.setdefault(p.student_id, [0] * len(periods))
        for i, share in p.shares.items():
            cells[i] += share
    rows = []
    for st in students:
        st.group = group
        fee = st.fee
        cells = by_student.get(st.id, [0] * len(periods))
        over = overrides.get(st.id, {})
        month_due = _month_due(fee, over, len(periods), group.half_first_month)
        due = [i for i in _due_periods(st, periods, today) if month_due[i]]
        unpaid = [i for i in due if cells[i] < month_due[i]]
        expected = sum(month_due[i] for i in due)
        total = sum(cells)
        has_fee = bool(fee) or bool(over)

        def state(i, a):
            if i in over and not over[i]:
                return "off"
            if month_due[i] and a >= month_due[i]:
                return "full"
            if a:
                return "part"
            return "late" if i in due else ""
        rows.append({
            "student": st, "fee": fee, "own_fee": st.monthly_fee is not None, "total": total, "expected": expected,
            "remaining": max(0, expected - total) if has_fee else None, "unpaid": unpaid,
            "unpaid_amount": sum(month_due[i] - cells[i] for i in unpaid),
            "cells": [{"amount": a, "state": state(i, a), "special": i in over, "due": month_due[i]}
                      for i, a in enumerate(cells)],
        })
    col_totals = [sum(r["cells"][i]["amount"] for r in rows) for i in range(len(periods))]
    return periods, rows, col_totals


# ---------------------------------------------------------------- صفحة العرض

@admin_required
def evening_accounts(request):
    group = EveningGroup.objects.first()
    if group is None:
        messages.error(request, "أضف قسماً مسائياً أولاً.")
        return redirect("evening_home")
    return redirect("evening_account", group_id=group.id)


@admin_required
def evening_account(request, group_id):
    group = get_object_or_404(EveningGroup, pk=group_id)
    year = _year(request)
    if request.method == "POST":
        try:
            group.monthly_fee = max(0, int(_clean(request.POST.get("monthly_fee")) or 0))
        except ValueError:
            messages.error(request, "اكتب الرسوم الشهرية رقماً، مثل 1500.")
        else:
            group.half_first_month = request.POST.get("half_first_month") == "1"
            group.save(update_fields=["monthly_fee", "half_first_month"])
            messages.success(request, f"الرسوم الشهرية للقسم {group}: {group.monthly_fee} أوقية"
                                      + (f"، والشهر الأول (أكتوبر) {group.monthly_fee // 2}." if group.half_first_month else "."))
        return redirect(f"{reverse('evening_account', args=[group.id])}?year={year}")
    periods, rows, col_totals = _account_rows(group, year)
    grand = sum(col_totals)
    if request.GET.get("export") == "xlsx":
        return xlsx_response(_account_workbook(group, year, periods, rows, col_totals),
                             f"accounts_{group.code}_{year}-{year + 1}.xlsx")
    return render(request, "quiz/evening/accounts.html", {
        "group": group, "groups": EveningGroup.objects.all(), "tab": "accounts", "periods": periods, "rows": rows,
        "col_totals": col_totals, "grand": grand, "n_late": sum(1 for r in rows if r["unpaid"]),
        "has_fees": any(r["remaining"] is not None for r in rows),
        "expected": sum(r["expected"] for r in rows), **_year_ctx(year),
    })


def _account_workbook(group, year, periods, rows, col_totals):
    wb = Workbook()
    ws = wb.active
    ws.title = group.code[:31]
    ws.sheet_view.rightToLeft = True
    ws.append([f"{SCHOOL} · محاسبة الحصص المسائية · {group.code} · {year}-{year + 1}"])
    head = ["#", "رقم القيد", "اسم التلميذ", "هاتف الوكيل", "الواتساب"]
    has_fees = any(r["remaining"] is not None for r in rows)
    head += [f"{p['name']} ({p['range']})" for p in periods] + ["المجموع"]
    if has_fees:
        head += ["الرسوم الشهرية", "المطلوب حتى اليوم", "المتبقي"]
    ws.append(head)
    fills = {"full": PatternFill("solid", fgColor="D9F2E3"), "part": PatternFill("solid", fgColor="FFF1D6"),
             "late": PatternFill("solid", fgColor="FDE2DF"), "off": PatternFill("solid", fgColor="E0E0E0")}
    for n, r in enumerate(rows, start=1):
        st = r["student"]
        line = [n, st.matricule, st.full_name, st.guardian_phone, st.whatsapp]
        line += [c["amount"] or ("ملغى" if c["state"] == "off" else None) for c in r["cells"]] + [r["total"]]
        if has_fees:
            line += [r["fee"] or None, r["expected"], r["remaining"]]
        ws.append(line)
        for i, c in enumerate(r["cells"]):
            if c["state"]:
                ws.cell(row=ws.max_row, column=6 + i).fill = fills[c["state"]]
    ws.append(["", "", "المجموع", "", ""] + col_totals + [sum(col_totals)])
    ws["A1"].font = Font(bold=True, size=13)
    for cell in ws[2]:
        cell.fill, cell.font = HEADER_FILL, HEADER_FONT
        cell.alignment = Alignment(horizontal="center", wrap_text=True)
    for cell in ws[ws.max_row]:
        cell.font = Font(bold=True)
    for i, w in enumerate([5, 12, 30, 14, 14] + [13] * len(periods) + [12, 12, 14, 12], start=1):
        ws.column_dimensions[ws.cell(row=2, column=i).column_letter].width = w
    return wb


@admin_required
def evening_late(request, group_id):
    """المتأخرون في الدفع: الأشهر التي بدأت ولم تُسدَّد كاملة، مع رسالة واتساب جاهزة للوكيل."""
    group = get_object_or_404(EveningGroup, pk=group_id)
    year = _year(request)
    periods, rows, _ = _account_rows(group, year)
    late = [r for r in rows if r["unpaid"]]
    for r in late:
        r["unpaid_names"] = "، ".join(EVENING_PERIODS[i] for i in r["unpaid"])
        st = r["student"]
        if st.wa_link:
            text = (f"السلام عليكم، نذكّركم بأن رسوم الحصص المسائية للتلميذ(ة) {st.full_name} ({group.code}) "
                    f"لم تُسدَّد كاملة عن: {r['unpaid_names']}. المبلغ المتبقي: {r['unpaid_amount']} أوقية. "
                    f"{SCHOOL}.")
            r["wa_message"] = f"{st.wa_link}?text={quote(text)}"
    return render(request, "quiz/evening/late.html", {
        "group": group, "groups": EveningGroup.objects.all(), "tab": "late", "rows": late,
        "has_fees": any(r["remaining"] is not None for r in rows),
        "total_late": sum(r["unpaid_amount"] for r in late), **_year_ctx(year),
    })


# ---------------------------------------------------------------- صفحة الدفع

@admin_required
def evening_pay(request, group_id):
    group = get_object_or_404(EveningGroup, pk=group_id)
    year = _year(request)
    students = list(group.students.filter(is_active=True))
    here = f"{reverse('evening_pay', args=[group.id])}?year={year}"
    if request.method == "POST":
        st = EveningStudent.objects.filter(group=group, pk=request.POST.get("student") or 0).first()
        if "set_fee" in request.POST and st:
            raw = _clean(request.POST.get("student_fee"))
            if raw and not raw.isdigit():
                messages.error(request, "اكتب الرسوم الشهرية رقماً، مثل 1500.")
            else:
                st.monthly_fee = int(raw) if raw else None
                st.save(update_fields=["monthly_fee"])
                st.group = group
                messages.success(request, f"الرسوم الشهرية لـ {st.full_name}: {st.fee} أوقية"
                                          + ("" if raw else " (رسوم القسم)") + ".")
            return redirect(f"{here}&student={st.id}")
        if "set_months" in request.POST and st:
            changed = []
            for i, name in enumerate(EVENING_PERIODS):
                raw = _clean(request.POST.get(f"due_{i}")).replace(" ", "")
                if raw and not raw.isdigit():
                    messages.error(request, f"المطلوب في شهر {name} يجب أن يكون رقماً.")
                    return redirect(f"{here}&student={st.id}")
                cancel = request.POST.get(f"off_{i}") == "1"
                if cancel or raw:
                    EveningMonthFee.objects.update_or_create(
                        student=st, year=year, month=i, defaults={"amount": 0 if cancel else int(raw)})
                    changed.append(name)
                else:
                    EveningMonthFee.objects.filter(student=st, year=year, month=i).delete()
            messages.success(request, f"تم حفظ الأشهر الخاصة لـ {st.full_name}"
                                      + (f": {'، '.join(changed)}." if changed else " (كل الأشهر بالرسوم المعتادة)."))
            return redirect(f"{here}&student={st.id}")
        receipt = _clean(request.POST.get("receipt_no"))[:40]
        months = sorted({int(m) for m in request.POST.getlist("months")
                         if m.isdigit() and int(m) < len(EVENING_PERIODS)})
        errors = []
        try:
            amount = int(_clean(request.POST.get("amount")).replace(" ", "") or 0)
        except ValueError:
            amount = 0
        # مبلغ كل شهر كما كتبه المستخدم؛ إن تُرك فارغاً يُقسم المبلغ بالتساوي
        per_month = {}
        for i in range(len(EVENING_PERIODS)):
            raw = _clean(request.POST.get(f"amt_{i}")).replace(" ", "")
            if raw:
                if not raw.isdigit():
                    errors.append(f"مبلغ شهر {EVENING_PERIODS[i]} يجب أن يكون رقماً.")
                elif int(raw) > 0:
                    per_month[i] = int(raw)
        if per_month:
            months = sorted(per_month)
            if not amount:
                amount = sum(per_month.values())
            elif sum(per_month.values()) != amount:
                errors.append(f"مجموع مبالغ الأشهر ({sum(per_month.values())}) لا يساوي المبلغ المدفوع ({amount}).")
        if st is None:
            errors.append("اختر التلميذ.")
        if amount <= 0:
            errors.append("اكتب المبلغ المدفوع رقماً أكبر من 0.")
        if not receipt:
            errors.append("اكتب رقم الوصل.")
        elif EveningPayment.objects.filter(receipt_no__iexact=receipt, year=year).exists():
            errors.append(f"رقم الوصل {receipt} مسجّل من قبل. تأكد من الرقم.")
        if not months:
            errors.append("حدد الشهر أو الأشهر التي يخصّها الدفع.")
        if errors:
            for e in errors:
                messages.error(request, e)
            return render(request, "quiz/evening/pay.html", _pay_ctx(group, year, students, st, request.POST))
        stored = ",".join(f"{i}:{a}" for i, a in per_month.items()) if per_month else ",".join(map(str, months))
        p = EveningPayment.objects.create(
            student=st, year=year, amount=amount, receipt_no=receipt, months=stored,
            paid_on=_date(request.POST.get("paid_on")), note=_clean(request.POST.get("note"))[:255],
            recorded_by=request.user,
        )
        shares = p.shares
        detail = "، ".join(f"{EVENING_PERIODS[i]} {a}" for i, a in shares.items())
        messages.success(request, f"تم تسجيل وصل {receipt} للتلميذ {st.full_name}: {amount} أوقية ({detail}).")
        return redirect(f"{here}&student={st.id}&saved={p.id}")
    st = EveningStudent.objects.filter(group=group, pk=request.GET.get("student") or 0).first()
    return render(request, "quiz/evening/pay.html", _pay_ctx(group, year, students, st, None,
                                                            saved=request.GET.get("saved")))


def _pay_ctx(group, year, students, student, data, saved=None):
    periods = _periods(year)
    history = []
    if student:
        student.group = group
        history = list(student.payments.filter(year=year))
        paid = [0] * len(periods)
        for p in history:
            for i, a in p.shares.items():
                paid[i] += a
        over = _month_fees([student], year).get(student.id, {})
        for per in periods:
            i = per["index"]
            per["paid"] = paid[i]
            per["special"] = i in over
            per["off"] = i in over and not over[i]
            per["custom"] = over[i] if i in over and over[i] else ""
            per["due"] = over.get(i, student.fee // 2 if group.half_first_month and i == 0 else student.fee)
    recent = (EveningPayment.objects.filter(student__group=group, year=year)
              .select_related("student").order_by("-created_at")[:20])
    picked = set(data.getlist("months")) if data else set()
    for per in periods:
        per["amt"] = _clean(data.get(f"amt_{per['index']}")) if data else ""
        per["checked"] = str(per["index"]) in picked or bool(per["amt"])
    return {
        "group": group, "groups": EveningGroup.objects.all(), "tab": "pay", "students": students,
        "student": student, "periods": periods, "history": history, "recent": recent,
        "form": data or {}, "months_open": bool(student and any(p.get("special") for p in periods)), "today": timezone.localdate(), "saved": saved,
        "history_total": sum(p.amount for p in history), **_year_ctx(year),
    }


@admin_required
@require_POST
def evening_payment_delete(request, pk):
    p = get_object_or_404(EveningPayment.objects.select_related("student"), pk=pk)
    st = p.student
    p.delete()
    messages.success(request, f"تم حذف وصل {p.receipt_no} ({p.amount} أوقية) للتلميذ {st.full_name}.")
    return redirect(f"{reverse('evening_pay', args=[st.group_id])}?year={p.year}&student={st.id}")


@admin_required
def evening_receipt(request, pk):
    p = get_object_or_404(EveningPayment.objects.select_related("student__group", "recorded_by"), pk=pk)
    periods = _periods(p.year)
    lines = [{"name": periods[i]["name"], "range": periods[i]["range"], "amount": a} for i, a in p.shares.items()]
    return render(request, "quiz/evening/receipt.html", {"p": p, "lines": lines, "school": SCHOOL,
                                                         **_year_ctx(p.year)})


# ---------------------------------------------------------------- إدخال عدة وصولات دفعة واحدة

BULK_KEY = "evening_bulk_receipts"
_DATE_RE = __import__("re").compile(r"^\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}$")


def _parse_bulk(text):
    """كل سطر: التاريخ، رقم الوصل، المبلغ، رقم القيد، الاسم (بهذا الترتيب، والخانات الفارغة تُتجاهل)."""
    from .evening import _parse_date
    rows, errors = [], []
    for n, line in enumerate((text or "").splitlines(), start=1):
        cells = [c.strip() for c in line.split("\t") if c.strip()]
        if not cells:
            continue
        if not _DATE_RE.match(cells[0]):
            continue  # سطر العناوين أو ملاحظة
        if len(cells) < 4:
            errors.append(f"السطر {n}: يجب أن يكون فيه التاريخ ورقم الوصل والمبلغ ورقم القيد.")
            continue
        day = _parse_date(cells[0])
        amount = cells[2].replace(" ", "").replace("\u00a0", "").replace("\u202f", "").replace(",", "")
        if day is None or not amount.isdigit():
            errors.append(f"السطر {n}: التاريخ أو المبلغ غير مفهوم ({cells[0]} / {cells[2]}).")
            continue
        rows.append({"line": n, "date": day.isoformat(), "receipt": cells[1][:40], "amount": int(amount),
                     "matricule": cells[3], "name": " ".join(cells[4:])})
    return rows, errors


def _check_bulk(group, year, rows, months):
    from .evening_update import name_similarity
    students = list(group.students.all())
    by_mat = {s.matricule: s for s in students}
    start, _e = evening_period_dates(year, 0)
    _s, end = evening_period_dates(year, len(EVENING_PERIODS) - 1)
    seen = set()
    for r in rows:
        r["errors"], r["warnings"] = [], []
        st = by_mat.get(r["matricule"])
        if st and r["name"] and name_similarity(st.full_name, r["name"]) < 0.8:
            r["warnings"].append(f"الاسم في الموقع: {st.full_name}")
        if st is None and r["name"]:
            best = max(students, key=lambda s: name_similarity(s.full_name, r["name"]), default=None)
            if best and name_similarity(best.full_name, r["name"]) >= 0.9:
                st = best
                r["warnings"].append(f"رقم القيد في الموقع {best.matricule} (طابقته بالاسم)")
        r["student"] = st
        if st is None:
            r["errors"].append("لا يوجد تلميذ بهذا الرقم ولا بهذا الاسم في القسم")
        key = r["receipt"].lower()
        if key in seen:
            r["errors"].append("رقم الوصل مكرر في اللائحة")
        seen.add(key)
        if EveningPayment.objects.filter(receipt_no__iexact=r["receipt"], year=year).exists():
            r["errors"].append("رقم الوصل مسجّل من قبل في الموقع")
        day = timezone.datetime.fromisoformat(r["date"]).date()
        if not (start - timezone.timedelta(days=60) <= day <= end):
            r["warnings"].append(f"التاريخ {day:%d/%m/%Y} خارج السنة الدراسية {year}-{year + 1}")
        if st and months:
            paid = set()
            for p in st.payments.filter(year=year):
                paid |= set(p.shares)
            already = [EVENING_PERIODS[i] for i in months if i in paid]
            if already:
                r["warnings"].append("دفع من قبل عن: " + "، ".join(already))
    return rows


@admin_required
def evening_pay_bulk(request, group_id):
    group = get_object_or_404(EveningGroup, pk=group_id)
    year = _year(request)
    here = f"{reverse('evening_pay_bulk', args=[group.id])}?year={year}"
    ctx = {"group": group, "tab": "pay", "periods": _periods(year), **_year_ctx(year)}
    if request.method == "POST" and request.POST.get("step") == "apply":
        saved = request.session.get(BULK_KEY) or {}
        if saved.get("group") != group.id or saved.get("year") != year:
            messages.error(request, "انتهت المعاينة. الصق اللائحة مرة أخرى.")
            return redirect(here)
        months = saved["months"]
        rows = _check_bulk(group, year, saved["rows"], months)
        for r in rows:
            raw = _clean(request.POST.get(f"date_{r['line']}"))
            if raw:
                r["date"] = raw
        done, skipped = [], []
        for r in rows:
            if r["errors"] or request.POST.get(f"skip_{r['line']}"):
                skipped.append(r["receipt"])
                continue
            n = len(months)
            base, extra = divmod(r["amount"], n)
            shares = [base + (1 if k < extra else 0) for k in range(n)]
            EveningPayment.objects.create(
                student=r["student"], year=year, amount=r["amount"], receipt_no=r["receipt"],
                months=",".join(f"{i}:{a}" for i, a in zip(months, shares)),
                paid_on=_date(r["date"]), recorded_by=request.user)
            done.append(r["receipt"])
        request.session.pop(BULK_KEY, None)
        msg = f"تم تسجيل {len(done)} وصل عن {'، '.join(EVENING_PERIODS[i] for i in months)}"
        messages.success(request, msg + (f": {done[0]} … {done[-1]}." if done else "."))
        if skipped:
            messages.warning(request, "لم تُسجَّل: " + "، ".join(skipped))
        return redirect(f"{reverse('evening_pay', args=[group.id])}?year={year}")
    if request.method == "POST":
        months = sorted({int(m) for m in request.POST.getlist("months")
                         if m.isdigit() and int(m) < len(EVENING_PERIODS)})
        rows, errors = _parse_bulk(request.POST.get("text"))
        if not months:
            errors.append("اختر الشهر الذي تخصّه هذه الوصولات.")
        if not rows and not errors:
            errors.append("الصق الوصولات أولاً.")
        if errors:
            for e in errors[:15]:
                messages.error(request, e)
            return render(request, "quiz/evening/pay_bulk.html", {**ctx, "text": request.POST.get("text", ""),
                                                                  "months": months})
        request.session[BULK_KEY] = {"group": group.id, "year": year, "months": months, "rows": rows}
        return redirect(here)
    if request.GET.get("reset"):
        request.session.pop(BULK_KEY, None)
        return redirect(here)
    saved = request.session.get(BULK_KEY)
    if saved and saved.get("group") == group.id and saved.get("year") == year:
        rows = _check_bulk(group, year, saved["rows"], saved["months"])
        for r in rows:
            r["day"] = timezone.datetime.fromisoformat(r["date"]).date()
        ctx.update(rows=rows, months_label="، ".join(EVENING_PERIODS[i] for i in saved["months"]),
                   ok=sum(1 for r in rows if not r["errors"]), total=sum(r["amount"] for r in rows if not r["errors"]))
    return render(request, "quiz/evening/pay_bulk.html", ctx)
