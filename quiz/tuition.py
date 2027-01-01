"""محاسبة الحصص الصباحية: رسوم سنوية لكل مستوى، حساب لكل تلميذ برقم القيد، خصم بالنسبة المئوية،
النصف عند التسجيل والنصف الآخر في فبراير، الانسحاب مع إرجاع كل المبلغ أو بعضه أو لا شيء،
وفرز من لم يسدد أو لم يكمل. للمدير (الأدمن) فقط."""
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from difflib import SequenceMatcher
from urllib.parse import quote, urlencode

from django.contrib import messages
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font

from .attendance import _date
from .evening import _parse_date
from .forms import StudentDetailsForm
from .excel import HEADER_FILL, HEADER_FONT, _clean
from .models import (
    STUDENT_ORDER, Classe, EveningGroup, Section, TuitionAccount, TuitionFee, TuitionPayment, TuitionVoidReceipt, TuitionYear, User,
    is_free_matricule, tuition_school_year, wa_link_for,
    tuition_second_half_date, tuition_year_range,
)
from .views import admin_required, xlsx_response

SCHOOL = "مدارس المعارف الحرة"
BULK_KEY = "tuition_bulk"
# توقيع رسالة التذكير كما طلبه المدير (2026-12-31)
ACCOUNTANT_FOOTER = ("المحاسب: اخليل اخليل\n"
                     "📞 اتصال | 💬 واتساب: 47633333\n"
                     "🏦 الدفع عبر جميع التطبيقات البنكية على نفس الرقم")

STATUS_LABELS = {
    "none": "لم يسدد شيئاً",
    "first": "لم يكمل النصف الأول",
    "second": "بقي النصف الثاني",
    "done": "سدّد كل المبلغ",
    "free": "معفى (خصم 100%)",
    "nofee": "لم تُحدَّد رسوم مستواه",
    "nosection": "لم يُحدَّد قسمه",
    "withdrawn": "منسحب",
}
# قاعدة المدير (2026-12-31): لا يُستنتج إلا خصم 10% لمن دفع المبلغ وينقصه 10% فقط عن استكماله.
# أي نسبة أخرى لا تُضاف إلا إذا كتبها هو.
INFER_DISCOUNTS = [10]
# رقم القيد الذي يعني «وصل لاغٍ» في لائحة الوصولات. كان 4501، وغيّره المدير إلى 9999 (2027-01-01)
# لأن 4501 حساب شريك في دفتر الصندوق؛ 4501 لم يعد يُقبل كوصل لاغٍ.
VOID_MATRICULE = "9999"
OLD_VOID_MATRICULE = "4501"


def _year(request):
    try:
        return int(request.GET.get("year") or request.POST.get("year"))
    except (TypeError, ValueError):
        return tuition_school_year()


def _year_ctx(year):
    return {"year": year, "year_label": f"{year}-{year + 1}", "prev_year": year - 1, "next_year": year + 1,
            "second_half_date": tuition_second_half_date(year),
            "year_start": tuition_year_range(year)[0], "year_end": tuition_year_range(year + 1)[0]}


def _fees():
    """{رقم المستوى: الرسوم السنوية}."""
    return dict(TuitionFee.objects.values_list("classe_id", "amount"))


def _level_id(student):
    if student.section_id and student.section:
        return student.section.classe_id
    return student.classe_id


def norm_pct(value):
    """نسبة خصم موحّدة: عدد صحيح إن لم يكن فيها كسر (20)، وإلا عشري بمنزلتين (17.5)."""
    try:
        d = Decimal(str(value if value not in (None, "") else 0).replace(",", ".")).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None
    d = min(max(d, Decimal(0)), Decimal(100))
    return int(d) if d == d.to_integral_value() else float(d)


def parse_pct(raw):
    """قراءة نسبة كتبها المدير: 15 أو 17,5 أو 17.5% ؛ None إن كانت فارغة أو غير مفهومة أو فوق 100."""
    txt = _clean(raw).replace("%", "").replace(",", ".").replace(" ", "")
    if not txt:
        return None
    try:
        d = Decimal(txt)
    except InvalidOperation:
        return None
    if d < 0 or d > 100:
        return None
    return norm_pct(d)


def due_after_discount(fee, discount):
    d = Decimal(str(norm_pct(discount) or 0))
    return int((Decimal(fee) * (100 - d) / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _digits(value):
    return "".join(ch for ch in _clean(value) if ch.isdigit())


def _summary(student, fee, account, paid, today, year, second_from=None):
    """حالة حساب التلميذ: المطلوب بعد الخصم، النصف الأول، المدفوع، المتبقي، والفرز."""
    discount = norm_pct(account.discount) if account else 0
    if is_free_matricule(student.matricule):
        discount = 100
    due = due_after_discount(fee, discount)
    half = (due + 1) // 2
    refund = (paid if account.refund_all else account.refund_amount) if account and account.withdrawn_on else 0
    if account and account.withdrawn_on:
        status = "withdrawn"
    elif not _level_id(student):
        status = "nosection"
    elif not fee:
        status = "nofee"
    elif due == 0:
        status = "free"
    elif paid >= due:
        status = "done"
    elif paid == 0:
        status = "none"
    elif paid < half:
        status = "first"
    else:
        status = "second"
    second_due = today >= (second_from or tuition_second_half_date(year))
    if status in ("none", "first"):
        late_amount = (due if second_due else half) - paid
    elif status == "second" and second_due:
        late_amount = due - paid
    else:
        late_amount = 0
    return {
        "student": student, "account": account, "fee": fee, "discount": discount, "due": due, "half": half,
        "paid": paid, "refund": refund, "net": paid - refund,
        "remaining": max(0, due - paid) if status not in ("withdrawn", "nofee", "nosection") else 0,
        "extra": max(0, paid - due) if status not in ("withdrawn", "nofee", "nosection") else 0,
        "status": status, "status_label": STATUS_LABELS[status], "late_amount": max(0, late_amount),
        "late": late_amount > 0,
    }


def _rows(year, section=None, students=None):
    """كل تلاميذ السنة (المسجّلون، ومن انسحب أو له وصولات هذه السنة) مع حالة حساباتهم."""
    pay_ids = TuitionPayment.objects.filter(year=year).values("student_id")
    acc_ids = TuitionAccount.objects.filter(year=year, withdrawn_on__isnull=False).values("student_id")
    if students is None:
        qs = User.objects.filter(role=User.STUDENT).filter(Q(is_active=True) | Q(id__in=pay_ids) | Q(id__in=acc_ids))
        # حسابات الحصص المسائية فقط (بلا قسم ولا مستوى في المدرسة الصباحية) ليست من المحاسبة الصباحية
        qs = qs.exclude(section__isnull=True, classe__isnull=True, evening_records__isnull=False).distinct()
        if section:
            qs = qs.filter(section=section)
        students = list(qs.select_related("section__classe", "classe", "guardian").order_by("section__order", *STUDENT_ORDER))
    ids = [s.id for s in students]
    accounts = {a.student_id: a for a in TuitionAccount.objects.filter(year=year, student_id__in=ids)}
    paid = {}
    for p in TuitionPayment.objects.filter(year=year, student_id__in=ids).only("student_id", "amount"):
        paid[p.student_id] = paid.get(p.student_id, 0) + p.amount
    fees = _fees()
    today = timezone.localdate()
    second_from = tuition_second_half_date(year)
    return [_summary(s, fees.get(_level_id(s), 0), accounts.get(s.id), paid.get(s.id, 0), today, year, second_from)
            for s in students]


def _set_guardian_active(student):
    """حساب الوكيل يتوقف إذا لم يبق له تلميذ مسجّل، ويعود إذا عاد أحدهم."""
    g = student.guardian
    if not g or not g.user_id:
        return None
    has_active = g.students.filter(role=User.STUDENT, is_active=True).exists()
    if g.user.is_active != has_active:
        g.user.is_active = has_active
        g.user.save(update_fields=["is_active"])
        return has_active
    return None


# ---------------------------------------------------------------- الصفحة الرئيسية والفرز

@admin_required
def tuition_home(request):
    year = _year(request)
    if request.method == "POST" and "save_fees" in request.POST:
        changed = []
        for c in Classe.objects.all():
            raw = _digits(request.POST.get(f"fee_{c.id}"))
            if raw == "":
                continue
            fee, _ = TuitionFee.objects.get_or_create(classe=c)
            if fee.amount != int(raw):
                fee.amount = int(raw)
                fee.save(update_fields=["amount"])
                changed.append(f"{c.code}: {fee.amount}")
        messages.success(request, "تم حفظ الرسوم" + (f" ({'، '.join(changed)})." if changed else " (لا تغيير)."))
        return redirect(f"{reverse('tuition_home')}?year={year}")
    if request.method == "POST" and "save_second" in request.POST:
        from .evening import _parse_date
        day = _parse_date(request.POST.get("second_half_from"))
        if day is None:
            messages.error(request, "التاريخ غير مفهوم.")
        else:
            TuitionYear.objects.update_or_create(year=year, defaults={"second_half_from": day})
            messages.success(request, f"الدفعة الثانية مطلوبة من {day:%d/%m/%Y}: من لم يكمل يُطالب بكل المتبقي.")
        return redirect(f"{reverse('tuition_home')}?year={year}")

    sections = list(Section.objects.select_related("classe"))
    section = next((s for s in sections if str(s.id) == request.GET.get("section")), None)
    show = request.GET.get("show", "late")
    q = _clean(request.GET.get("q"))
    rows = _rows(year, section)
    counts = {k: 0 for k in STATUS_LABELS}
    for r in rows:
        counts[r["status"]] += 1
    n_late = sum(1 for r in rows if r["late"])
    n_extra = sum(1 for r in rows if r["extra"])
    debt = _debt(rows)  # يحسب على كل تلاميذ القسم المختار، لا على التبويب فقط
    if q:
        rec_ids = set(TuitionPayment.objects.filter(year=year, receipt_no__iexact=q).values_list("student_id", flat=True))
        rows = [r for r in rows if r["student"].id in rec_ids or r["student"].matricule == q
                or q in (r["student"].full_name or "")]
    elif show == "late":
        rows = [r for r in rows if r["late"]]
    elif show == "extra":
        rows = [r for r in rows if r["extra"]]
    elif show in STATUS_LABELS:
        rows = [r for r in rows if r["status"] == show]
    _family_reminders(rows, rows if section is None else _rows(year, None))
    if request.GET.get("excel"):
        return _excel(rows, year, section, show if not q else "search", debt)
    fees = _fees()
    levels = [{"classe": c, "fee": fees.get(c.id, 0)} for c in Classe.objects.all()]
    totals = {k: sum(r[k] for r in rows) for k in ("due", "paid", "remaining", "late_amount", "refund", "extra")}
    tabs = [("late", "⏰ المتأخرون", n_late)] + [(k, v, counts[k]) for k, v in STATUS_LABELS.items()
                                                 if k not in ("nofee", "nosection") or counts[k]] + [("extra", "➕ دفعوا زيادة", n_extra), ("all", "الكل", sum(counts.values()))]
    params = {"year": year, "show": show}
    if section:
        params["section"] = section.id
    return render(request, "quiz/tuition/home.html", {
        "rows": rows, "sections": sections, "section": section, "show": show, "q": q, "tabs": tabs,
        "levels": levels, "totals": totals, "debt": debt, "excel_query": urlencode({**params, "q": q, "excel": 1}),
        **_year_ctx(year),
    })


def _phone_key(number):
    digits = "".join(ch for ch in (number or "") if ch.isdigit())
    if digits.startswith("00"):
        digits = digits[2:]
    if len(digits) == 11 and digits.startswith("222"):
        digits = digits[3:]
    return digits


def _family_reminders(rows, all_rows):
    """رسالة تذكير واحدة لكل وكيل تجمع كل أبنائه المتأخرين (حتى من أقسام أخرى).
    التجميع بالوكيل المؤكَّد في «الوكلاء»، وإلا بنفس رقم الواتساب."""
    groups = {}
    for r in all_rows:
        st = r["student"]
        if not r["late"]:
            continue
        if st.guardian_id:
            key = f"g{st.guardian_id}"
        elif _phone_key(st.wa_number):
            key = f"p{_phone_key(st.wa_number)}"
        else:
            key = f"s{st.id}"
        groups.setdefault(key, []).append(r)
    by_student = {}
    for key, members in groups.items():
        first = members[0]["student"]
        number = (first.guardian.whatsapp if first.guardian_id and first.guardian.whatsapp else "") or first.wa_number
        link = wa_link_for(_phone_key(number))
        total = sum(m["late_amount"] for m in members)
        lines = [f"- {m['student'].full_name} ({m['student'].section.code if m['student'].section else ''}، "
                 f"رقم القيد: {m['student'].matricule}): المطلوب {m['due']}، المدفوع {m['paid']}، "
                 f"المتبقي {m['remaining']} أوقية" for m in members]
        who = "للتلميذ(ة)" if len(members) == 1 else "لأبنائكم"
        text = (f"السلام عليكم، نذكّركم بأن رسوم التسجيل السنوية {who} لم تُسدَّد كاملة:\n" + "\n".join(lines)
                + f"\nالمبلغ المطلوب الآن: {total} أوقية. {SCHOOL}.\n\n{ACCOUNTANT_FOOTER}")
        fam = {"key": key, "members": members, "total": total,
               "link": f"{link}?text={quote(text)}" if link else ""}
        for m in members:
            by_student[m["student"].id] = fam
    seen = set()
    for r in rows:
        fam = by_student.get(r["student"].id)
        r["family"] = fam
        if fam:
            r["family_first"] = fam["key"] not in seen
            r["family_others"] = [m["student"] for m in fam["members"] if m["student"].id != r["student"].id]
            if r["family_first"]:
                r["wa_message"] = fam["link"]
                seen.add(fam["key"])


def _debt(rows):
    """مجموعا المدير: من لم يسدد شيئاً، ومن سدّد بعضاً وبقي عليه (الدفعة الثانية)."""
    none = [r for r in rows if r["status"] == "none"]
    part = [r for r in rows if r["status"] in ("first", "second")]
    d = {"none_n": len(none), "none_sum": sum(r["remaining"] for r in none),
         "part_n": len(part), "part_sum": sum(r["remaining"] for r in part)}
    d["all_n"], d["all_sum"] = d["none_n"] + d["part_n"], d["none_sum"] + d["part_sum"]
    return d


def _excel(rows, year, section, show, debt=None):
    wb = Workbook()
    ws = wb.active
    ws.title = "الحسابات"
    ws.sheet_view.rightToLeft = True
    head = ["رقم القيد", "الاسم", "القسم", "الرسوم", "الخصم %", "المطلوب", "النصف الأول", "المدفوع",
            "المتبقي", "المطلوب الآن", "الحالة", "المُرجَع", "الواتساب"]
    ws.append(head)
    for c in ws[1]:
        c.fill, c.font = HEADER_FILL, HEADER_FONT
    for r in rows:
        st = r["student"]
        ws.append([st.matricule, st.full_name, st.section.code if st.section else "", r["fee"], r["discount"],
                   r["due"], r["half"], r["paid"], r["remaining"], r["late_amount"], r["status_label"],
                   r["refund"], st.wa_number])
    ws.append([])
    ws.append(["", "المجموع", "", "", "", sum(r["due"] for r in rows), "", sum(r["paid"] for r in rows),
               sum(r["remaining"] for r in rows), sum(r["late_amount"] for r in rows), "", sum(r["refund"] for r in rows)])
    ws.cell(ws.max_row, 2).font = Font(bold=True)
    if debt:
        ws.append([])
        for label, n, total in (("لم يسددوا شيئاً", debt["none_n"], debt["none_sum"]),
                                ("بقي عليهم جزء (الدفعة الثانية)", debt["part_n"], debt["part_sum"]),
                                ("المجموع", debt["all_n"], debt["all_sum"])):
            ws.append(["", label, f"{n} تلميذ", "", "", "", "", "", total])
            ws.cell(ws.max_row, 2).font = Font(bold=True)
    for col, w in zip("ABCDEFGHIJKLM", [10, 34, 8, 9, 8, 10, 10, 10, 10, 12, 20, 10, 14]):
        ws.column_dimensions[col].width = w
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(horizontal="center") if c.column != 2 else Alignment(horizontal="right")
    name = f"tuition_{year}_{section.code if section else 'all'}_{show}.xlsx"
    return xlsx_response(wb, name)


# ---------------------------------------------------------------- حساب تلميذ

@admin_required
def tuition_student(request, student_id):
    student = get_object_or_404(User.objects.select_related("section__classe", "classe", "guardian__user"),
                                pk=student_id, role=User.STUDENT)
    year = _year(request)
    here = f"{reverse('tuition_student', args=[student.id])}?year={year}"
    account = TuitionAccount.objects.filter(student=student, year=year).first()
    details_form = None
    if request.method == "POST" and request.POST.get("action") == "details":
        details_form = StudentDetailsForm(request.POST, instance=student)
        if details_form.is_valid():
            details_form.save()
            messages.success(request, f"تم حفظ بيانات {student.full_name}.")
            return redirect(here)
        messages.error(request, "لم تُحفظ البيانات، صحّح الخانات المعلّمة.")
    elif request.method == "POST":
        action = request.POST.get("action")
        if action == "discount":
            raw = request.POST.get("discount") or "0"
            pct = parse_pct(raw)
            if pct is None:
                messages.error(request, "الخصم بين 0 و 100 (يمكن كتابة 17,5).")
                return redirect(here)
            account = account or TuitionAccount(student=student, year=year)
            account.discount = Decimal(str(pct))
            account.discount_note = _clean(request.POST.get("discount_note"))[:255]
            account.save()
            messages.success(request, f"خصم {student.full_name}: {pct}%.")
        elif action == "pay":
            receipt = _clean(request.POST.get("receipt_no"))[:40]
            amount = int(_digits(request.POST.get("amount")) or 0)
            if not receipt or amount <= 0:
                messages.error(request, "اكتب رقم الوصل والمبلغ.")
            elif TuitionPayment.objects.filter(year=year, receipt_no=receipt).exists():
                other = TuitionPayment.objects.select_related("student").get(year=year, receipt_no=receipt)
                messages.error(request, f"الوصل {receipt} مسجّل من قبل ({other.student.full_name}، {other.amount} أوقية).")
            else:
                TuitionPayment.objects.create(student=student, year=year, receipt_no=receipt, amount=amount,
                                              paid_on=_date(request.POST.get("paid_on")),
                                              note=_clean(request.POST.get("note"))[:255], recorded_by=request.user)
                messages.success(request, f"سُجّل الوصل {receipt}: {amount} أوقية.")
        elif action == "withdraw":
            paid = sum(p.amount for p in student.tuition_payments.filter(year=year))
            kind = request.POST.get("refund")
            if kind == "all":
                refund = paid
            elif kind == "part":
                refund = int(_digits(request.POST.get("refund_amount")) or 0)
                if refund <= 0 or refund > paid:
                    messages.error(request, f"اكتب المبلغ المُرجَع (بين 1 و {paid}).")
                    return redirect(here)
            else:
                refund = 0
            account = account or TuitionAccount(student=student, year=year)
            account.withdrawn_on = _date(request.POST.get("withdrawn_on"))
            account.refund_amount = refund
            account.refund_all = kind == "all"
            account.refund_note = _clean(request.POST.get("refund_note"))[:255]
            account.save()
            student.is_active = False
            student.save(update_fields=["is_active"])
            g = _set_guardian_active(student)
            messages.success(request, f"سُجّل انسحاب {student.full_name} بتاريخ {account.withdrawn_on:%d/%m/%Y}"
                             + (f"، وأُرجع له {refund} أوقية." if refund else "، بدون إرجاع مبلغ.")
                             + " لا يظهر في الغياب ولا في الامتحانات، وأُوقف حسابه"
                             + ("، وأُوقف حساب وكيله (لا تلميذ آخر له)." if g is False else "."))
        elif action == "unwithdraw" and account and account.withdrawn_on:
            account.withdrawn_on, account.refund_amount, account.refund_all, account.refund_note = None, 0, False, ""
            account.save()
            student.is_active = True
            student.save(update_fields=["is_active"])
            g = _set_guardian_active(student)
            messages.success(request, f"أُلغي انسحاب {student.full_name}، وعاد حسابه"
                             + (" وحساب وكيله." if g else "."))
        return redirect(here)
    if details_form is None:
        details_form = StudentDetailsForm(instance=student)
    payments = list(student.tuition_payments.filter(year=year).select_related("recorded_by"))
    summary = _rows(year, students=[student])[0]
    siblings = []
    if student.guardian_id:
        siblings = list(student.guardian.students.exclude(pk=student.pk).select_related("section"))
    return render(request, "quiz/tuition/student.html", {
        "student": student, "s": summary, "payments": payments, "siblings": siblings, "details_form": details_form,
        "edit_open": request.GET.get("edit") == "1" or details_form.is_bound,
        "today": timezone.localdate(), **_year_ctx(year),
    })


@admin_required
def tuition_payment_edit(request, pk):
    p = get_object_or_404(TuitionPayment.objects.select_related("student"), pk=pk)
    back = f"{reverse('tuition_student', args=[p.student_id])}?year={p.year}"
    if request.method == "POST":
        receipt = _clean(request.POST.get("receipt_no"))[:40]
        amount = int(_digits(request.POST.get("amount")) or 0)
        if not receipt or amount <= 0:
            messages.error(request, "اكتب رقم الوصل والمبلغ.")
        elif TuitionPayment.objects.filter(year=p.year, receipt_no=receipt).exclude(pk=p.pk).exists():
            messages.error(request, f"الوصل {receipt} مسجّل لتلميذ آخر.")
        else:
            mat = _clean(request.POST.get("matricule"))
            if mat and mat != p.student.matricule:
                other = User.objects.filter(role=User.STUDENT, matricule=mat).first()
                if not other:
                    messages.error(request, f"لا يوجد تلميذ برقم القيد {mat}.")
                    return redirect(reverse("tuition_payment_edit", args=[p.pk]))
                p.student = other
            p.receipt_no, p.amount = receipt, amount
            p.paid_on = _date(request.POST.get("paid_on"), p.paid_on)
            p.note = _clean(request.POST.get("note"))[:255]
            p.save()
            messages.success(request, f"عُدّل الوصل {p.receipt_no}.")
            return redirect(f"{reverse('tuition_student', args=[p.student_id])}?year={p.year}")
    return render(request, "quiz/tuition/payment_edit.html", {"p": p, "back": back})


@admin_required
@require_POST
def tuition_payment_delete(request, pk):
    p = get_object_or_404(TuitionPayment, pk=pk)
    back = f"{reverse('tuition_student', args=[p.student_id])}?year={p.year}"
    messages.success(request, f"حُذف الوصل {p.receipt_no} ({p.amount} أوقية).")
    p.delete()
    return redirect(back)


# ---------------------------------------------------------------- لصق لائحة الوصولات

_DATE_RE = re.compile(r"^\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}$")
_PCT_RE = re.compile(r"^\d{1,3}(?:[.,]\d+)?\s*%$")
_SECTION_RE = re.compile(r"^\d[A-Za-z]{2}(\d|[A-Za-z]{2,4})?$")  # 4AS1، 6AF، ومجموعات المساء مثل 7SNCS
_NUM_RE = re.compile(r"^[\d\s\u00a0\u202f,.]+$")


def parse_list(text):
    """كل سطر: التاريخ، رقم الوصل، المبلغ، رقم القيد، الاسم، القسم، الخصم % (بأي ترتيب للخانتين الأخيرتين).
    الأرقام الثلاثة تُقرأ بالترتيب: الوصل ثم المبلغ ثم رقم القيد."""
    rows, errors = [], []
    for n, line in enumerate((text or "").splitlines(), start=1):
        cells = [c.strip() for c in line.split("\t")]
        cells = [c for c in cells if c]
        if not cells:
            continue
        has_date = bool(_DATE_RE.match(cells[0]))
        day = _parse_date(cells[0]) if has_date else None
        nums, name, section, pct = [], "", "", None
        for c in (cells[1:] if has_date else cells):
            if _PCT_RE.match(c):
                pct = parse_pct(c)
            elif _SECTION_RE.match(c):
                section = c.upper()
            elif _NUM_RE.match(c):
                nums.append("".join(ch for ch in c if ch.isdigit()))
            else:
                name = (name + " " + c).strip() if name else c
        if not has_date and len(nums) < 3:
            continue  # سطر العناوين أو ملاحظة
        if len(nums) < 3:
            errors.append(f"السطر {n}: يجب أن يكون فيه التاريخ ورقم الوصل والمبلغ ورقم القيد ({line.strip()[:60]}).")
            continue
        rows.append({"line": n, "date": day.isoformat() if day else "", "receipt": nums[0], "amount": int(nums[1] or 0),
                     "matricule": nums[2], "name": name, "section": section, "pct": pct})
    return rows, errors


def _norm_name(text):
    t = re.sub(r"[إأآٱ]", "ا", text or "")
    t = t.replace("ة", "ه").replace("ى", "ي").replace("ؤ", "و").replace("ئ", "ي")
    return " ".join(t.split())


def names_close(a, b):
    a, b = _norm_name(a), _norm_name(b)
    if not a or not b:
        return True
    if a == b or a.replace(" ", "") == b.replace(" ", ""):
        return True
    return a.split()[0] == b.split()[0] and SequenceMatcher(None, a, b).ratio() >= 0.6


def infer_discount(fee, total):
    for p in INFER_DISCOUNTS:
        if total and due_after_discount(fee, p) == total:
            return p
    return None


def check_list(year, rows):
    """يقارن كل سطر بالموقع، ويجمع لكل تلميذ: الخصم المقترح، المدفوع بعد التسجيل، والتنبيهات."""
    start, end = tuition_year_range(year)
    mats = {r["matricule"] for r in rows}
    users = {u.matricule: u for u in User.objects.filter(role=User.STUDENT, matricule__in=mats)
             .select_related("section__classe", "classe")}
    existing = {p.receipt_no: p for p in TuitionPayment.objects.filter(year=year).select_related("student")}
    voids = {v.receipt_no: v for v in TuitionVoidReceipt.objects.filter(year=year)}
    day_sections = {c.upper() for c in Section.objects.values_list("code", flat=True)}
    evening_codes = {c.upper() for c in EveningGroup.objects.values_list("code", flat=True)}
    fees = _fees()
    seen, seen_any = {}, {}
    students = {}
    for r in rows:
        r["errors"], r["warnings"], r["recorded"] = [], [], None
        r["void"] = r["matricule"] == VOID_MATRICULE
        if r["void"] and VOID_MATRICULE in users:
            r["warnings"].append(f"يوجد تلميذ برقم القيد {VOID_MATRICULE}؛ عومل السطر كوصل لاغٍ")
        r["evening"] = False
        st = None if r["void"] else users.get(r["matricule"])
        r["student"] = st
        day = _parse_date(r["date"]) if r["date"] else None
        r["day"] = day
        if r["receipt"] in seen_any:
            r["errors"].append(f"رقم الوصل مكرر في اللائحة (السطر {seen_any[r['receipt']]})")
        seen_any.setdefault(r["receipt"], r["line"])
        if r["void"]:
            if r["amount"]:
                r["warnings"].append(f"الوصل اللاغي قيمته دائماً 0؛ المبلغ {r['amount']} لن يُحسب")
            if r["receipt"] in voids:
                r["recorded"] = voids[r["receipt"]]
            elif r["receipt"] in existing:
                r["errors"].append(f"الوصل مسجّل كدفعة لـ {existing[r['receipt']].student.full_name}")
            continue
        sec = (r["section"] or "").upper()
        evening_only = st is not None and not st.section_id and not st.classe_id
        if (sec and sec not in day_sections and (sec in evening_codes or sec.endswith("CS"))) or evening_only:
            r["evening"] = True
            r["errors"].append(f"وصل الحصص المسائية ({r['section'] or 'حساب مسائي'}): لا يدخل في محاسبة الصباح")
            continue
        if day is None:
            r["errors"].append("الوصل بلا تاريخ")
        if st is None:
            hint = (f"؛ إن كان وصلاً لاغياً فرقم قيده {VOID_MATRICULE}"
                    if not r["amount"] and r["name"] in ("", "0") else "")
            if r["matricule"] == OLD_VOID_MATRICULE:
                hint = f"؛ رقم الوصل اللاغي صار {VOID_MATRICULE} بدل {OLD_VOID_MATRICULE}"
            r["errors"].append(f"لا يوجد في الموقع تلميذ برقم القيد {r['matricule']}{hint}")
        else:
            if not names_close(r["name"], st.full_name):
                r["warnings"].append(f"الاسم في الموقع: {st.full_name}")
            site_sec = st.section.code if st.section else ""
            if r["section"] and site_sec and r["section"] != site_sec.upper():
                r["warnings"].append(f"القسم في الموقع: {site_sec}")
        if day and not (start.replace(month=6, day=1) <= day <= end):  # التسجيل يبدأ في الصيف قبل أكتوبر
            r["warnings"].append(f"التاريخ خارج السنة الدراسية {year}-{year + 1}")
        if r["receipt"] in voids and r["amount"]:
            r["errors"].append("الوصل مسجّل في الموقع كوصل لاغٍ")
        rec = existing.get(r["receipt"])
        if rec and r["amount"]:
            r["recorded"] = rec
            if rec.student_id != (st.id if st else None) or rec.amount != r["amount"]:
                r["warnings"].append(f"مسجّل من قبل لـ {rec.student.full_name} بمبلغ {rec.amount}")
        if st is None:
            continue
        info = students.setdefault(st.id, {"student": st, "lines": [], "list_total": 0, "pcts": set(),
                                           "fee": fees.get(_level_id(st), 0)})
        info["lines"].append(r["line"])
        if r["amount"] and not r["errors"]:
            info["list_total"] += r["amount"]
        if r["pct"] is not None:
            info["pcts"].add(r["pct"])
    accounts = {a.student_id: a for a in TuitionAccount.objects.filter(year=year, student_id__in=list(students))}
    site_paid = {}
    for p in TuitionPayment.objects.filter(year=year, student_id__in=list(students)):
        site_paid[p.student_id] = site_paid.get(p.student_id, 0) + p.amount
    listed_receipts = {r["receipt"] for r in rows if r["amount"]}
    for sid, info in students.items():
        st, fee = info["student"], info["fee"]
        others = sum(p.amount for p in TuitionPayment.objects.filter(year=year, student_id=sid)
                     .exclude(receipt_no__in=listed_receipts)) if site_paid.get(sid) else 0
        total = info["list_total"] + others
        list_pct = max(info["pcts"]) if info["pcts"] else 0
        acc = accounts.get(sid)
        notes, inferred, conflict = [], False, False
        if len(info["pcts"]) > 1:
            notes.append(f"نسب مختلفة في اللائحة: {', '.join(f'{p}%' for p in sorted(info['pcts']))}")
        # النسبة المحفوظة (من لائحة التلاميذ) لا تتغيّر بصمت؛ الاختلاف يظهر تنبيهاً
        if acc is not None:
            discount = norm_pct(acc.discount)
            if list_pct and list_pct != discount:
                conflict = True
                notes.append(f"اللائحة تقول {list_pct}% والمحفوظ {discount}%: بقي المحفوظ، غيّره هنا إن لزم")
        else:
            discount = list_pct
        if is_free_matricule(info["student"].matricule):
            discount, conflict = 100, False
            notes = [n for n in notes if not n.startswith("اللائحة تقول")]
            notes.append("رقم القيد بين 1801 و1899: مجاني 100%")
        elif not discount and not list_pct and fee and infer_discount(fee, total):
            discount, inferred = 10, True
            notes.append(f"خصم 10%: دفع {total} من {fee} وينقصه 10% فقط")
        info.update(total=total, list_pct=list_pct, discount=discount, note=" · ".join(notes),
                    current=norm_pct(acc.discount) if acc else None, inferred=inferred, conflict=conflict)
        due = due_after_discount(fee, discount)
        info["due"] = due
        info["warn"] = ""
        if not fee:
            info["warn"] = "لم تُحدَّد رسوم مستواه"
        elif total > due:
            info["warn"] = f"المدفوع ({total}) أكثر من المطلوب ({due}) بـ {total - due}"
    return rows, students


@admin_required
def tuition_bulk(request):
    year = _year(request)
    here = f"{reverse('tuition_bulk')}?year={year}"
    ctx = _year_ctx(year)
    saved = request.session.get(BULK_KEY) or {}
    if saved.get("year") != year:
        saved = {}
    if request.GET.get("reset"):
        request.session.pop(BULK_KEY, None)
        return redirect(here)
    if request.method == "POST" and request.POST.get("step") == "apply":
        if not saved:
            messages.error(request, "انتهت المعاينة. الصق اللائحة مرة أخرى.")
            return redirect(here)
        rows, students = check_list(year, saved["rows"])
        created, skipped, discounts, n_void, n_evening = 0, [], 0, 0, 0
        with transaction.atomic():
            for r in rows:
                if r["void"] and r["recorded"] is None and not r["errors"]:
                    if request.POST.get(f"skip_{r['line']}"):
                        skipped.append(f"{r['receipt']} (تركته)")
                        continue
                    TuitionVoidReceipt.objects.create(year=year, receipt_no=r["receipt"], day=r["day"],
                                                      recorded_by=request.user)
                    n_void += 1
                    continue
                if r["void"] or r["evening"]:
                    if r["evening"]:
                        n_evening += 1
                    continue
                if not r["amount"] or r["recorded"] is not None:
                    continue
                if r["errors"]:
                    skipped.append(f"{r['receipt']} ({'، '.join(r['errors'])})")
                    continue
                if request.POST.get(f"skip_{r['line']}"):
                    skipped.append(f"{r['receipt']} (تركته)")
                    continue
                TuitionPayment.objects.create(student=r["student"], year=year, receipt_no=r["receipt"],
                                              amount=r["amount"], paid_on=r["day"] or timezone.localdate(),
                                              recorded_by=request.user)
                created += 1
            for sid, info in students.items():
                pct = parse_pct(request.POST.get(f"disc_{sid}"))
                if request.POST.get(f"use_list_{sid}") and info.get("list_pct") is not None:
                    pct = info["list_pct"]  # اختار المدير نسبة اللائحة بدل المحفوظة
                if pct is None:
                    continue
                acc, _ = TuitionAccount.objects.get_or_create(student_id=sid, year=year)
                if norm_pct(acc.discount) != pct:
                    acc.discount = Decimal(str(pct))
                    acc.save(update_fields=["discount", "updated_at"])
                    discounts += 1
        request.session.pop(BULK_KEY, None)
        messages.success(request, f"سُجّل {created} وصل و{n_void} وصل لاغٍ، وحُفظ خصم {discounts} تلميذ"
                                  + (f"، وتُرك {n_evening} وصل للحصص المسائية." if n_evening else "."))
        if skipped:
            messages.warning(request, "لم تُسجَّل: " + "؛ ".join(skipped[:80]))
        return redirect(f"{reverse('tuition_home')}?year={year}&show=all")
    if request.method == "POST":
        rows, errors = parse_list(request.POST.get("text"))
        if not rows and not errors:
            errors.append("الصق الوصولات أولاً.")
        if errors:
            for e in errors[:15]:
                messages.error(request, e)
            if not rows:
                return render(request, "quiz/tuition/bulk.html", {**ctx, "text": request.POST.get("text", "")})
        request.session[BULK_KEY] = {"year": year, "rows": rows}
        return redirect(here)
    if saved:
        rows, students = check_list(year, saved["rows"])
        st_list = sorted(students.values(), key=lambda i: (not (i["warn"] or i["note"]), i["student"].matricule or ""))
        new = [r for r in rows if r["amount"] and r["recorded"] is None and not r["void"]]
        ctx.update(
            rows=rows, students=st_list,
            n_new=sum(1 for r in new if not r["errors"]), n_bad=sum(1 for r in rows if r["errors"] and not r["evening"]),
            n_recorded=sum(1 for r in rows if r["recorded"] is not None),
            n_zero=sum(1 for r in rows if not r["amount"] and not r["void"]),
            n_void=sum(1 for r in rows if r["void"] and r["recorded"] is None and not r["errors"]),
            n_void_rec=sum(1 for r in rows if r["void"] and r["recorded"] is not None),
            n_evening=sum(1 for r in rows if r["evening"]),
            n_conflict=sum(1 for i in st_list if i.get("conflict")),
            n_warn=sum(1 for r in rows if r["warnings"]),
            n_inferred=sum(1 for i in st_list if i["inferred"]),
            n_over=sum(1 for i in st_list if i["warn"]),
            total_list=sum(r["amount"] for r in rows if not r["void"] and not r["evening"]),
        )
    return render(request, "quiz/tuition/bulk.html", ctx)


@admin_required
def tuition_search(request):
    """البحث برقم الوصل أو اسم التلميذ أو رقم قيده في كل السنوات."""
    q = _clean(request.GET.get("q"))
    results = []
    if q:
        results = list(TuitionPayment.objects.filter(
            Q(receipt_no__iexact=q) | Q(student__matricule=q) | Q(student__full_name__icontains=q))
            .select_related("student__section").order_by("-year", "-paid_on", "-id")[:200])
    voids = list(TuitionVoidReceipt.objects.filter(receipt_no__iexact=q).order_by("-year")) if q else []
    return render(request, "quiz/tuition/search.html", {"q": q, "results": results, "voids": voids})
