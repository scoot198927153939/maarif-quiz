"""تحديث بيانات تلاميذ الحصص المسائية من لائحة جديدة (رقم القيد، الاسم، القسم، الهاتف، الواتساب).

يُطابَق كل سطر بتلميذ موجود بالاسم ورقم الهاتف معاً، ثم تُستبدل بياناته بما في اللائحة
(رقم القيد الجديد، الاسم، القسم كما هو مكتوب، الهاتف، الواتساب). الدفعات والأشهر الخاصة والغياب
مربوطة بالتلميذ نفسه فتبقى كما هي. لا يُطبَّق شيء قبل أن يراجع المدير المعاينة ويؤكد."""
import difflib
import re
from collections import Counter

from django.contrib import messages
from django.db import transaction
from django.db.models import Q
from django.shortcuts import redirect, render
from django.utils import timezone
from openpyxl import load_workbook

from .excel import _clean
from .models import EveningGroup, EveningStudent, User
from .views import admin_required

SESSION_KEY = "evening_update_rows"
CODE_RE = re.compile(r"^[A-Za-z0-9_\-]{1,30}$")
_DIACRITICS = re.compile(r"[\u064B-\u0652\u0670\u0640]")


def norm_name(value):
    text = _DIACRITICS.sub("", _clean(value))
    for a, b in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ٱ", "ا"), ("ة", "ه"), ("ى", "ي"), ("ئ", "ي"), ("ؤ", "و")):
        text = text.replace(a, b)
    return " ".join(text.split())


def norm_phone(value):
    digits = "".join(ch for ch in _clean(value) if ch.isdigit())
    if len(digits) > 8 and digits.startswith("00222"):
        digits = digits[5:]
    elif len(digits) > 8 and digits.startswith("222"):
        digits = digits[3:]
    return digits if len(digits) >= 8 else ""


def clean_phone(value):
    """الرقم كما كُتب بعد حذف رمز 💬 والفراغات."""
    return _clean(value).replace("💬", "").replace(" ", "").strip()


def name_similarity(a, b):
    a, b = norm_name(a), norm_name(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    ta, tb = a.split(), b.split()
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    # الاسم المختصر (بعض الكلمات فقط) يطابق الاسم الكامل إذا كانت كل كلماته فيه وبالترتيب نفسه
    if len(short) >= 2 and long_[:len(short)] == short:
        ratio = max(ratio, 0.9)
    return ratio


# ---------------------------------------------------------------- قراءة اللائحة

def parse_text(text):
    """كل سطر: رقم القيد، الاسم، القسم، الهاتف، الواتساب (مفصولة بزر Tab كما تُنسخ من Excel)."""
    rows, errors = [], []
    for n, line in enumerate((text or "").splitlines(), start=1):
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) < 3:
            parts = [p.strip() for p in re.split(r"\s{2,}|;", line.strip())]
        _add_row(rows, errors, n, parts)
    return rows, errors


def parse_xlsx(file):
    try:
        wb = load_workbook(file, read_only=True, data_only=True)
    except Exception:
        return [], ["تعذّر قراءة الملف. تأكد أنه ملف Excel بصيغة ‎.xlsx"]
    rows, errors = [], []
    ws = wb.worksheets[0]
    for n, r in enumerate(ws.iter_rows(values_only=True), start=1):
        parts = [_clean(v) for v in r]
        if not any(parts):
            continue
        if n <= 2 and not parts[0].isdigit():
            continue  # سطر العناوين
        _add_row(rows, errors, n, parts)
    return rows, errors


def _add_row(rows, errors, n, parts):
    parts = parts + [""] * (5 - len(parts))
    mat, name, code, phone, wa = parts[0], parts[1], parts[2], clean_phone(parts[3]), clean_phone(parts[4])
    if not mat and not name:
        return
    if not mat or not name or not code:
        errors.append(f"السطر {n}: يجب أن يكون فيه رقم القيد والاسم والقسم ({' / '.join(p for p in parts[:3] if p)}).")
        return
    code = code.replace(" ", "")
    if not CODE_RE.match(code):
        errors.append(f"السطر {n}: اسم القسم «{code}» يجب أن يكون بالحروف اللاتينية والأرقام.")
        return
    rows.append({"line": n, "matricule": mat, "name": " ".join(name.split()), "group": code.upper(),
                 "phone": phone, "whatsapp": wa})


def row_warnings(row):
    out = []
    for label, value in (("الهاتف", row["phone"]), ("الواتساب", row["whatsapp"])):
        if value and (not value.isdigit() or len(norm_phone(value)) != 8):
            out.append(f"{label} «{value}» ليس رقماً صحيحاً من 8 أرقام")
    return out


# ---------------------------------------------------------------- المطابقة

STRONG, NAME_ONLY, PHONE_ONLY = "strong", "name", "phone"
LEVEL_LABELS = {STRONG: "الاسم والهاتف", NAME_ONLY: "الاسم فقط (الهاتف مختلف)", PHONE_ONLY: "الهاتف + اسم قريب"}


def _phones(*values):
    return {p for p in (norm_phone(v) for v in values) if p}


def _pair(row, st):
    sim = name_similarity(row["name"], st.full_name)
    phone = bool(_phones(row["phone"], row["whatsapp"]) & _phones(st.guardian_phone, st.whatsapp))
    if sim >= 0.85 and phone:
        return STRONG, 3 + sim
    if sim >= 0.9:
        return NAME_ONLY, 2 + sim
    if phone and sim >= 0.55:
        return PHONE_ONLY, 1 + sim
    return None, sim


def match_rows(rows, students):
    """يعيد لكل سطر: (التلميذ المقترح أو None، المستوى، المرشحون). كل تلميذ يُستعمل مرة واحدة."""
    pairs, candidates = [], {}
    for i, row in enumerate(rows):
        scored = []
        for st in students:
            level, score = _pair(row, st)
            scored.append((score, level, st))
            if level:
                pairs.append((score, i, st.id, level))
        scored.sort(key=lambda x: -x[0])
        candidates[i] = [(st, level) for score, level, st in scored[:5] if score >= 0.5]
    pairs.sort(key=lambda p: -p[0])
    chosen, used = {}, set()
    by_id = {st.id: st for st in students}
    for score, i, sid, level in pairs:
        if i in chosen or sid in used:
            continue
        chosen[i] = (by_id[sid], level)
        used.add(sid)
    return [(chosen.get(i, (None, None))[0], chosen.get(i, (None, None))[1], candidates[i]) for i in range(len(rows))]


def plan_groups(rows, assignment):
    """{القسم الجديد: (المجموعة الموجودة أو None، المجموعة القديمة التي ستُعاد تسميتها أو None)}.
    إن لم يوجد قسم بالاسم المكتوب تُعاد تسمية القسم القديم الذي جاء منه أغلب تلاميذه
    (فتبقى رسومه وأساتذته وامتحاناته)، وإلا يُنشأ قسم جديد."""
    existing = {g.code.upper(): g for g in EveningGroup.objects.all()}
    codes = list(dict.fromkeys(r["group"] for r in rows))
    origins = {c: Counter() for c in codes}
    for row, st in zip(rows, assignment):
        if st is not None:
            origins[row["group"]][st.group_id] += 1
    plan, taken = {}, set()
    for code in sorted(codes, key=lambda c: -sum(origins[c].values())):
        if code in existing:
            plan[code] = (existing[code], None)
            continue
        rename = None
        for gid, _n in origins[code].most_common():
            g = next((x for x in existing.values() if x.id == gid), None)
            if g and gid not in taken and g.code.upper() not in codes:
                rename = g
                break
        if rename:
            taken.add(rename.id)
        plan[code] = (None, rename)
    return plan


# ---------------------------------------------------------------- الصفحات

def _students():
    return list(EveningStudent.objects.select_related("group", "user").order_by("group__code", "full_name"))


@admin_required
def evening_update(request):
    if request.method == "POST" and request.POST.get("step") == "apply":
        return _apply(request)
    if request.method == "POST":
        if request.FILES.get("file"):
            rows, errors = parse_xlsx(request.FILES["file"])
        else:
            rows, errors = parse_text(request.POST.get("text"))
        mats = Counter(r["matricule"] for r in rows)
        errors += [f"رقم القيد {m} مكرر في اللائحة." for m, n in mats.items() if n > 1]
        if not rows and not errors:
            errors.append("الصق اللائحة أولاً أو اختر ملف Excel.")
        if errors:
            for e in errors[:20]:
                messages.error(request, e)
            return render(request, "quiz/evening/update.html", {"text": request.POST.get("text", "")})
        request.session[SESSION_KEY] = rows
        return redirect("evening_update")

    if request.GET.get("reset"):
        request.session.pop(SESSION_KEY, None)
        return redirect("evening_update")
    rows = request.session.get(SESSION_KEY)
    if not rows:
        return render(request, "quiz/evening/update.html", {})
    students = _students()
    matches = match_rows(rows, students)
    assignment = [m[0] for m in matches]
    plan = plan_groups(rows, assignment)
    used = {st.id for st in assignment if st}
    items = []
    for i, (row, (st, level, cands)) in enumerate(zip(rows, matches)):
        if st and level == PHONE_ONLY and not any(c.id == st.id for c, _l in cands):
            cands = [(st, level)] + cands
        items.append({"i": i, "row": row, "student": st, "level": level, "level_label": LEVEL_LABELS.get(level, ""),
                      "candidates": cands, "warnings": row_warnings(row)})
    missing = [s for s in students if s.id not in used and s.is_active]
    renames = [(old.code, code) for code, (g, old) in plan.items() if old]
    creates = [code for code, (g, old) in plan.items() if g is None and old is None]
    counts = Counter(it["level"] or "new" for it in items)
    return render(request, "quiz/evening/update.html", {
        "items": items, "missing": missing, "renames": renames, "creates": creates, "counts": counts,
        "all_students": students,
    })


def _account_for(st, new_mat, old_mat, notes):
    """يجعل حساب دخول التلميذ يوافق رقم القيد الجديد."""
    u = st.user
    taken = User.objects.filter(Q(username=new_mat) | Q(matricule=new_mat))
    if u is not None and (u.classe_id or u.section_id):
        return  # حسابه في المدرسة النهارية: لا نغيّره
    if u is not None:
        if u.username == new_mat:
            return
        if taken.exclude(pk=u.pk).exists():
            notes.append(f"{st.full_name}: لم يتغيّر اسم الدخول ({u.username}) لأن الرقم {new_mat} مستعمل في حساب آخر.")
            return
        if u.username == old_mat or u.matricule == old_mat:
            u.username = new_mat
            u.matricule = new_mat
            u.full_name = st.full_name
            fields = ["username", "matricule", "full_name"]
            if u.must_change_password:  # لم يغيّر كلمة المرور بعد، فهي رقم القيد القديم
                u.set_password(new_mat)
                fields.append("password")
            u.save(update_fields=fields)
        return
    other = taken.first()
    if other is not None:
        if other.is_student and name_similarity(other.full_name, st.full_name) >= 0.85:
            st.user = other
            st.save(update_fields=["user"])
        else:
            notes.append(f"{st.full_name}: لم يُنشأ له حساب لأن الرقم {new_mat} مستعمل في حساب {other.full_name or other.username}.")
        return
    st.ensure_account()


def _apply(request):
    rows = request.session.get(SESSION_KEY)
    if not rows:
        messages.error(request, "انتهت المعاينة. الصق اللائحة مرة أخرى.")
        return redirect("evening_update")
    students = {s.id: s for s in _students()}
    choice, errors = [], []
    for i, row in enumerate(rows):
        value = request.POST.get(f"row_{i}", "skip")
        if value.isdigit() and int(value) in students:
            choice.append(students[int(value)])
        elif value == "new":
            choice.append("new")
        else:
            choice.append(None)
    picked = Counter(c.id for c in choice if isinstance(c, EveningStudent))
    for sid, n in picked.items():
        if n > 1:
            errors.append(f"التلميذ {students[sid].full_name} ({students[sid].matricule}) اختير لأكثر من سطر.")
    assignment = [c if isinstance(c, EveningStudent) else None for c in choice]
    plan = plan_groups(rows, assignment)
    deactivate = {int(x) for x in request.POST.getlist("deactivate") if x.isdigit()} - set(picked)
    # تعارض رقم القيد مع تلميذ لا يُحدَّث في القسم نفسه
    final_gid = {}
    for code, (g, old) in plan.items():
        final_gid[code] = g.id if g else (old.id if old else None)
    for row, c in zip(rows, choice):
        if c is None:
            continue
        gid = final_gid[row["group"]]
        if gid and EveningStudent.objects.filter(group_id=gid, matricule=row["matricule"]).exclude(
                pk__in=list(picked)).exists():
            errors.append(f"رقم القيد {row['matricule']} موجود من قبل لتلميذ آخر في القسم {row['group']}.")
    if errors:
        for e in errors[:20]:
            messages.error(request, e)
        messages.error(request, "لم يُطبَّق شيء. صحّح الاختيار ثم أعد التأكيد.")
        return redirect("evening_update")

    notes, updated, created, renamed = [], 0, 0, []
    today = timezone.localdate()
    with transaction.atomic():
        groups = {}
        for code, (g, old) in plan.items():
            if g is None and old is not None:
                renamed.append(f"{old.code} ← {code}")
                old.code = code
                old.save(update_fields=["code"])
                g = old
            elif g is None:
                g = EveningGroup.objects.create(code=code)
            groups[code] = g
        old_mats = {}
        for st in assignment:
            if st is not None:
                old_mats[st.id] = st.matricule
                st.matricule = f"~{st.id}"
                st.save(update_fields=["matricule"])
        for row, c in zip(rows, choice):
            if c is None:
                continue
            if c == "new":
                st = EveningStudent(registered_on=today)
                created += 1
            else:
                st = c
                updated += 1
            st.group = groups[row["group"]]
            st.matricule = row["matricule"]
            st.full_name = row["name"]
            # خانة فارغة في اللائحة لا تمحو الرقم القديم
            st.guardian_phone = row["phone"] or st.guardian_phone
            st.whatsapp = row["whatsapp"] or st.whatsapp
            st.is_active = True
            st.withdrawn_on = None
            st.save()
            _account_for(st, row["matricule"], old_mats.get(st.id, ""), notes)
        n_off = EveningStudent.objects.filter(pk__in=deactivate).update(is_active=False)
    request.session.pop(SESSION_KEY, None)
    msg = f"تم التحديث: {updated} تلميذ حُدّثت بياناته، {created} تلميذ جديد"
    if n_off:
        msg += f"، {n_off} تلميذ أُوقف"
    if renamed:
        msg += "، وأُعيدت تسمية الأقسام: " + "، ".join(renamed)
    messages.success(request, msg + ". الدفعات بقيت كما هي.")
    for n in notes:
        messages.warning(request, n)
    return redirect("evening_home")
