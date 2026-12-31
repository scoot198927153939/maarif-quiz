"""استيراد لائحة التلاميذ للمحاسبة الصباحية: رقم القيد، نسبة الخصم، الاسم، القسم، الهاتفان، Retiré،
والبيانات الإدارية (الاسم باللاتينية، NNI، RIM، مكان وتاريخ الميلاد). معاينة ثم تأكيد.
Retiré = 1: انسحب وأُرجع له كل ما دفع (المُرجَع يتبع وصولاته حتى بعد إدخالها)."""
import re
from decimal import Decimal

from django.contrib import messages
from django.db import transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from .evening import _parse_date
from .excel import _clean, _norm_header, is_retired
from django.db.models import Count

from .models import Attempt, Grade, Section, TuitionAccount, TuitionPayment, User, is_free_matricule
from .tuition import _set_guardian_active, norm_pct, _year, _year_ctx, names_close
from .views import admin_required

SESSION_KEY = "tuition_students_import"
EMPTY = {"", "n/a", "na", "-", "0", "none", "null"}
FIELDS = ("name", "section", "phone1", "phone2", "name_latin", "nni", "rim", "birth_place", "birth_date")
FIELD_LABELS = {"name": "الاسم", "section": "القسم", "phone1": "TEL1", "phone2": "TEL2W", "name_latin": "الاسم باللاتينية",
                "nni": "NNI", "rim": "RIM", "birth_place": "مكان الميلاد", "birth_date": "تاريخ الميلاد",
                "discount": "الخصم", "retired": "الانسحاب"}


def _col_key(h):
    h = _norm_header(h)
    if not h:
        return None
    if h in ("matr", "mtr", "matricule") or "قيد" in h:
        return "matricule"
    if h.startswith("pour") or h in ("%", "نسبة", "الخصم", "remise"):
        return "pct"
    if "retir" in h or "منسحب" in h:
        return "retired"
    if h in ("tel1", "tél1", "phone1") or h == "هاتفالوكيل":
        return "phone1"
    if h.startswith("tel2") or h.startswith("tél2") or "واتساب" in h or "whatsapp" in h:
        return "phone2"
    if h in ("studentname", "nom latin", "nomlatin") or "latin" in h:
        return "name_latin"
    if h == "nni":
        return "nni"
    if h == "rim":
        return "rim"
    if "birthplace" in h or "lieu" in h or "مكانالميلاد" in h:
        return "birth_place"
    if "birthdate" in h or "naissance" in h or "تاريخالميلاد" in h:
        return "birth_date"
    if h in ("الاسم", "اسمالتلميذ", "اسمالطالب", "nom", "name"):
        return "name"
    if h in ("القسم", "الفصل", "clas.", "clas", "classe", "section"):
        return "section"
    return None


def _value(v):
    t = _clean(v)
    return "" if t.lower() in EMPTY else t


def _phone(raw, warnings, label):
    t = _clean(raw)
    if not t or t.lower() in EMPTY:
        return ""
    if "e+" in t.lower():
        warnings.append(f"{label} غير مفهوم ({t}) فلم يُغيَّر")
        return None
    digits = "".join(ch for ch in t if ch.isdigit())
    if digits.startswith("00"):  # رقم دولي مكتوب بـ 00
        digits = digits[2:]
    if digits.startswith("222") and len(digits) == 11:
        digits = digits[3:]
    # 8 أرقام = رقم موريتاني؛ من 10 إلى 15 رقماً = رقم دولي (الصين، إسبانيا، فرنسا ...)
    if len(digits) != 8 and not 10 <= len(digits) <= 15:
        warnings.append(f"{label} فيه {len(digits)} أرقام ({digits})")
    return digits


def _table(request):
    """صفوف الجدول من ملف Excel أو من النص الملصوق."""
    f = request.FILES.get("file")
    if f:
        wb = load_workbook(f, read_only=True, data_only=True)
        return [list(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
    return [line.split("\t") for line in (request.POST.get("text") or "").splitlines()]


def parse_students(table):
    """يرجع (الصفوف، الأخطاء). العناوين في أول سطر فيه MATR."""
    rows, errors = [], []
    cols, start = None, 0
    for i, r in enumerate(table[:10]):
        keys = [_col_key(c) for c in r]
        if "matricule" in keys:
            cols = {}
            for j, k in enumerate(keys):
                if k and k not in cols:
                    cols[k] = j
            start = i + 1
            break
    if cols is None:
        return [], ["لم أجد سطر العناوين (MATR، POUR، الاسم، القسم، TEL1، TEL2W، Retiré ...)."]

    def get(r, k):
        j = cols.get(k)
        return r[j] if j is not None and j < len(r) else None

    for n, r in enumerate(table[start:], start=start + 1):
        mat = "".join(ch for ch in _clean(get(r, "matricule")) if ch.isdigit())
        if not mat:
            continue
        warnings = []
        raw_pct = _clean(get(r, "pct")).replace("%", "").replace(",", ".").strip()
        try:
            pct = float(raw_pct) if raw_pct else 0.0
            if 0 < pct <= 1 and "." in raw_pct:  # خلية Excel بصيغة نسبة: 0.1 = 10%
                pct *= 100
            pct = norm_pct(round(pct, 2))
        except ValueError:
            warnings.append(f"نسبة الخصم غير مفهومة ({raw_pct})")
            pct = 0
        if pct > 100:
            warnings.append(f"نسبة الخصم {pct}% أكبر من 100")
            pct = 100
        if is_free_matricule(mat):
            pct = 100  # 1801–1899 مجاني دائماً
        place, bdate = _value(get(r, "birth_place")), get(r, "birth_date")
        day = _parse_date(bdate) if _value(bdate) else None
        if _value(bdate) and day is None:
            warnings.append(f"تاريخ الميلاد غير مفهوم ({_clean(bdate)})")
        if place and _parse_date(place):  # تاريخ الميلاد مكتوب في خانة مكان الميلاد
            day = day or _parse_date(place)
            place = ""
        rows.append({
            "line": n, "matricule": mat, "pct": pct,
            "name": " ".join(_clean(get(r, "name")).split()),
            "section": _clean(get(r, "section")).upper().replace(" ", ""),
            "phone1": _phone(get(r, "phone1"), warnings, "TEL1"),
            "phone2": _phone(get(r, "phone2"), warnings, "TEL2W"),
            "retired": is_retired(get(r, "retired")),
            "name_latin": _value(get(r, "name_latin")), "nni": _value(get(r, "nni")), "rim": _value(get(r, "rim")),
            "birth_place": place, "birth_date": day.isoformat() if day else "",
            "warnings": warnings,
        })
    return rows, errors


def check_students(year, rows):
    """يقارن كل سطر بالموقع: جديد، تغييرات، تنبيهات، أخطاء."""
    sections = {s.code.upper(): s for s in Section.objects.all()}
    users = {u.matricule: u for u in User.objects.filter(matricule__in=[r["matricule"] for r in rows])
             .select_related("section")}
    by_username = {u.username: u for u in User.objects.filter(username__in=[r["matricule"] for r in rows])}
    accounts = {a.student_id: a for a in TuitionAccount.objects.filter(year=year)}
    paid = {}
    for p in TuitionPayment.objects.filter(year=year).only("student_id", "amount"):
        paid[p.student_id] = paid.get(p.student_id, 0) + p.amount
    ids = [u.id for u in users.values()]
    n_grades = dict(Grade.objects.filter(student_id__in=ids, score__isnull=False).values("student_id")
                    .annotate(n=Count("id")).values_list("student_id", "n"))
    n_exams = dict(Attempt.objects.filter(student_id__in=ids).values("student_id")
                   .annotate(n=Count("id")).values_list("student_id", "n"))
    seen, names = {}, {}
    for r in rows:
        names.setdefault(" ".join(r["name"].split()), []).append(r["matricule"])
    for r in rows:
        r["errors"], r["changes"] = [], []
        r["warnings"] = list(r.get("warnings") or [])
        r["skip_default"] = False
        if r["matricule"] in seen:
            r["errors"].append(f"رقم القيد مكرر في اللائحة (السطر {seen[r['matricule']]})")
        seen.setdefault(r["matricule"], r["line"])
        same = [m for m in names.get(" ".join(r["name"].split()), []) if m != r["matricule"]]
        if same and r["name"]:
            r["warnings"].append(f"نفس الاسم برقم القيد {', '.join(same)}")
        sec = sections.get(r["section"]) if r["section"] else None
        if r["section"] and sec is None:
            r["errors"].append(f"القسم «{r['section']}» غير موجود")
        u = users.get(r["matricule"])
        if u is None and r["matricule"] in by_username:
            other = by_username[r["matricule"]]
            if not other.is_student:
                r["errors"].append("رقم القيد مستعمل اسماً لحساب غير تلميذ")
            else:
                u = other
        r["student"] = u
        if u is not None and not u.is_student:
            r["errors"].append("رقم القيد لحساب غير تلميذ")
        if u is None:
            if not r["section"]:
                r["errors"].append("تلميذ جديد بدون قسم")
            r["new"] = True
            continue
        r["new"] = False
        r["skip_default"] = False
        results = []
        if n_grades.get(u.id):
            results.append(f"{n_grades[u.id]} نقطة")
        if n_exams.get(u.id):
            results.append(f"{n_exams[u.id]} امتحان على الموقع")
        results = " و".join(results)
        if r["name"] and not names_close(r["name"], u.full_name):
            r["warnings"].append(f"الاسم في الموقع: {u.full_name}"
                                 + (f" وله {results}" if results else "")
                                 + ". متروك تلقائياً حتى تتأكد أنه نفس التلميذ")
            r["skip_default"] = True
        cur_sec = u.section.code.upper() if u.section else ""
        if results and r["section"] and cur_sec and r["section"] != cur_sec:
            r["warnings"].append(f"له {results} في {cur_sec}: تبقى نتائجه كما هي، وتظهر مع قسمه الجديد {r['section']}")
        if results and r["retired"] and u.is_active:
            r["warnings"].append(f"له {results}: تبقى محفوظة، لكنه يختفي من جداول النقاط فيتغيّر ترتيب قسمه ومعدّله")
        cur = {"name": u.full_name, "section": u.section.code.upper() if u.section else "",
               "phone1": u.guardian_phone, "phone2": u.guardian_phone2, "name_latin": u.name_latin, "nni": u.nni,
               "rim": u.rim, "birth_place": u.birth_place,
               "birth_date": u.birth_date.isoformat() if u.birth_date else ""}
        for k in FIELDS:
            new = r[k]
            if new is None or new == "" or new == cur[k]:
                continue
            r["changes"].append(f"{FIELD_LABELS[k]}: {cur[k] or '—'} ← {new}")
        acc = accounts.get(u.id)
        old_pct = norm_pct(acc.discount) if acc else 0
        if r["pct"] != old_pct:
            r["changes"].append(f"الخصم: {old_pct}% ← {r['pct']}%")
        withdrawn = bool(acc and acc.withdrawn_on)
        if r["retired"] and not withdrawn:
            r["changes"].append("انسحاب مع إرجاع كل المبلغ")
        elif not r["retired"] and (withdrawn or not u.is_active):
            r["changes"].append("يعود مسجّلاً (كان منسحباً)")
        if r["pct"] == 100 and paid.get(u.id) and not is_free_matricule(u.matricule):
            r["warnings"].append(f"خصم 100% وله وصولات بـ {paid[u.id]}")
    listed = {r["matricule"] for r in rows}
    missing = list(User.objects.filter(role=User.STUDENT, is_active=True).exclude(matricule__in=listed)
                   .select_related("section").order_by("matricule"))
    return rows, missing


@admin_required
def tuition_students_import(request):
    year = _year(request)
    here = f"{reverse('tuition_students_import')}?year={year}"
    ctx = _year_ctx(year)
    saved = request.session.get(SESSION_KEY) or {}
    if saved.get("year") != year:
        saved = {}
    if request.GET.get("reset"):
        request.session.pop(SESSION_KEY, None)
        return redirect(here)
    if request.method == "POST" and request.POST.get("step") == "apply":
        if not saved:
            messages.error(request, "انتهت المعاينة. أعد لصق اللائحة.")
            return redirect(here)
        rows, _missing = check_students(year, saved["rows"])
        sections = {s.code.upper(): s for s in Section.objects.all()}
        today = timezone.localdate()
        n_new = n_upd = n_out = n_back = 0
        skipped = []
        with transaction.atomic():
            for r in rows:
                if r["errors"]:
                    skipped.append(f"{r['matricule']} ({'، '.join(r['errors'])})")
                    continue
                if request.POST.get(f"skip_{r['line']}"):
                    skipped.append(f"{r['matricule']} (تركته)")
                    continue
                u = r["student"]
                if u is None:
                    u = User(username=r["matricule"], role=User.STUDENT, matricule=r["matricule"],
                             must_change_password=True)
                    u.set_password(r["matricule"])
                    n_new += 1
                elif r["changes"]:
                    n_upd += 1
                if r["name"]:
                    u.full_name = r["name"]
                if r["section"]:
                    u.section = sections[r["section"]]
                if r["phone1"] is not None and r["phone1"] != "":
                    u.guardian_phone = r["phone1"]
                if r["phone2"] is not None and r["phone2"] != "":
                    u.guardian_phone2 = r["phone2"]
                for k in ("name_latin", "nni", "rim", "birth_place"):
                    if r[k]:
                        setattr(u, k, r[k][:getattr(User, k).field.max_length])
                if r["birth_date"]:
                    u.birth_date = _parse_date(r["birth_date"])
                was_active = u.is_active if u.pk else True
                u.is_active = not r["retired"]
                u.save()
                acc, _ = TuitionAccount.objects.get_or_create(student=u, year=year)
                acc.discount = Decimal(str(r["pct"]))
                if r["retired"]:
                    if not acc.withdrawn_on:
                        acc.withdrawn_on = today
                        acc.refund_note = "منسحب في لائحة التلاميذ"
                        n_out += 1
                    acc.refund_all = True
                elif acc.withdrawn_on:
                    acc.withdrawn_on, acc.refund_amount, acc.refund_all, acc.refund_note = None, 0, False, ""
                    n_back += 1
                elif not was_active:
                    n_back += 1
                acc.save()
                if was_active != u.is_active:
                    _set_guardian_active(u)
        request.session.pop(SESSION_KEY, None)
        messages.success(request, f"تم: {n_new} تلميذ جديد، {n_upd} تلميذ عُدّلت بياناته، {n_out} انسحاب جديد"
                                  f" (أُرجع لهم كل المبلغ)، {n_back} عادوا مسجّلين.")
        if skipped:
            messages.warning(request, "لم تُستورد: " + "؛ ".join(skipped[:80]))
        return redirect(f"{reverse('tuition_home')}?year={year}&show=all")
    if request.method == "POST":
        try:
            rows, errors = parse_students(_table(request))
        except Exception:
            rows, errors = [], ["تعذّر قراءة الملف. استعمل ملف ‎.xlsx أو الصق الجدول."]
        if not rows and not errors:
            errors.append("لا يوجد تلاميذ في اللائحة.")
        for e in errors[:15]:
            messages.error(request, e)
        if not rows:
            return render(request, "quiz/tuition/students_import.html", {**ctx, "text": request.POST.get("text", "")})
        request.session[SESSION_KEY] = {"year": year, "rows": rows}
        return redirect(here)
    if saved:
        rows, missing = check_students(year, saved["rows"])
        order = lambda r: (0 if r["errors"] else 1 if r["warnings"] else 2 if r["new"] or r["changes"] else 3, r["line"])
        rows = sorted(rows, key=order)
        ctx.update(rows=rows, missing=missing,
                   n_new=sum(1 for r in rows if r["new"] and not r["errors"]),
                   n_changed=sum(1 for r in rows if not r["new"] and r["changes"] and not r["errors"]),
                   n_same=sum(1 for r in rows if not r["new"] and not r["changes"] and not r["errors"]),
                   n_bad=sum(1 for r in rows if r["errors"]), n_warn=sum(1 for r in rows if r["warnings"]),
                   n_retired=sum(1 for r in rows if r["retired"]),
                   n_disc=sum(1 for r in rows if r["pct"]))
    return render(request, "quiz/tuition/students_import.html", ctx)
