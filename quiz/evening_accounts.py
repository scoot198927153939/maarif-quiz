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
    """الأشهر التي بدأت ولم يكن التلميذ قد سجّل بعد نهايتها، ولم تبدأ بعد انسحابه."""
    reg, left = student.registered_on, student.withdrawn_on
    return [p["index"] for p in periods if p["start"] <= today and (reg is None or reg < p["end"])
            and (left is None or p["start"] < left)]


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
    students = list(group.students.filter(Q(is_active=True) | Q(id__in=paid_ids) | Q(withdrawn_on__isnull=False)))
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
        if st.free_by:  # مجاني: لا يُطلب منه شيء
            month_due, over = [0] * len(periods), {}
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
        "expected": sum(r["expected"] for r in rows),
        "refunded": sum(r["student"].refund_amount for r in rows if r["student"].withdrawn_on), **_year_ctx(year),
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
        name = st.full_name + (f" ({st.get_free_by_display()})" if st.free_by else "")
        if st.withdrawn_on:
            name += f" (منسحب {st.withdrawn_on:%d/%m/%Y}" + (f"، أُرجع {st.refund_amount}" if st.refund_amount else "") + ")"
        line = [n, st.matricule, name, st.guardian_phone, st.whatsapp]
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
    students = list(group.students.filter(Q(is_active=True) | Q(withdrawn_on__isnull=False)))
    here = f"{reverse('evening_pay', args=[group.id])}?year={year}"
    if request.method == "POST":
        st = EveningStudent.objects.filter(group=group, pk=request.POST.get("student") or 0).first()
        if "set_free" in request.POST and st:
            choice = request.POST.get("free_by", "")
            st.free_by = choice if choice in dict(EveningStudent.FREE_CHOICES) else ""
            st.free_note = _clean(request.POST.get("free_note"))[:255] if st.free_by else ""
            st.save(update_fields=["free_by", "free_note"])
            messages.success(request, f"{st.full_name}: {st.get_free_by_display()}"
                                      + (". لا يُطلب منه شيء في المحاسبة ولا يظهر مع المتأخرين." if st.free_by else "."))
            return redirect(f"{here}&student={st.id}")
        if "withdraw" in request.POST and st:
            raw = "".join(ch for ch in _clean(request.POST.get("refund_amount")) if ch.isdigit())
            refunded = request.POST.get("refunded") == "1"
            if refunded and not raw:
                messages.error(request, "اكتب المبلغ الذي أُرجع له.")
                return redirect(f"{here}&student={st.id}")
            st.withdrawn_on = _date(request.POST.get("withdrawn_on"))
            st.refund_amount = int(raw) if refunded else 0
            st.refund_note = _clean(request.POST.get("refund_note"))[:255]
            st.is_active = False
            st.save(update_fields=["withdrawn_on", "refund_amount", "refund_note", "is_active"])
            messages.success(request, f"سُجّل انسحاب {st.full_name} بتاريخ {st.withdrawn_on:%d/%m/%Y}"
                                      + (f"، وأُرجع له {st.refund_amount} أوقية." if st.refund_amount else "، بدون إرجاع مبلغ.")
                                      + " لن يظهر في الغياب، ويبقى في المحاسبة.")
            return redirect(f"{here}&student={st.id}")
        if "unwithdraw" in request.POST and st:
            st.withdrawn_on, st.refund_amount, st.refund_note, st.is_active = None, 0, "", True
            st.save(update_fields=["withdrawn_on", "refund_amount", "refund_note", "is_active"])
            messages.success(request, f"أُلغي انسحاب {st.full_name}، وعاد إلى لائحة الغياب.")
            return redirect(f"{here}&student={st.id}")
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
        "group": group, "groups": EveningGroup.objects.all(), "tab": "pay", "students": students, "free_choices": EveningStudent.FREE_CHOICES,
        "student": student, "periods": periods, "history": history, "recent": recent,
        "form": data or {}, "months_open": bool(student and any(p.get("special") for p in periods)), "today": timezone.localdate(), "saved": saved,
        "history_total": sum(p.amount for p in history), **_year_ctx(year),
    }


@admin_required
def evening_payment_edit(request, pk):
    """تعديل دفعة مسجّلة: التلميذ، التاريخ، رقم الوصل، الأشهر ومبلغ كل شهر، الملاحظة."""
    p = get_object_or_404(EveningPayment.objects.select_related("student__group"), pk=pk)
    group = p.student.group
    year = p.year
    periods = _periods(year)
    students = list(group.students.filter(Q(is_active=True) | Q(withdrawn_on__isnull=False) | Q(pk=p.student_id)))
    back = f"{reverse('evening_pay', args=[group.id])}?year={year}&student={p.student_id}"
    shares = p.shares
    if request.method == "POST":
        errors = []
        st = next((s for s in students if str(s.id) == request.POST.get("student")), None)
        receipt = _clean(request.POST.get("receipt_no"))[:40]
        per_month = {}
        for i in range(len(EVENING_PERIODS)):
            raw = _clean(request.POST.get(f"amt_{i}")).replace(" ", "")
            if raw:
                if not raw.isdigit():
                    errors.append(f"مبلغ شهر {EVENING_PERIODS[i]} يجب أن يكون رقماً.")
                elif int(raw) > 0:
                    per_month[i] = int(raw)
        if st is None:
            errors.append("اختر التلميذ.")
        if not receipt:
            errors.append("اكتب رقم الوصل.")
        elif EveningPayment.objects.filter(receipt_no__iexact=receipt, year=year).exclude(pk=p.pk).exists():
            errors.append(f"رقم الوصل {receipt} مسجّل لدفعة أخرى.")
        if not per_month:
            errors.append("اكتب مبلغ شهر واحد على الأقل.")
        if errors:
            for e in errors:
                messages.error(request, e)
            shares = per_month or shares
        else:
            old = f"{p.receipt_no} · {p.amount} · {p.months_label}"
            p.student = st
            p.receipt_no = receipt
            p.amount = sum(per_month.values())
            p.months = ",".join(f"{i}:{a}" for i, a in sorted(per_month.items()))
            p.paid_on = _date(request.POST.get("paid_on"))
            p.note = _clean(request.POST.get("note"))[:255]
            p.save()
            messages.success(request, f"تم تعديل الوصل ({old}) ← {p.receipt_no} · {p.amount} أوقية · {p.months_label}.")
            return redirect(f"{reverse('evening_pay', args=[group.id])}?year={year}&student={st.id}")
    dues = _student_dues(p.student, group)
    for per in periods:
        per["amt"] = shares.get(per["index"], "")
        per["due"] = dues[per["index"]]
    return render(request, "quiz/evening/payment_edit.html", {
        "p": p, "group": group, "students": students, "periods": periods, "back": back, "tab": "pay",
        **_year_ctx(year),
    })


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


# ---------------------------------------------------------------- إدخال عدة وصولات ومراجعتها

BULK_KEY = "evening_bulk_receipts"
_DATE_RE = __import__("re").compile(r"^\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}$")
_CODE_RE = __import__("re").compile(r"^[A-Za-z0-9_]+$")


def _parse_bulk(text):
    """كل سطر: التاريخ، رقم الوصل، المبلغ، رقم القيد، الاسم، والقسم (اختياري). الخانات الفارغة تُتجاهل."""
    from .evening import _parse_date
    rows, errors = [], []
    for n, line in enumerate((text or "").splitlines(), start=1):
        cells = [c.strip() for c in line.split("\t") if c.strip()]
        if not cells or not _DATE_RE.match(cells[0]):
            continue  # سطر العناوين أو ملاحظة
        if len(cells) < 4:
            errors.append(f"السطر {n}: يجب أن يكون فيه التاريخ ورقم الوصل والمبلغ ورقم القيد.")
            continue
        day = _parse_date(cells[0])
        amount = "".join(ch for ch in cells[2] if ch.isdigit())
        if day is None or not amount:
            errors.append(f"السطر {n}: التاريخ أو المبلغ غير مفهوم ({cells[0]} / {cells[2]}).")
            continue
        rest = cells[4:]
        code = rest.pop() if len(rest) >= 2 and _CODE_RE.match(rest[-1]) else ""
        rows.append({"line": n, "date": day.isoformat(), "receipt": cells[1][:40], "amount": int(amount),
                     "matricule": cells[3], "name": " ".join(rest), "code": code.upper()})
    return rows, errors


def _date_month(year, day):
    """رقم الشهر في السنة الدراسية لتاريخ الدفع، أو None إن كان التاريخ خارجها."""
    for i in range(len(EVENING_PERIODS)):
        start, end = evening_period_dates(year, i)
        if start <= day < end:
            return i
    if day < evening_period_dates(year, 0)[0] and day >= evening_period_dates(year, 0)[0] - timezone.timedelta(days=60):
        return 0  # دفع مسبق قبل بداية أكتوبر
    return None


def _student_dues(st, group):
    """المطلوب في كل شهر لهذا التلميذ (أكتوبر نصف الرسوم في أقسام الباكالوريا)."""
    fee = st.fee if st else 0
    return _month_due(fee, {}, len(EVENING_PERIODS), group.half_first_month)


def _suggest_plan(amount, dues, idx, day, paid):
    """يقترح الأشهر التي يغطيها المبلغ: من شهر التاريخ (أو الشهر السابق إن لم يُدفع والوصل في أول الشهر)،
    شهراً كاملاً بعد شهر، والباقي إن كان نصف شهر يُعدّ نصفاً. يعيد ({الشهر: full|half}، ما بقي)."""
    if not dues[idx]:
        return {idx: "full"}, 0
    start = idx
    if amount > dues[idx] and day.day <= 10 and idx > 0 and (idx - 1) not in paid:
        start = idx - 1
    plan, left = {}, amount
    for i in range(start, len(dues)):
        d = dues[i]
        if not d:
            continue
        if left >= d:
            plan[i], left = "full", left - d
        elif left * 2 >= d:
            plan[i], left = "half", left - d // 2
            break
        else:
            break
        if not left:
            break
    return (plan or {idx: "full"}), left


def _plan_shares(amount, plan, dues):
    """يقسم المبلغ على الأشهر بنسبة المطلوب في كل شهر (نصف شهر = نصف وزنه)."""
    months = sorted(plan)
    weights = [(dues[i] or 2) * (1 if plan[i] == "full" else 0.5) for i in months]
    total = sum(weights)
    raw = [amount * w / total for w in weights]
    out = [int(x) for x in raw]
    for k in sorted(range(len(out)), key=lambda k: raw[k] - out[k], reverse=True)[:amount - sum(out)]:
        out[k] += 1
    return dict(zip(months, out))


def _check_bulk(group, year, rows, fixed_months=None):
    """يقارن كل وصل بما في الموقع ويقترح الأشهر. لا يغيّر شيئاً."""
    from .evening_update import name_similarity
    students = list(group.students.all())
    by_mat = {s.matricule: s for s in students}
    existing = {p.receipt_no.strip().lower(): p
                for p in EveningPayment.objects.filter(year=year).select_related("student__group")}
    paid = {}  # التلميذ ← الأشهر المدفوعة (في الموقع ثم في اللائحة بالترتيب)
    for p in existing.values():
        paid.setdefault(p.student_id, set()).update(p.shares)
    seen = set()
    for r in rows:
        r["errors"], r["warnings"], r["diffs"], r["recorded"] = [], [], [], None
        day = timezone.datetime.fromisoformat(r["date"]).date()
        r["day"] = day
        if r.get("code") and r["code"] != group.code.upper():
            r["warnings"].append(f"القسم في اللائحة {r['code']}")
        st = by_mat.get(r["matricule"])
        if st and r["name"] and name_similarity(st.full_name, r["name"]) < 0.8:
            r["warnings"].append(f"الاسم في الموقع: {st.full_name}")
        if st is None and r["name"]:
            best = max(students, key=lambda s: name_similarity(s.full_name, r["name"]), default=None)
            if best and name_similarity(best.full_name, r["name"]) >= 0.9:
                st = best
                r["warnings"].append(f"رقم القيد في الموقع {best.matricule} (طابقته بالاسم)")
        r["student"] = st
        key = r["receipt"].lower()
        if key in seen:
            r["errors"].append("رقم الوصل مكرر في اللائحة")
        seen.add(key)
        rec = existing.get(key)
        if rec is not None:
            r["recorded"] = rec
            if rec.student.group_id != group.id:
                r["diffs"].append(f"مسجّل في قسم آخر: {rec.student.group.code}")
            if st and rec.student_id != st.id:
                r["diffs"].append(f"مسجّل باسم تلميذ آخر: {rec.student.full_name} ({rec.student.matricule})")
            if rec.amount != r["amount"]:
                r["diffs"].append(f"المبلغ في الموقع {rec.amount}")
            if rec.paid_on != day:
                r["diffs"].append(f"التاريخ في الموقع {rec.paid_on:%d/%m/%Y}")
            r["months"] = sorted(rec.shares)
            continue
        if st is None:
            r["errors"].append("لا يوجد تلميذ بهذا الرقم ولا بهذا الاسم في القسم")
        idx = _date_month(year, day)
        if idx is None:
            r["warnings"].append(f"التاريخ {day:%d/%m/%Y} خارج السنة الدراسية {year}-{year + 1}: صحّحه واختر الشهر")
        dues = _student_dues(st, group)
        plan = {}
        if fixed_months:
            plan = {i: "full" for i in fixed_months}
        elif idx is not None:
            plan, left = _suggest_plan(r["amount"], dues, idx, day, paid.get(st.id, set()) if st else set())
            n = len(plan)
            if left:
                r["warnings"].append(f"المبلغ لا يطابق الأشهر بالضبط (يبقى {left}): تحقق من الأشهر")
            elif n > 1 or "half" in plan.values():
                r["warnings"].append("وصل لأكثر من شهر أو لنصف شهر: تحقق من الأشهر المختارة")
        months = sorted(plan)
        r["plan"] = plan
        if st:
            already = [EVENING_PERIODS[i] for i in months if i in paid.get(st.id, set())]
            if already:
                r["warnings"].append("دفع من قبل عن: " + "، ".join(already))
            paid.setdefault(st.id, set()).update(months)
        r["months"] = months
    listed = {r["receipt"].lower() for r in rows}
    not_listed = sorted((p for p in existing.values() if p.student.group_id == group.id
                         and p.receipt_no.strip().lower() not in listed),
                        key=lambda p: (p.paid_on, p.receipt_no))
    return rows, not_listed


@admin_required
def evening_pay_bulk(request, group_id):
    group = get_object_or_404(EveningGroup, pk=group_id)
    year = _year(request)
    here = f"{reverse('evening_pay_bulk', args=[group.id])}?year={year}"
    ctx = {"group": group, "tab": "pay", "periods": _periods(year), **_year_ctx(year)}
    saved = request.session.get(BULK_KEY) or {}
    if saved.get("group") != group.id or saved.get("year") != year:
        saved = {}
    if request.method == "POST" and request.POST.get("step") == "apply":
        if not saved:
            messages.error(request, "انتهت المعاينة. الصق اللائحة مرة أخرى.")
            return redirect(here)
        rows = saved["rows"]
        for r in rows:
            raw = _clean(request.POST.get(f"date_{r['line']}"))
            if raw:
                r["date"] = raw
        rows, _nl = _check_bulk(group, year, rows, saved.get("months"))
        done, skipped, before = [], [], []
        for r in rows:
            if r["recorded"] is not None:
                rec = r["recorded"]
                before.append(f"{r['receipt']} ({rec.student.full_name} · {rec.student.group.code})")
                continue
            plan = {i: request.POST.get(f"m_{r['line']}_{i}") for i in range(len(EVENING_PERIODS))}
            plan = {i: v for i, v in plan.items() if v in ("full", "half")}
            reason = ("، ".join(r["errors"]) if r["errors"] else "تركته" if request.POST.get(f"skip_{r['line']}")
                      else "لم يُختر له شهر" if not plan else "")
            if reason:
                skipped.append(f"{r['receipt']} ({reason})")
                continue
            shares = _plan_shares(r["amount"], plan, _student_dues(r["student"], group))
            EveningPayment.objects.create(
                student=r["student"], year=year, amount=r["amount"], receipt_no=r["receipt"],
                months=",".join(f"{i}:{a}" for i, a in shares.items()),
                paid_on=r["day"], recorded_by=request.user)
            done.append(r["receipt"])
        request.session.pop(BULK_KEY, None)
        messages.success(request, f"تم تسجيل {len(done)} وصل" + (f": {'، '.join(done)}." if done else "."))
        if skipped:
            messages.warning(request, "لم تُسجَّل: " + "؛ ".join(skipped))
        if before:
            messages.info(request, "كانت مسجّلة من قبل فلم تتغيّر: " + "؛ ".join(before))
        return redirect(f"{reverse('evening_pay', args=[group.id])}?year={year}")
    if request.method == "POST":
        months = sorted({int(m) for m in request.POST.getlist("months")
                         if m.isdigit() and int(m) < len(EVENING_PERIODS)})
        rows, errors = _parse_bulk(request.POST.get("text"))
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
    if saved:
        rows, not_listed = _check_bulk(group, year, saved["rows"], saved.get("months"))
        new = [r for r in rows if r["recorded"] is None]
        ctx.update(rows=rows, not_listed=not_listed,
                   n_same=sum(1 for r in rows if r["recorded"] is not None and not r["diffs"]),
                   n_diff=sum(1 for r in rows if r["recorded"] is not None and r["diffs"]),
                   n_new=sum(1 for r in new if not r["errors"]), n_bad=sum(1 for r in new if r["errors"]),
                   total_list=sum(r["amount"] for r in rows),
                   total_site=sum(p.amount for p in EveningPayment.objects.filter(student__group=group, year=year)))
    return render(request, "quiz/evening/pay_bulk.html", ctx)


# ---------------------------------------------------------------- البحث عن وصل

@admin_required
def evening_receipt_search(request):
    """البحث برقم الوصل أو اسم التلميذ أو رقم قيده في كل الأقسام وكل السنوات."""
    q = _clean(request.GET.get("q"))
    results = []
    if q:
        results = list(EveningPayment.objects.filter(
            Q(receipt_no__iexact=q) | Q(student__matricule=q) | Q(student__full_name__icontains=q))
            .select_related("student__group").order_by("-year", "-paid_on", "-id")[:200])
    return render(request, "quiz/evening/receipt_search.html", {"q": q, "results": results})


# ---------------------------------------------------------------- الحذف النهائي لتلميذ مسائي

@admin_required
@require_POST
def evening_student_purge(request, es_id):
    """حذف نهائي: التلميذ المسائي ودفعاته وأشهره الخاصة وغيابه، وحسابه إن كان حساباً مسائياً فقط.
    يجب كتابة رقم قيده للتأكيد. لا يمكن التراجع."""
    st = get_object_or_404(EveningStudent.objects.select_related("group", "user"), pk=es_id)
    group = st.group
    if _clean(request.POST.get("confirm")) != st.matricule:
        messages.error(request, f"لم يُحذف شيء: اكتب رقم القيد {st.matricule} بالضبط للتأكيد.")
        return redirect(f"{reverse('evening_pay', args=[group.id])}?student={st.id}")
    n_pay = st.payments.count()
    total = sum(p.amount for p in st.payments.all())
    user = st.user
    drop_user = (user is not None and user.is_student and not user.classe_id and not user.section_id
                 and not user.evening_records.exclude(pk=st.pk).exists())
    name, mat = st.full_name, st.matricule
    st.delete()
    if drop_user:
        user.delete()
    messages.success(request, f"حُذف نهائياً: {name} ({mat}) مع {n_pay} وصل ({total} أوقية)"
                              + (" وحسابه." if drop_user else ". حسابه بقي لأنه حساب في المدرسة النهارية أو مرتبط بقسم آخر."))
    return redirect(f"{reverse('evening_pay', args=[group.id])}")
