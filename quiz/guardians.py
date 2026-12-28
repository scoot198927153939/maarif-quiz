"""فرز التلاميذ حسب الوكيل: يقترح الموقع مجموعات الإخوة من أرقام هاتف الوكيل والواتساب،
ومن تشابه اسم الأب، ثم يؤكد المشرف كل مجموعة أو يفصل منها أو يدمج وكيلين.
لا يُنشأ أي حساب هنا: الحسابات تأتي بعد التأكيد."""
import re
import unicodedata
from urllib.parse import urlencode

from django.contrib import messages
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font

from .excel import HEADER_FILL, HEADER_FONT
from .models import STUDENT_ORDER, Guardian, User
from .views import admin_required, xlsx_response

# مجموعة أكبر من هذا العدد غالبا رقم مكتوب لعدة تلاميذ ليسوا إخوة (رقم المدرسة مثلا)
BIG_GROUP = 6
TABS = ("suggest", "names", "singles", "nonumber", "confirmed")


# ---------------------------------------------------------------- الأرقام والأسماء

def norm_phone(raw):
    """الأرقام فقط، بدون رمز الدولة 222. رقم أقصر من 7 أرقام يُهمل."""
    d = "".join(ch for ch in (raw or "") if ch.isdigit())
    if d.startswith("00"):
        d = d[2:]
    if d.startswith("222") and len(d) == 11:
        d = d[3:]
    return d if len(d) >= 7 else ""


def student_numbers(st):
    return {n for n in (norm_phone(st.guardian_phone), norm_phone(st.guardian_phone2), norm_phone(st.whatsapp)) if n}


_AR_DIACRITICS = re.compile(r"[\u0610-\u061a\u064b-\u065f\u0670\u0640]")
_AR_MAP = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي", "ؤ": "و", "ئ": "ي"})
_LINK_WORDS = {"ولد", "بنت", "ould", "mint", "o", "fils", "fille", "ben", "bint"}


def name_tokens(name):
    s = _AR_DIACRITICS.sub("", (name or "").translate(_AR_MAP))
    s = "".join(ch for ch in unicodedata.normalize("NFKD", s) if not unicodedata.combining(ch)).lower()
    s = re.sub(r"[^\w\s]", " ", s).replace("_", " ")
    return [t for t in s.split() if t not in _LINK_WORDS]


def father_key(name):
    """ما بعد الاسم الأول (اسم الأب والجد). لا يُعتد به إلا إذا كان كلمتين أو أكثر."""
    t = name_tokens(name)
    return " ".join(t[1:]) if len(t) >= 3 else ""


def names_similar(a, b):
    ka, kb = father_key(a), father_key(b)
    if ka and ka == kb:
        return True
    ta, tb = name_tokens(a), name_tokens(b)
    return len(ta) >= 3 and len(tb) >= 3 and ta[-2:] == tb[-2:]


def father_guess(name):
    parts = [p for p in (name or "").split() if p not in _LINK_WORDS]
    return " ".join(parts[1:]) if len(parts) >= 2 else ""


# ---------------------------------------------------------------- الاقتراحات

def _students():
    return list(User.objects.filter(role=User.STUDENT, is_active=True)
                .select_related("section", "classe", "guardian").order_by(*STUDENT_ORDER))


def _components(students):
    """يجمع التلاميذ الذين يشتركون في رقم (مباشرة أو عبر أخ ثالث)."""
    parent = {s.id: s.id for s in students}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    owner = {}
    for s in students:
        s.numbers = student_numbers(s)
        for n in s.numbers:
            if n in owner:
                parent[find(s.id)] = find(owner[n])
            else:
                owner[n] = s.id
    groups = {}
    for s in students:
        groups.setdefault(find(s.id), []).append(s)
    return list(groups.values())


def _describe(students):
    """لكل تلميذ في المجموعة قوة الدليل: رقمان، رقم واحد، تشابه اسم الأب."""
    members = []
    for s in students:
        others = [o for o in students if o is not s]
        members.append({
            "s": s,
            "shared": min(2, max((len(s.numbers & o.numbers) for o in others), default=0)),
            "name_match": any(names_similar(s.full_name, o.full_name) for o in others),
        })
    numbers = set().union(*(s.numbers for s in students))
    strong = all(m["shared"] >= 2 for m in members)
    guardians = {s.guardian for s in students if s.guardian_id}
    return {
        "members": members, "numbers": sorted(numbers), "strong": strong, "big": len(students) > BIG_GROUP,
        "level": "قوي" if strong else ("احتمال" if all(m["shared"] == 0 for m in members) else "جيد"),
        "guardian": next(iter(guardians)) if len(guardians) == 1 else None,
        "anchor": f"g{students[0].pk}",
        "name_guess": father_guess(students[0].full_name),
    }


def build_suggestions(students=None):
    students = _students() if students is None else students
    comps = _components(students)
    number_groups, singles, nonumber = [], [], []
    comp_of = {s.id: i for i, comp in enumerate(comps) for s in comp}
    for comp in comps:
        if len(comp) >= 2:
            if any(not s.guardian_id for s in comp):
                number_groups.append(_describe(comp))
        else:
            s = comp[0]
            if s.guardian_id:
                continue
            (singles if s.numbers else nonumber).append(s)
    # احتمال: نفس اسم الأب ولكن الأرقام مختلفة أو ناقصة (تلاميذ بلا وكيل فقط)
    by_father = {}
    for s in students:
        if s.guardian_id:
            continue
        k = father_key(s.full_name)
        if k:
            by_father.setdefault(k, []).append(s)
    name_groups = []
    for k, members in by_father.items():
        if len(members) < 2:
            continue
        # إن كانوا كلهم في مجموعة أرقام واحدة فقد ظهروا هناك
        if len({comp_of[s.id] for s in members}) == 1:
            continue
        name_groups.append(_describe(members))
    name_ids = {m["s"].id for g in name_groups for m in g["members"]}
    for s in singles:
        s.in_names = s.id in name_ids
    number_groups.sort(key=lambda g: (g["big"], not g["strong"], -len(g["members"])))
    name_groups.sort(key=lambda g: -len(g["members"]))
    return {"groups": number_groups, "names": name_groups, "singles": singles, "nonumber": nonumber}


# ---------------------------------------------------------------- الصفحات

def _cleanup():
    """يحذف الوكلاء الذين لم يبق لهم تلميذ، مع حسابات دخولهم."""
    empty = Guardian.objects.annotate(n=Count("students")).filter(n=0)
    User.objects.filter(role=User.GUARDIAN, guardian_profile__in=empty).delete()
    empty.delete()


def _new_guardian(request, students, name=""):
    nums_phone = [norm_phone(s.guardian_phone) for s in students if norm_phone(s.guardian_phone)]
    nums_wa = [norm_phone(s.wa_number) for s in students if norm_phone(s.wa_number)]
    return Guardian.objects.create(
        name=name[:150], phone=nums_phone[0] if nums_phone else "", whatsapp=nums_wa[0] if nums_wa else "",
        confirmed_by=request.user)


@admin_required
def guardians_home(request):
    tab = request.GET.get("tab") if request.GET.get("tab") in TABS else "suggest"
    data = build_suggestions()
    confirmed = []
    q = " ".join(request.GET.get("q", "").split())
    if tab == "confirmed":
        qs = Guardian.objects.annotate(n=Count("students")).filter(n__gt=0).prefetch_related("students__section")
        if q:
            qs = qs.filter(Q(name__icontains=q) | Q(phone__contains=q) | Q(whatsapp__contains=q)
                           | Q(students__full_name__icontains=q) | Q(students__matricule=q)).distinct()
        confirmed = list(qs.order_by("-n", "id"))
        for g in confirmed:
            g.members = sorted(g.students.all(), key=lambda s: (len(s.matricule or ""), s.matricule or ""))
    stats = {
        "students": User.objects.filter(role=User.STUDENT, is_active=True).count(),
        "with_guardian": User.objects.filter(role=User.STUDENT, is_active=True, guardian__isnull=False).count(),
        "guardians": Guardian.objects.annotate(n=Count("students")).filter(n__gt=0).count(),
        "families": Guardian.objects.annotate(n=Count("students")).filter(n__gt=1).count(),
    }
    return render(request, "quiz/guardians/home.html", {
        "tab": tab, "stats": stats, "q": q, "confirmed": confirmed, "big": BIG_GROUP,
        "groups": data["groups"], "names": data["names"], "singles": data["singles"], "nonumber": data["nonumber"],
    })


def _back(request, default_tab="suggest"):
    tab = request.POST.get("tab") if request.POST.get("tab") in TABS else default_tab
    params = {"tab": tab}
    if request.POST.get("q"):
        params["q"] = request.POST["q"]
    anchor = re.sub(r"[^\w-]", "", request.POST.get("anchor", ""))
    return redirect(reverse("guardians_home") + "?" + urlencode(params) + (f"#{anchor}" if anchor else ""))


@admin_required
@require_POST
def guardians_confirm(request):
    """تأكيد مجموعة: التلاميذ المؤشَّر عليهم يصبحون تحت وكيل واحد، والباقون يبقون في الاقتراحات."""
    ids = [int(i) for i in request.POST.getlist("students") if i.isdigit()]
    students = list(User.objects.filter(role=User.STUDENT, pk__in=ids))
    if not students:
        messages.error(request, "لم تختر أي تلميذ.")
        return _back(request)
    name = " ".join(request.POST.get("name", "").split())
    guardian = Guardian.objects.filter(pk=request.POST.get("guardian") or 0).first()
    if guardian:
        if name:
            guardian.name = name[:150]
            guardian.save(update_fields=["name"])
    else:
        guardian = _new_guardian(request, students, name)
    User.objects.filter(pk__in=[s.pk for s in students]).update(guardian=guardian)
    _cleanup()
    ensure_account(guardian)
    messages.success(request, f"تم تأكيد وكيل {guardian} لـ {len(students)} تلميذ.")
    return _back(request)


@admin_required
@require_POST
def guardians_singles(request):
    """كل تلميذ رقمه لا يشترك فيه أحد يُسجَّل له وكيل خاص به (يمكن دمجه لاحقا)."""
    data = build_suggestions()
    skip_names = request.POST.get("skip_names") == "1"
    n = 0
    for s in data["singles"]:
        if skip_names and s.in_names:
            continue
        g = _new_guardian(request, [s], father_guess(s.full_name))
        User.objects.filter(pk=s.pk).update(guardian=g)
        ensure_account(g)
        n += 1
    messages.success(request, f"تم تسجيل {n} وكيل لكل منهم تلميذ واحد.")
    return _back(request, "singles")


@admin_required
@require_POST
def guardian_update(request, pk):
    guardian = get_object_or_404(Guardian, pk=pk)
    action = request.POST.get("action")
    matricule = (request.POST.get("matricule") or "").strip()
    if action == "rename":
        guardian.name = " ".join(request.POST.get("name", "").split())[:150]
        guardian.phone = norm_phone(request.POST.get("phone")) or guardian.phone
        guardian.whatsapp = norm_phone(request.POST.get("whatsapp")) or guardian.whatsapp
        guardian.save()
        messages.success(request, "تم حفظ بيانات الوكيل.")
    elif action == "remove":
        User.objects.filter(pk=request.POST.get("student") or 0, guardian=guardian).update(guardian=None)
        messages.success(request, "تم فصل التلميذ عن هذا الوكيل، وعاد إلى الاقتراحات.")
    elif action in ("add", "merge"):
        st = User.objects.filter(role=User.STUDENT, matricule=matricule).select_related("guardian").first()
        if not st:
            messages.error(request, f"لا يوجد تلميذ برقم القيد {matricule}.")
        elif st.guardian_id == guardian.pk:
            messages.error(request, f"{st} تابع لهذا الوكيل من قبل.")
        elif action == "merge" and st.guardian_id:
            other = st.guardian
            n = other.students.update(guardian=guardian)
            for f in ("name", "phone", "whatsapp"):
                if not getattr(guardian, f) and getattr(other, f):
                    setattr(guardian, f, getattr(other, f))
            guardian.save()
            messages.success(request, f"تم دمج وكيل {other} مع هذا الوكيل ({n} تلميذ).")
        else:
            User.objects.filter(pk=st.pk).update(guardian=guardian)
            messages.success(request, f"تمت إضافة {st} إلى هذا الوكيل.")
    elif action == "delete":
        n = guardian.students.update(guardian=None)
        messages.success(request, f"تم إلغاء الوكيل، وعاد {n} تلميذ إلى الاقتراحات.")
    _cleanup()
    return _back(request, "confirmed")


@admin_required
def guardians_export(request):
    """Excel: الوكلاء المؤكدون ثم المجموعات المقترحة، تلميذ في كل سطر."""
    wb = Workbook()
    ws = wb.active
    ws.title = "الوكلاء"
    ws.sheet_view.rightToLeft = True
    head = ["رقم الوكيل", "الحالة", "اسم الوكيل", "هاتف الوكيل", "الواتساب", "رقم القيد", "اسم التلميذ", "الفصل",
            "هاتف التلميذ (الوكيل)", "واتساب التلميذ", "الدليل"]
    ws.append(head)
    for c in ws[1]:
        c.fill, c.font, c.alignment = HEADER_FILL, HEADER_FONT, Alignment(horizontal="center")

    def row(gid, status, name, phone, wa, s, proof=""):
        ws.append([gid, status, name, phone, wa, s.matricule or "", s.full_name or s.username,
                   str(s.section or s.classe or ""), s.guardian_phone, s.wa_number, proof])

    for g in Guardian.objects.annotate(n=Count("students")).filter(n__gt=0).order_by("-n", "id"):
        for s in g.students.select_related("section", "classe").order_by(*STUDENT_ORDER):
            row(g.pk, "مؤكد", g.name, g.phone, g.whatsapp, s)
    data = build_suggestions()
    for i, g in enumerate(data["groups"] + data["names"], 1):
        for m in g["members"]:
            s = m["s"]
            proof = {2: "رقمان", 1: "رقم واحد"}.get(m["shared"], "")
            if m["name_match"]:
                proof = (proof + " + " if proof else "") + "اسم الأب متشابه"
            row(f"م{i}", f"مقترح ({g['level']})", "", ", ".join(g["numbers"][:2]), "", s, proof)
    for col, w in zip("ABCDEFGHIJK", (10, 14, 22, 14, 14, 11, 30, 9, 16, 16, 22)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A2"
    ws["A1"].font = Font(bold=True, color="FFFFFF")
    return xlsx_response(wb, "guardians.xlsx")


# ---------------------------------------------------------------- حسابات الوكلاء

SIGNATURE = "مسؤول الشؤون الطلابية: محمد اسحاق"


def _children(g):
    return list(g.students.filter(is_active=True).select_related("section", "classe").order_by(*STUDENT_ORDER))


def _new_pin():
    import secrets
    return f"{secrets.randbelow(10000):04d}"


def _free_username(number, guardian):
    taken = User.objects.filter(username=number)
    if guardian.user_id:
        taken = taken.exclude(pk=guardian.user_id)
    return not taken.exists()


def ensure_account(guardian):
    """ينشئ حساب الوكيل إن لم يكن له حساب. يعيد رسالة خطأ أو None."""
    if guardian.user_id:
        return None
    number = norm_phone(guardian.whatsapp) or norm_phone(guardian.phone)
    if not number:
        return "لا رقم له"
    if not _free_username(number, guardian):
        return f"الرقم {number} مستعمل لحساب آخر"
    pin = _new_pin()
    user = User(username=number, role=User.GUARDIAN, full_name=guardian.name[:150])
    user.set_password(pin)
    user.save()
    guardian.user, guardian.pin, guardian.sent_at = user, pin, None
    guardian.save(update_fields=["user", "pin", "sent_at"])
    return None


def guardian_message(guardian, children, site_url):
    lines = [
        "السلام عليكم ورحمة الله وبركاته،",
        "تحية طيبة من إدارة مدارس المعارف الحرة.",
        "",
        "يسرنا إبلاغكم بأنه تم إنشاء حساب خاص بكم على موقع المدرسة لمتابعة:",
    ]
    for s in children:
        parts = [s.full_name or s.username, str(s.section or s.classe or "")]
        if s.matricule:
            parts.append(f"رقم القيد: {s.matricule}")
        lines.append("• " + " — ".join(p for p in parts if p))
    lines += [
        "",
        "يمكنكم من خلال هذا الحساب الاطلاع في أي وقت على النقاط والغياب والملاحظات العامة الخاصة بهم.",
        "",
        f"🌐 رابط الموقع: {site_url}",
        f"👤 اسم المستخدم: {guardian.user.username if guardian.user_id else ''}",
        f"🔑 الرمز السري: {guardian.pin}",
        "",
        "نرجو الاحتفاظ بهذه البيانات وعدم مشاركتها مع غيركم.",
        "مع خالص التحية والتقدير،",
        SIGNATURE,
    ]
    return "\n".join(lines)


def _wa_url(number, text):
    from urllib.parse import quote
    from .models import wa_link_for
    link = wa_link_for(number)
    return f"{link}?text={quote(text)}" if link else ""


@admin_required
def guardian_accounts(request):
    show = request.GET.get("show") if request.GET.get("show") in ("todo", "sent", "all") else "todo"
    site_url = request.build_absolute_uri("/").rstrip("/")
    rows = []
    q = " ".join(request.GET.get("q", "").split())
    qs = (Guardian.objects.annotate(n=Count("students", filter=Q(students__is_active=True)))
          .filter(n__gt=0).select_related("user").order_by("id"))
    if q:
        qs = qs.filter(Q(students__matricule=q) | Q(students__full_name__icontains=q) | Q(name__icontains=q)
                       | Q(whatsapp__contains=q) | Q(phone__contains=q) | Q(user__username=q)).distinct()
        show = "all"
    counts = {"all": 0, "todo": 0, "sent": 0, "no_account": 0}
    for g in qs:
        counts["all"] += 1
        counts["sent" if g.sent_at else "todo"] += 1
        if not g.user_id:
            counts["no_account"] += 1
        if (show == "todo" and g.sent_at) or (show == "sent" and not g.sent_at):
            continue
        children = _children(g)
        options = []
        for s in children:
            for n in (norm_phone(s.wa_number), norm_phone(s.guardian_phone)):
                if n and n not in options:
                    options.append(n)
        wa_children = {norm_phone(s.wa_number) for s in children if norm_phone(s.wa_number)}
        target = norm_phone(g.whatsapp) or norm_phone(g.phone)
        text = guardian_message(g, children, site_url) if g.user_id and g.pin else ""
        rows.append({
            "g": g, "children": children, "options": options, "target": target,
            "differs": len(wa_children) > 1,
            "mismatch": bool(g.user_id and target and g.user.username != target),
            "text": text, "wa_url": _wa_url(target, text) if text else "",
        })
    return render(request, "quiz/guardians/accounts.html", {
        "rows": rows, "show": show, "counts": counts, "site_url": site_url, "q": q,
    })


@admin_required
@require_POST
def guardian_accounts_create(request):
    made, problems = 0, []
    for g in Guardian.objects.annotate(n=Count("students")).filter(n__gt=0, user__isnull=True):
        err = ensure_account(g)
        if err:
            problems.append(f"{g} ({err})")
        else:
            made += 1
    messages.success(request, f"تم إنشاء {made} حساب.")
    if problems:
        messages.error(request, "لم يُنشأ حساب لـ: " + "، ".join(problems[:20]))
    return redirect("guardian_accounts")


@admin_required
@require_POST
def guardian_account_update(request, pk):
    g = get_object_or_404(Guardian.objects.select_related("user"), pk=pk)
    action = request.POST.get("action")
    if action == "number":
        number = norm_phone(request.POST.get("number"))
        if not number:
            messages.error(request, "رقم غير صحيح.")
        elif not _free_username(number, g):
            messages.error(request, f"الرقم {number} مستعمل لحساب آخر.")
        else:
            g.whatsapp = number
            g.save(update_fields=["whatsapp"])
            if g.user_id and g.user.username != number:
                g.user.username = number
                g.user.save(update_fields=["username"])
                g.sent_at = None
                g.save(update_fields=["sent_at"])
            messages.success(request, f"رقم واتساب {g} هو الآن {number}، وهو اسم المستخدم.")
    elif action == "pin" and g.user_id:
        g.pin = _new_pin()
        g.user.set_password(g.pin)
        g.user.is_active = True
        g.user.save()
        g.sent_at = None
        g.save(update_fields=["pin", "sent_at"])
        messages.success(request, f"رمز سري جديد لـ {g}. أرسله من جديد.")
    elif action == "sent":
        from django.utils import timezone
        g.sent_at = timezone.now()
        g.save(update_fields=["sent_at"])
        if request.headers.get("x-requested-with") == "fetch":
            from django.http import JsonResponse
            return JsonResponse({"ok": True})
    elif action == "unsent":
        g.sent_at = None
        g.save(update_fields=["sent_at"])
    elif action == "create":
        err = ensure_account(g)
        if err:
            messages.error(request, f"لم يُنشأ الحساب: {err}.")
    params = {"show": request.POST.get("show", "todo")}
    if request.POST.get("q"):
        params["q"] = request.POST["q"]
    return redirect(reverse("guardian_accounts") + "?" + urlencode(params) + f"#a{g.pk}")
