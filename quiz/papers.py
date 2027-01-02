"""أوراق الامتحانات المصحّحة: المشرف يرفع لائحة النقاط (Excel) وملفات PDF لمادة واختبار،
فتُعرض معاينة تربط كل سطر بتلميذ برقم القيد وتتحقق من الاسم قبل الحفظ.
التلميذ يرى أوراقه ونقاطه فقط ويمكنه تنزيلها، والوكيل يرى أوراق أبنائه."""
import difflib
import json
import re
import shutil
import unicodedata
import uuid
import zipfile
from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.files import File
from django.db.models import Count
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from openpyxl import load_workbook

from .models import (
    GRADE_MAX, GRADE_SUBJECT_NAMES, ExamPaper, Grade, GradeAssessment, Guardian, User, grade_subjects,
)
from .views import admin_required, role_required

student_required = role_required("student")

PAPER_SUBJECTS = ["MATH", "SN", "PC", "AR", "FR", "EN", "IS", "HG", "PHILO", "CIV", "TI"]

# ---------------------------------------------------------------- مقارنة الأسماء (عربي/فرنسي)

_AR = {
    "ب": "b", "ت": "t", "ث": "s", "ج": "j", "ح": "h", "خ": "k", "د": "d", "ذ": "z", "ر": "r", "ز": "z",
    "س": "s", "ش": "c", "ص": "s", "ض": "d", "ط": "t", "ظ": "z", "غ": "g", "ف": "f", "ق": "g", "ك": "k",
    "ل": "l", "م": "m", "ن": "n", "ه": "h", "ة": "", "ي": "", "ى": "", "و": "", "ا": "", "أ": "", "إ": "",
    "آ": "", "ء": "", "ئ": "", "ؤ": "", "ع": "", "ـ": "",
}
_LAT = [("sh", "c"), ("ch", "c"), ("kh", "k"), ("gh", "g"), ("th", "t"), ("dh", "d"), ("dj", "j"),
        ("q", "g"), ("x", "ks"), ("c", "k"), ("v", "f"), ("p", "b"), ("e", ""), ("a", ""), ("i", ""),
        ("o", ""), ("u", ""), ("y", ""), ("w", "")]
_SKIP = {"el", "al", "ould", "ben", "mint", "ebnou", "abd"}
_ARABIC = re.compile(r"[\u0600-\u06ff]")


def _skeleton(token):
    """هيكل الحروف الساكنة لكلمة عربية أو لاتينية، لمقارنة «محمد» مع «Mohamed»."""
    if _ARABIC.search(token):
        if token.startswith("ال") and len(token) > 3:
            token = token[2:]
        out = "".join(_AR.get(ch, "") for ch in token)
    else:
        token = unicodedata.normalize("NFKD", token.lower())
        token = "".join(ch for ch in token if ch.isalpha() and ord(ch) < 128)
        if token.startswith("el") and len(token) > 4:
            token = token[2:]
        # «ch» في الفرنسية شين، أما «c» وحدها فكاف
        for a, b in _LAT[:7]:
            token = token.replace(a, b.upper())
        for a, b in _LAT[7:]:
            token = token.replace(a, b)
        out = token.lower()
    return re.sub(r"(.)\1+", r"\1", out)


def _tokens(name):
    words = re.findall(r"[\w\u0600-\u06ff]+", name or "")
    words = [w for w in words if w.lower() not in _SKIP and not w.isdigit()]
    # «عبد الله» كلمة واحدة
    joined, skip = [], False
    for i, w in enumerate(words):
        if skip:
            skip = False
            continue
        if w in ("عبد", "ولد", "بن") and i + 1 < len(words):
            joined.append(w + words[i + 1] if w == "عبد" else words[i + 1])
            skip = True
        else:
            joined.append(w)
    return [s for s in (_skeleton(w) for w in joined) if s]


def name_similarity(a, b):
    """من 0 إلى 1: متوسط أفضل تطابق لكلمات الاسم الأقصر مع كلمات الآخر."""
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    if len(ta) > len(tb):
        ta, tb = tb, ta
    best = [max(difflib.SequenceMatcher(None, x, y).ratio() for y in tb) for x in ta]
    return sum(best) / len(best)


OK, CHECK = 0.75, 0.5

# ---------------------------------------------------------------- قراءة الملفات

_MAT_HEADERS = ("رقم القيد", "matricule", "mat")
_NAME_HEADERS = ("الاسم", "اسم التلميذ", "nom", "nom et prénom", "name")
_SCORE_HEADERS = ("النقطة", "note", "note /20", "total", "total /20", "note globale /20")
_NOTE_HEADERS = ("ملاحظة", "الملاحظة", "remarque", "appréciation", "conseil")
_FILE_HEADERS = ("الملف", "fichier", "fichier pdf", "file")


def _norm_header(v):
    return " ".join(str(v or "").strip().lower().split())


def _clean_mat(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def read_marks(fileobj):
    """سطور Excel: [{row, matricule, name, score, note, file}]. أول سطر فيه «رقم القيد» هو العناوين."""
    wb = load_workbook(fileobj, data_only=True, read_only=True)
    ws = wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    head_i, cols = None, {}
    for i, r in enumerate(rows[:15]):
        heads = [_norm_header(v) for v in r]
        if any(h in _MAT_HEADERS for h in heads):
            head_i = i
            for j, h in enumerate(heads):
                for key, names in (("matricule", _MAT_HEADERS), ("name", _NAME_HEADERS), ("score", _SCORE_HEADERS),
                                   ("note", _NOTE_HEADERS), ("file", _FILE_HEADERS)):
                    if h in names and key not in cols:
                        cols[key] = j
            break
    if head_i is None:
        raise ValueError("لم أجد عمود «رقم القيد» في أول سطور الملف.")
    out = []
    for i, r in enumerate(rows[head_i + 1:], start=head_i + 2):
        get = lambda k: r[cols[k]] if k in cols and cols[k] < len(r) else None  # noqa: E731
        mat, name = _clean_mat(get("matricule")), str(get("name") or "").strip()
        if not mat and not name:
            continue
        raw = get("score")
        score, err = None, ""
        if raw not in (None, ""):
            try:
                score = Decimal(str(raw).replace(",", ".").strip())
                if not 0 <= score <= GRADE_MAX:
                    err, score = f"النقطة {raw} خارج 0–{GRADE_MAX}", None
            except InvalidOperation:
                err = f"نقطة غير مفهومة: {raw}"
        out.append({"row": i, "matricule": mat, "name": name, "score": str(score) if score is not None else "",
                    "note": " ".join(str(get("note") or "").split())[:255], "file": str(get("file") or "").strip(),
                    "error": err})
    return out


_FILE_MAT = re.compile(r"^\s*(\d{3,6})\b")


def file_identity(filename):
    """«9101 - Salem Baba.pdf» ← (9101، Salem Baba). بدون رقم في أوله: أول رقم من 3–6 أرقام."""
    stem = Path(filename).stem
    m = _FILE_MAT.match(stem) or re.search(r"(?<!\d)(\d{3,6})(?!\d)", stem)
    mat = m.group(1) if m else ""
    name = re.sub(r"[\d_\-–—]+", " ", stem)
    name = re.sub(r"\b(MA|SN|copie|annot\w*|corrig\w*)\b", " ", name, flags=re.I)
    return mat, " ".join(name.split())


def _staging(token):
    if not re.fullmatch(r"[0-9a-f]{32}", token or ""):
        raise Http404
    return Path(settings.PRIVATE_MEDIA_ROOT) / "_staging" / token


def _clean_staging(max_age=86400):
    """يحذف معاينات قديمة لم تُحفظ."""
    import time
    root = Path(settings.PRIVATE_MEDIA_ROOT) / "_staging"
    for d in root.glob("*") if root.exists() else []:
        if d.is_dir() and time.time() - d.stat().st_mtime > max_age:
            shutil.rmtree(d, ignore_errors=True)


def _save_pdfs(request, folder):
    """يحفظ ملفات PDF المرفوعة (أو داخل ZIP) في مجلد المعاينة ويعيد أسماءها."""
    names = []
    folder.mkdir(parents=True, exist_ok=True)

    def put(name, data):
        base = Path(name).name
        if base.lower().endswith(".xlsx") and not base.startswith((".", "~")):
            (folder / "_marks.xlsx").write_bytes(data)
            return
        if not base.lower().endswith(".pdf") or base.startswith("."):
            return
        target, n = folder / base, 1
        while target.exists():
            target = folder / f"{Path(base).stem}~{n}.pdf"
            n += 1
        target.write_bytes(data)
        names.append(target.name)

    for f in request.FILES.getlist("pdfs"):
        if f.name.lower().endswith(".zip"):
            with zipfile.ZipFile(f) as z:
                for info in z.infolist():
                    if not info.is_dir():
                        put(info.filename.encode("cp437").decode("utf-8", "ignore")
                            if not info.flag_bits & 0x800 else info.filename, z.read(info))
        else:
            put(f.name, f.read())
    return names


# ---------------------------------------------------------------- المعاينة والحفظ

def _student_label(st):
    return {"id": st.pk, "name": st.full_name or st.username, "matricule": st.matricule or "",
            "section": st.section.code if st.section else (st.classe.code if st.classe else "")}


def build_plan(assessment, subject, marks, pdfs):
    students = list(User.objects.filter(role=User.STUDENT, is_active=True).select_related("section", "classe"))
    by_mat = {s.matricule: s for s in students if s.matricule}
    level_students = [s for s in students if s.classe and subject in dict(grade_subjects(s.classe.code))]
    existing = {g.student_id: g for g in Grade.objects.filter(assessment=assessment, subject=subject)}
    have_paper = set(ExamPaper.objects.filter(assessment=assessment, subject=subject).values_list("student_id", flat=True))

    rows, used_files = [], set()
    pdf_by_name = {p.lower(): p for p in pdfs}
    pdf_by_mat = {}
    for p in pdfs:
        mat, _ = file_identity(p)
        if mat:
            pdf_by_mat.setdefault(mat, []).append(p)
    for m in marks:
        f = ""
        if m["file"]:
            f = pdf_by_name.get(Path(m["file"]).name.lower(), "")
        elif m["matricule"] and len(pdf_by_mat.get(m["matricule"], [])) == 1:
            f = pdf_by_mat[m["matricule"]][0]
        if f in used_files:
            f = ""
        if f:
            used_files.add(f)
        rows.append(dict(m, pdf=f, source=f"سطر {m['row']}"))
    for p in pdfs:
        if p not in used_files:
            mat, name = file_identity(p)
            rows.append({"row": 0, "matricule": mat, "name": name, "score": "", "note": "", "file": p, "pdf": p,
                         "error": "", "source": "ملف بلا سطر في Excel"})

    mats = [r["matricule"] for r in rows if r["matricule"]]
    for i, r in enumerate(rows):
        r["key"] = i
        problems = []
        st = by_mat.get(r["matricule"]) if r["matricule"] else None
        sim = name_similarity(r["name"], st.full_name or st.username) if st else 0.0
        if r["matricule"] and mats.count(r["matricule"]) > 1:
            problems.append("رقم القيد مكرر في الملف")
        if not r["matricule"]:
            problems.append("بلا رقم قيد")
        elif not st:
            problems.append("رقم القيد غير موجود في الموقع")
        elif r["name"] and sim < CHECK:
            problems.append("الاسم لا يطابق صاحب رقم القيد")
        elif r["name"] and sim < OK:
            problems.append("الاسم قريب فقط: تأكد")
        if st and not (st.classe and subject in dict(grade_subjects(st.classe.code))):
            problems.append("المادة ليست من مواد قسم التلميذ")
        # اقتراح تلميذ بالاسم إذا كان الرقم مفقودا أو لا يطابق
        suggestion = None
        if r["name"] and (not st or sim < CHECK):
            best = max(level_students, key=lambda s: name_similarity(r["name"], s.full_name or ""), default=None)
            if best and name_similarity(r["name"], best.full_name or "") >= OK and best != st:
                suggestion = _student_label(best)
        old = existing.get(st.pk) if st else None
        if r["error"]:
            problems.append(r["error"])
        if old and old.score is not None and r["score"] and Decimal(r["score"]) != old.score:
            problems.append(f"نقطة مسجلة من قبل: {old.score.normalize()}")
        if st and st.pk in have_paper and r["pdf"]:
            problems.append("له ورقة من قبل (ستُستبدل)")
        r.update({
            "student": _student_label(st) if st else None, "similarity": round(sim * 100),
            "suggestion": suggestion, "problems": problems,
            "checked": bool(st) and not problems or (bool(st) and problems == ["له ورقة من قبل (ستُستبدل)"]),
            "status": "ok" if st and not problems else ("warn" if st else "bad"),
        })
    rows.sort(key=lambda r: ({"bad": 0, "warn": 1, "ok": 2}[r["status"]], r["student"]["section"] if r["student"] else "",
                             r["name"]))
    return rows


@admin_required
def papers_import(request):
    assessments = GradeAssessment.objects.all()
    if request.method == "POST" and request.POST.get("step") == "apply":
        return _apply(request)
    if request.method == "POST":
        assessment = get_object_or_404(GradeAssessment, pk=request.POST.get("assessment") or 0)
        subject = request.POST.get("subject", "")
        if subject not in GRADE_SUBJECT_NAMES:
            messages.error(request, "اختر المادة.")
            return redirect("papers_import")
        _clean_staging()
        token = uuid.uuid4().hex
        folder = _staging(token)
        marks = []
        try:
            pdfs = _save_pdfs(request, folder)
            if request.FILES.get("marks"):
                marks = read_marks(request.FILES["marks"])
            elif (folder / "_marks.xlsx").exists():  # لائحة النقاط داخل ملف ZIP
                with open(folder / "_marks.xlsx", "rb") as fh:
                    marks = read_marks(fh)
        except (ValueError, zipfile.BadZipFile, OSError) as exc:
            shutil.rmtree(folder, ignore_errors=True)
            messages.error(request, f"تعذّرت قراءة الملفات: {exc}")
            return redirect("papers_import")
        if not marks and not pdfs:
            shutil.rmtree(folder, ignore_errors=True)
            messages.error(request, "لم تُرفع لائحة نقاط ولا ملفات PDF.")
            return redirect("papers_import")
        rows = build_plan(assessment, subject, marks, pdfs)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "plan.json").write_text(json.dumps({
            "assessment": assessment.pk, "subject": subject, "rows": rows}, ensure_ascii=False), encoding="utf-8")
        return render(request, "quiz/grades/papers_preview.html", {
            "token": token, "assessment": assessment, "subject": subject,
            "subject_name": GRADE_SUBJECT_NAMES[subject], "rows": rows,
            "n_ok": sum(r["status"] == "ok" for r in rows), "n_warn": sum(r["status"] == "warn" for r in rows),
            "n_bad": sum(r["status"] == "bad" for r in rows), "n_pdf": sum(bool(r["pdf"]) for r in rows),
        })
    return render(request, "quiz/grades/papers_import.html", {
        "assessments": assessments, "subjects": [(c, GRADE_SUBJECT_NAMES[c]) for c in PAPER_SUBJECTS],
        "default": assessments.filter(name="امتحان الفصل الأول").first(),
        "recent": (ExamPaper.objects.values("assessment__name", "subject").order_by("assessment__order", "subject")
                   .annotate(n=Count("id"))),
    })


def _apply(request):
    folder = _staging(request.POST.get("token"))
    try:
        plan = json.loads((folder / "plan.json").read_text(encoding="utf-8"))
    except OSError:
        messages.error(request, "انتهت صلاحية المعاينة. ارفع الملفات من جديد.")
        return redirect("papers_import")
    assessment = get_object_or_404(GradeAssessment, pk=plan["assessment"])
    subject = plan["subject"]
    chosen = set(request.POST.getlist("row"))
    saved_grades = saved_papers = 0
    skipped = []
    taken = set()
    for r in plan["rows"]:
        if str(r["key"]) not in chosen:
            continue
        mat = (request.POST.get(f"mat_{r['key']}") or r["matricule"] or "").strip()
        st = User.objects.filter(role=User.STUDENT, is_active=True, matricule=mat).select_related("section").first()
        if not st or st.pk in taken:
            skipped.append(r["name"] or r["pdf"] or mat)
            continue
        taken.add(st.pk)
        if r["score"] or r["note"]:
            grade = Grade.objects.filter(assessment=assessment, subject=subject, student=st).first()
            Grade.objects.update_or_create(
                assessment=assessment, subject=subject, student=st,
                defaults={"score": Decimal(r["score"]) if r["score"] else (grade.score if grade else None),
                          "note": r["note"] or (grade.note if grade else ""),
                          "section": st.section, "updated_by": request.user})
            saved_grades += 1
        if r["pdf"]:
            src = folder / r["pdf"]
            if not src.exists():
                skipped.append(r["pdf"])
                continue
            old = ExamPaper.objects.filter(assessment=assessment, subject=subject, student=st).first()
            if old:
                old.file.delete(save=False)
                old.delete()
            with open(src, "rb") as fh:
                paper = ExamPaper(assessment=assessment, subject=subject, student=st, original_name=r["pdf"][:255],
                                  size=src.stat().st_size, uploaded_by=request.user)
                paper.file.save("x.pdf", File(fh), save=True)
            saved_papers += 1
    shutil.rmtree(folder, ignore_errors=True)
    msg = (f"تم: {saved_grades} نقطة و{saved_papers} ورقة في {GRADE_SUBJECT_NAMES[subject]} · {assessment}.")
    if skipped:
        msg += f" لم يُحفظ {len(skipped)}: " + "، ".join(skipped[:15])
        messages.warning(request, msg)
    else:
        messages.success(request, msg)
    return redirect("papers_import")


# ---------------------------------------------------------------- عرض الأوراق

def can_see(user, student):
    if not user.is_authenticated:
        return False
    if user.pk == student.pk or user.is_admin_role:
        return True
    if user.is_guardian:
        g = Guardian.objects.filter(user=user).first()
        return bool(g) and student.guardian_id == g.pk
    if user.is_supervisor or user.is_teacher:
        return bool(student.section_id) and user.grade_sections().filter(pk=student.section_id).exists()
    return False


@login_required
def paper_file(request, pk):
    paper = get_object_or_404(ExamPaper.objects.select_related("student", "assessment"), pk=pk)
    if not can_see(request.user, paper.student):
        raise PermissionDenied
    try:
        fh = paper.file.open("rb")
    except (OSError, ValueError):
        raise Http404
    st = paper.student
    name = f"{st.matricule or st.pk}_{paper.subject}_{paper.assessment_id}.pdf"
    return FileResponse(fh, content_type="application/pdf", as_attachment=bool(request.GET.get("download")),
                        filename=name)


def _fmt(value):
    from .grades import _fmt as fmt
    return fmt(value)


def student_papers(student):
    """[{assessment, rows:[{subject_name, score, note, paper}]}]: الاختبارات التي فيها ورقة للتلميذ."""
    papers = list(ExamPaper.objects.filter(student=student).select_related("assessment"))
    ids = {p.assessment_id for p in papers}
    grades = {(g.assessment_id, g.subject): g for g in Grade.objects.filter(student=student, assessment_id__in=ids)}
    names = dict(grade_subjects(student.classe.code)) if student.classe else {}
    out = []
    for a in GradeAssessment.objects.filter(pk__in=ids):
        by_subj = {p.subject: p for p in papers if p.assessment_id == a.pk}
        codes = [c for c in names if c in by_subj or (a.pk, c) in grades]
        codes += [c for c in by_subj if c not in codes]
        rows = []
        for c in codes:
            g = grades.get((a.pk, c))
            rows.append({"subject_name": GRADE_SUBJECT_NAMES.get(c, c), "score": _fmt(g.score) if g and g.score is not None else None,
                         "note": g.note if g else "", "paper": by_subj.get(c)})
        out.append({"assessment": a, "rows": rows})
    return out


@student_required
def my_papers(request):
    return render(request, "quiz/grades/my_papers.html", {
        "student": request.user, "blocks": student_papers(request.user), "max": GRADE_MAX})
