"""استيراد وتصدير ملفات Excel (الأسئلة، التلاميذ، النتائج)."""
import re
from decimal import Decimal, InvalidOperation

from django.core.files.base import ContentFile
from django.db import transaction
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

from .models import Choice, Classe, Question, Section, Teacher, TuitionAccount, User, tuition_school_year
from .topics import guess_topic

ARABIC_LETTERS = {"أ": "A", "ا": "A", "ب": "B", "ج": "C", "د": "D", "ه": "E", "هـ": "E", "و": "F"}
QUESTION_HEADERS = ["السؤال", "A", "B", "C", "D", "الإجابة الصحيحة", "النقاط", "المستوى", "صورة", "المحور",
                    "الجواب المكتوب"]
LEVEL_CODES = {"بسيط": "E", "متوسط": "M", "صعب": "H", "E": "E", "M": "M", "H": "H"}
STUDENT_HEADERS = ["اسم المستخدم", "الاسم الكامل", "كلمة المرور", "القسم"]
ROSTER_HEADERS = ["رقم قيد الطالب", "القسم", "اسم الطالب", "رقم هاتف الوكيل", "رقم الواتساب", "رقم هاتف الوكيل2", "Retiré"]
TEACHER_HEADERS = ["اسم الأستاذ", "المادة", "رقم الهاتف"]

HEADER_FILL = PatternFill("solid", fgColor="1F6F5C")
HEADER_FONT = Font(bold=True, color="FFFFFF")


def _clean(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def normalize_letter(value):
    """يحوّل رمز الإجابة (A / أ / 1) إلى حرف لاتيني كبير."""
    v = _clean(value).upper()
    if not v:
        return ""
    if v in ARABIC_LETTERS:
        return ARABIC_LETTERS[v]
    if v.isdigit() and 1 <= int(v) <= len(Question.LETTERS):
        return Question.LETTERS[int(v) - 1]
    return v[:1]


def normalize_letters(value):
    """رمز الإجابة الصحيحة، وقد يكون عدة أجوبة: «A,D» أو «A D» أو «AD» أو «أ، د» أو «1;4» => «AD»."""
    letters = set()
    for token in re.split(r"[\s,;/+،؛]+", _clean(value)):
        if re.fullmatch(r"[A-Za-z]{2,}", token):
            letters.update(token.upper())
        elif token:
            letters.add(normalize_letter(token))
    return "".join(sorted(letters))


def _style_header(ws, widths):
    ws.sheet_view.rightToLeft = True
    for i, cell in enumerate(ws[1]):
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center")
        ws.column_dimensions[cell.column_letter].width = widths[i] if i < len(widths) else 15


def questions_template():
    wb = Workbook()
    ws = wb.active
    ws.title = "الأسئلة"
    ws.append(QUESTION_HEADERS)
    ws.append(["كم يساوي 5 + 7 ؟", "10", "12", "13", "15", "B", 2, "بسيط", "", "العمليات"])
    ws.append(["ما عاصمة موريتانيا؟", "نواذيبو", "روصو", "نواكشوط", "", "C", 1])
    ws.append(["أيّ عدد أوّلي؟", "9", "15", "21", "7", "د", 1])
    ws.append(["Comment s'appelle le gamète mâle ?", "", "", "", "", "", 1, "بسيط", "", "", "spermatozoïde"])
    _style_header(ws, [50, 20, 20, 20, 20, 18, 10, 10, 14, 22, 26])
    notes = wb.create_sheet("طريقة الاستعمال")
    notes.sheet_view.rightToLeft = True
    for line in [
        "كل سطر في ورقة «الأسئلة» = سؤال واحد. لا تغيّر السطر الأول (العناوين).",
        "الأعمدة A و B و C و D هي الخيارات. يمكن ترك خيار فارغاً إذا كان للسؤال خياران أو ثلاثة فقط.",
        "عمود «الإجابة الصحيحة»: اكتب رمز الخيار الصحيح: A أو B أو C أو D (أو أ / ب / ج / د، أو 1 / 2 / 3 / 4).",
        "إذا كان للسؤال أكثر من جواب صحيح اكتب رموزها مفصولة بفاصلة مثل: A,D . يستطيع التلميذ اختيار "
        "أكثر من خيار، وتُقسم نقاط السؤال على الأجوبة الصحيحة: كل جواب صحيح يختاره يأخذ نصيبه، وكل جواب خاطئ ينقص نصيباً.",
        "عمود «النقاط»: عدد نقاط السؤال (إذا تُرك فارغاً تُحسب نقطة واحدة).",
        "عمود «الجواب المكتوب» (اختياري): لسؤال يكتب فيه التلميذ الجواب بنفسه، اترك الخيارات والإجابة الصحيحة فارغة "
        "واكتب الجواب هنا. يمكن وضع أكثر من جواب مقبول مفصولة بـ | مثل: queue | flagelle. "
        "التصحيح تلقائي ولا يهتم بالحروف الكبيرة والحركات وأدوات التعريف (le, la, l', ال).",
        "عمود «المستوى» (اختياري): بسيط أو متوسط أو صعب. عمود «المحور» (اختياري): الدرس الذي يقيسه السؤال. "
        "يُستعملان في تقرير التلميذ؛ إذا تُرك المحور فارغاً يحدده التطبيق تلقائياً.",
        "لإضافة صورة لسؤال: الصق الصورة في سطر السؤال نفسه داخل ملف Excel (عمود «صورة») فتُضاف مع السؤال، "
        "أو بعد الاستيراد افتح السؤال من صفحة الامتحان واضغط «تعديل» ثم ارفع الصورة.",
    ]:
        notes.append([line])
    notes.column_dimensions["A"].width = 110
    return wb


def students_template():
    wb = Workbook()
    ws = wb.active
    ws.title = "التلاميذ"
    ws.append(STUDENT_HEADERS)
    ws.append(["ahmed.1as", "أحمد محمد", "1234", "1AS"])
    ws.append(["fatima.7sn", "فاطمة سيدي", "abcd", "7SN"])
    _style_header(ws, [20, 30, 16, 10])
    return wb


def _norm(text):
    return " ".join(text.split())


def import_questions(exam, file, replace=False):
    """يعيد (عدد الأسئلة المضافة، قائمة الأخطاء). لا يُحفظ شيء إذا وُجد خطأ.

    replace=True: تحلّ أسئلة الملف محل أسئلة الامتحان الحالية (تُؤرشف إن كان تلاميذ قد أجابوا عليها).
    صورة السؤال القديم تُنقل إلى السؤال الجديد الذي له نفس النص."""
    try:
        wb = load_workbook(file, read_only=True, data_only=True)
    except Exception:
        return 0, ["تعذّر قراءة الملف. تأكد أنه ملف Excel بصيغة ‎.xlsx"]
    ws = wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return 0, ["الملف فارغ."]

    errors = []
    parsed = []
    start_order = exam.questions.count()
    for idx, row in enumerate(rows[1:], start=2):
        row = list(row) + [None] * 11
        text = _clean(row[0])
        options = [_clean(v) for v in row[1:5]]
        written = _clean(row[10])[:300]
        if not text and not any(options):
            continue  # سطر فارغ
        correct = normalize_letters(row[5])
        points_raw = _clean(row[6]) or "1"
        choices = [(Question.LETTERS[i], o) for i, o in enumerate(options) if o]
        if not text:
            errors.append(f"السطر {idx}: نص السؤال فارغ.")
            continue
        if written:
            choices, correct = [], ""
        elif len(choices) < 2:
            errors.append(f"السطر {idx}: يجب وضع خيارين على الأقل (أو ملء عمود «الجواب المكتوب»).")
            continue
        elif not correct or any(l not in [c[0] for c in choices] for l in correct):
            errors.append(f"السطر {idx}: رمز الإجابة الصحيحة «{_clean(row[5])}» لا يطابق أي خيار.")
            continue
        try:
            points = Decimal(points_raw.replace(",", "."))
            if points < 0:
                raise InvalidOperation
        except InvalidOperation:
            errors.append(f"السطر {idx}: قيمة النقاط «{points_raw}» غير صحيحة.")
            continue
        level = LEVEL_CODES.get(_clean(row[7]), "")
        topic = _clean(row[9])[:100]
        parsed.append((text, choices, correct, points, level, topic, idx, written))

    if errors:
        return 0, errors
    if not parsed:
        return 0, ["لم يتم العثور على أي سؤال في الملف."]

    embedded = _embedded_images(file)
    with transaction.atomic():
        images = {}
        if replace:
            for old in exam.questions.all():
                if old.image:
                    images.setdefault(_norm(old.text), old.image.name)
            # إذا أجرى تلاميذ الامتحان تُؤرشف الأسئلة القديمة (لا تُحذف) حتى تبقى نتائجهم وتقاريرهم
            if exam.attempts.exists():
                exam.questions.all().update(archived=True)
            else:
                exam.questions.all().delete()
            start_order = 0
        for n, (text, choices, correct, points, level, topic, row, written) in enumerate(parsed, start=1):
            q = Question(
                exam=exam, text=text, correct_answer=correct, written_answer=written,
                points=points, order=start_order + n, level=level,
                topic=topic or guess_topic(exam.subject.name, text, [t for _, t in choices]),
                image=images.get(_norm(text)) or None,
            )
            if row in embedded:
                data, ext = embedded[row]
                q.image.save(f"exam{exam.id}_row{row}.{ext}", ContentFile(data), save=False)
            q.save()
            Choice.objects.bulk_create([Choice(question=q, letter=l, text=t) for l, t in choices])
    return len(parsed), []


def _embedded_images(file):
    """الصور الملصقة داخل ملف Excel: {رقم السطر: (البيانات، الامتداد)}. تُلصق الصورة في سطر سؤالها."""
    try:
        file.seek(0)
        ws = load_workbook(file).worksheets[0]
    except Exception:
        return {}
    found = {}
    for img in getattr(ws, "_images", []):
        try:
            row = img.anchor._from.row + 1
            data = img._data()
        except Exception:
            continue
        ext = (getattr(img, "format", "") or "png").lower().replace("jpeg", "jpg")
        found.setdefault(row, (data, ext))
    return found


def import_students(file):
    """يعيد (عدد المضافين، عدد المحدَّثين، قائمة الأخطاء)."""
    try:
        wb = load_workbook(file, read_only=True, data_only=True)
    except Exception:
        return 0, 0, ["تعذّر قراءة الملف. تأكد أنه ملف Excel بصيغة ‎.xlsx"]
    rows = list(wb.worksheets[0].iter_rows(values_only=True))
    header = " ".join(_norm_header(v) for v in (rows[0] if rows else ()))
    if not any(k in header for k in ("مستخدم", "username", "مرور", "password")):
        # ملف لائحة التلاميذ (رقم القيد، القسم، الاسم، الهواتف): يُستورد بنفس طريقة صفحة الحضور
        file.seek(0)
        return import_roster(file)
    classes = {c.code.upper(): c for c in Classe.objects.all()}
    sections = {s.code.upper(): s for s in Section.objects.all()}
    errors, parsed = [], []
    for idx, row in enumerate(rows[1:], start=2):
        row = list(row) + [None] * 4
        username, full_name, password, code = (_clean(v) for v in row[:4])
        if not any([username, full_name, password, code]):
            continue
        if not username:
            errors.append(f"السطر {idx}: اسم المستخدم فارغ.")
            continue
        key = _section_code(code)
        classe, section = classes.get(key), sections.get(key)
        if section:
            classe = section.classe
        if not classe:
            errors.append(f"السطر {idx}: القسم «{code}» غير موجود. الأقسام المقبولة مثل 1AS أو 1AS1.")
            continue
        parsed.append((username, full_name, password, classe, section))
    if errors:
        return 0, 0, errors

    created = updated = 0
    with transaction.atomic():
        for username, full_name, password, classe, section in parsed:
            user = User.objects.filter(username=username).first()
            if user and not user.is_student:
                errors.append(f"«{username}» حساب موجود لغير تلميذ، تم تجاهله.")
                continue
            if user is None:
                user = User(username=username, role=User.STUDENT)
                created += 1
                if not password:
                    password = username
            else:
                updated += 1
            user.full_name = full_name or user.full_name
            user.classe = classe
            if section:
                user.section = section
            # كلمة مرور جديدة فقط إن تغيّرت، وإلا يخرج التلميذ من حسابه بعد كل استيراد.
            # ولا نمسّ كلمة مرور غيّرها التلميذ بنفسه (يعيدها المشرف من صفحة المستخدم إن نسيها).
            if password and (user.pk is None or (user.must_change_password and not user.check_password(password))):
                user.set_password(password)
                user.must_change_password = True
            user.save()
    return created, updated, errors


def results_workbook(classe, exams, rows):
    """rows: [(student, [score_or_None,...], total)]"""
    wb = Workbook()
    ws = wb.active
    ws.title = classe.code
    ws.append(["التلميذ", "اسم المستخدم"] + [f"{e.subject} - {e.title} (/{e.total_points})" for e in exams])
    for student, scores in rows:
        ws.append([str(student), student.username] + [float(s) if s is not None else "" for s in scores])
    _style_header(ws, [28, 18] + [22] * len(exams))
    return wb


def roster_template():
    wb = Workbook()
    ws = wb.active
    ws.title = "التلاميذ"
    ws.append(ROSTER_HEADERS)
    ws.append(["1001", "1AS1", "أحمد محمد", "22000001", "22000001", ""])
    ws.append(["1002", "7SN2", "فاطمة سيدي", "33000002", "46000002", "44000002"])
    ws.append(["1003", "7SN2", "تلميذ منسحب", "33000003", "", "", 1])
    _style_header(ws, [16, 10, 30, 18, 18, 18, 10])
    return wb


def teachers_template():
    wb = Workbook()
    ws = wb.active
    ws.title = "الأساتذة"
    ws.append(TEACHER_HEADERS)
    ws.append(["محمد الأمين", "الرياضيات", "22123456"])
    ws.append(["Mme Aicha", "الفرنسية", "36123456"])
    _style_header(ws, [30, 22, 18])
    return wb


def teachers_workbook(teachers):
    """لائحة الأساتذة الحالية، بأعمدة نموذج الاستيراد نفسها فيمكن تعديلها وإعادة استيرادها."""
    wb = Workbook()
    ws = wb.active
    ws.title = "الأساتذة"
    ws.append(["#"] + TEACHER_HEADERS)
    for n, t in enumerate(teachers, start=1):
        ws.append([n, t.name, t.subject, t.phone])
        ws.cell(row=n + 1, column=4).number_format = "@"
    _style_header(ws, [6, 30, 22, 18])
    ws.sheet_view.rightToLeft = True
    return wb


def _norm_header(value):
    h = _clean(value).replace(" ", "").replace("_", "").lower()
    for src, dst in (("إ", "ا"), ("أ", "ا"), ("آ", "ا"), ("ـ", "")):
        h = h.replace(src, dst)
    return h


def is_retired(value):
    """عمود Retiré: 1 (أو oui / x / نعم) يعني أن التلميذ انسحب."""
    return _clean(value).lower() in {"1", "oui", "yes", "x", "نعم", "منسحب", "retiré", "retire"}


def _section_code(value):
    return "".join(ch for ch in _clean(value).upper() if ch.isalnum())


def _header_columns(header):
    cols = {}
    for i, h in enumerate(_norm_header(v) for v in header):
        if not h:
            continue
        if "retir" in h or "منسحب" in h or "انسحاب" in h:
            cols.setdefault("retired", i)
        elif "قيد" in h or "matricule" in h or "matr" in h:
            cols.setdefault("matricule", i)
        elif "واتس" in h or "whats" in h:
            cols.setdefault("whatsapp", i)
        elif "هاتف" in h or "tel" in h or "phone" in h:
            cols.setdefault("phone2" if ("2" in h or "٢" in h) else "phone1", i)
        elif "قسم" in h or "فصل" in h or "classe" in h or "section" in h:
            cols.setdefault("section", i)
        elif "اسم" in h or "nom" in h or "name" in h:
            cols.setdefault("name", i)
    return cols


def _sheet_section(title, rows, section_codes):
    """قسم الورقة كلها إن لم يكن في الملف عمود للقسم: من اسم الورقة (مثل 7SN2)
    أو من سطر عنوان في أعلاها (مثل «لائحة تلاميذ القسم 7SN2»)."""
    code = _section_code(title)
    if code in section_codes:
        return code
    for row in rows[:6]:
        for v in row:
            for word in _clean(v).replace(":", " ").replace("-", " ").split():
                if _section_code(word) in section_codes:
                    return _section_code(word)
    return ""


def _roster_columns(rows, section_codes):
    """يحدد سطر العناوين وموضع كل عمود: من العناوين أولاً، ثم من محتوى الأعمدة
    (عمود القسم هو الذي قيمه رموز أقسام مثل 1AS1، ورقم القيد عمود أرقام، والاسم عمود نص).
    العمود الذي يدل عنوانه على القسم لا يُقبل إلا إذا كانت قيمه فعلاً رموز أقسام.
    يعيد (الأعمدة، رقم أول سطر من البيانات)؛ قد لا يوجد عمود للقسم."""
    header_idx, cols = None, {}
    for i, row in enumerate(rows[:6]):
        found = _header_columns(row)
        if len(found) >= 2:
            header_idx, cols = i, found
            break
    body = rows[header_idx + 1:] if header_idx is not None else rows
    sample = [list(r) for r in body[:60] if any(_clean(v) for v in r)]
    width = max((len(r) for r in sample), default=0)

    def column(i):
        return [_clean(r[i]) for r in sample if i < len(r) and _clean(r[i])]

    def share(i, test):
        vals = column(i)
        return sum(1 for v in vals if test(v)) / len(vals) if vals else 0

    is_section = lambda v: _section_code(v) in section_codes
    looks_section = lambda v: bool(re.fullmatch(r"\d[A-Z]{1,3}\d{0,2}", _section_code(v) or ""))
    digits = lambda v: v.replace(" ", "").replace("+", "").isdigit()
    is_name = lambda v: not any(ch.isdigit() for ch in v) and len(v) > 2
    # تحقق من محتوى الأعمدة التي عُرفت بعناوينها
    if "section" in cols and share(cols["section"], looks_section) < 0.5:
        del cols["section"]
    if "matricule" in cols and share(cols["matricule"], digits) < 0.5:
        del cols["matricule"]
    if "name" in cols and share(cols["name"], is_name) < 0.5:
        del cols["name"]

    used = set(cols.values())
    if "section" not in cols:
        best = max((i for i in range(width) if i not in used), key=lambda i: share(i, is_section), default=None)
        if best is not None and share(best, is_section) >= 0.5:
            cols["section"] = best
            used.add(best)
    if "matricule" not in cols:
        for i in range(width):
            if i not in used and share(i, digits) >= 0.8:
                cols["matricule"] = i
                used.add(i)
                break
    if "name" not in cols:
        for i in range(width):
            if i not in used and share(i, is_name) >= 0.8:
                cols["name"] = i
                used.add(i)
                break
    # أعمدة الهواتف غير المعنونة: أعمدة الأرقام الباقية بالترتيب
    for key in ("phone1", "whatsapp", "phone2"):
        if key not in cols:
            for i in range(width):
                if i not in used and column(i) and share(i, digits) >= 0.8:
                    cols[key] = i
                    used.add(i)
                    break
    return cols, (header_idx + 1 if header_idx is not None else 0)


def import_roster(file):
    """لائحة التلاميذ للحضور. التلميذ يُعرف برقم قيده: إن وُجد تُحدَّث بياناته وفصله
    (ويبقى غيابه وملاحظاته ونتائجه)، وإلا يُنشأ له حساب اسم مستخدمه وكلمة مروره رقم القيد.
    لا يُحذف أي تلميذ غير موجود في الملف. تُقرأ كل أوراق الملف؛ إن لم يكن فيها عمود للقسم
    يؤخذ القسم من اسم الورقة أو من عنوانها. يعيد (المضافون، المحدَّثون، الأخطاء)."""
    try:
        wb = load_workbook(file, read_only=True, data_only=True)
    except Exception:
        return 0, 0, ["تعذّر قراءة الملف. تأكد أنه ملف Excel بصيغة ‎.xlsx"]
    sections = {s.code.upper(): s for s in Section.objects.all()}
    codes = set(sections)
    errors, parsed, seen = [], [], set()
    for ws in wb.worksheets:
        rows = list(ws.iter_rows(values_only=True))
        if not any(any(_clean(v) for v in r) for r in rows):
            continue
        where = f"الورقة «{ws.title}» " if len(wb.worksheets) > 1 else ""
        cols, first = _roster_columns(rows, codes)
        sheet_code = "" if "section" in cols else _sheet_section(ws.title, rows, codes)
        if "matricule" not in cols or "name" not in cols:
            errors.append(f"{where}لم أجد عمود رقم القيد أو عمود الاسم. اجعل في أول سطر عناوين مثل: رقم القيد، القسم، اسم التلميذ.")
            continue
        if "section" not in cols and not sheet_code:
            errors.append(f"{where}لم أجد عمود القسم (قيم مثل 1AS1 أو 7SN2). أضف عموداً للقسم، "
                          f"أو سمِّ الورقة باسم القسم مثل 7SN2.")
            continue

        def get(row, key):
            i = cols.get(key)
            return _clean(row[i]) if i is not None and i < len(row) else ""

        for idx, row in enumerate(rows[first:], start=first + 1):
            row = list(row)
            mat, name = get(row, "matricule"), get(row, "name")
            code = _section_code(get(row, "section")) if "section" in cols else sheet_code
            if not mat and not name:
                continue
            if not mat:
                errors.append(f"{where}السطر {idx}: رقم القيد فارغ ({name}).")
                continue
            if mat in seen:
                errors.append(f"{where}السطر {idx}: رقم القيد {mat} مكرر في الملف.")
                continue
            seen.add(mat)
            section = sections.get(code)
            if not section:
                errors.append(f"{where}السطر {idx}: القسم «{get(row, 'section') or code}» غير موجود. الأقسام المقبولة مثل 1AS1 و 7SN2.")
                continue
            retired = is_retired(get(row, "retired")) if "retired" in cols else None
            parsed.append((mat, section, name, get(row, "phone1"), get(row, "whatsapp"), get(row, "phone2"), retired))
    if errors:
        return 0, 0, errors
    if not parsed:
        return 0, 0, ["لم يتم العثور على أي تلميذ في الملف."]

    created = updated = 0
    with transaction.atomic():
        for mat, section, name, p1, wa, p2, retired in parsed:
            user = User.objects.filter(matricule=mat).first() or User.objects.filter(username=mat).first()
            if user and not user.is_student:
                errors.append(f"رقم القيد {mat} مستعمل كاسم مستخدم لحساب غير تلميذ، تم تجاهله.")
                continue
            if user is None:
                user = User(username=mat, role=User.STUDENT, must_change_password=True)
                user.set_password(mat)
                created += 1
            else:
                updated += 1
            user.matricule = mat
            user.section = section
            user.full_name = name or user.full_name
            user.guardian_phone, user.whatsapp, user.guardian_phone2 = p1, wa, p2
            if retired is not None:  # المنسحب لا يظهر في قسمه ولا في الغياب ولا يدخل الموقع
                user.is_active = not retired
                # من سُجّل انسحابه في المحاسبة يبقى موقوفاً حتى يُلغى الانسحاب من صفحة حسابه
                if user.is_active and user.pk and TuitionAccount.objects.filter(
                        student=user, year=tuition_school_year(), withdrawn_on__isnull=False).exists():
                    user.is_active = False
            user.save()
    return created, updated, errors


def import_teachers(file):
    """لائحة الأساتذة للحضور: الأستاذ يُعرف باسمه، فيُحدَّث أو يُضاف ولا يُحذف أحد."""
    try:
        wb = load_workbook(file, read_only=True, data_only=True)
    except Exception:
        return 0, 0, ["تعذّر قراءة الملف. تأكد أنه ملف Excel بصيغة ‎.xlsx"]
    rows = list(wb.worksheets[0].iter_rows(values_only=True))
    created = updated = 0
    errors = []
    # الأعمدة تُعرف من العناوين (اسم الأستاذ، المادة، رقم الهاتف) وإلا فبالترتيب
    cols = {"name": 0, "subject": 1, "phone": 2}
    if rows:
        found = {}
        for i, h in enumerate(_norm_header(v) for v in rows[0]):
            if not h:
                continue
            if any(k in h for k in ("هاتف", "تلفون", "جوال", "واتساب", "tel", "phone", "whatsapp")):
                found.setdefault("phone", i)
            elif any(k in h for k in ("ماده", "مادة", "matiere", "matière", "discipline")):
                found.setdefault("subject", i)
            elif any(k in h for k in ("اسم", "استاذ", "nom", "name")):
                found.setdefault("name", i)
        if "name" in found:
            cols.update(found)
    with transaction.atomic():
        for idx, row in enumerate(rows, start=1):
            row = list(row) + [None] * 10
            name = " ".join(_clean(row[cols["name"]]).split())
            subject = _clean(row[cols["subject"]]) if "subject" in cols else ""
            phone = _clean(row[cols["phone"]]) if "phone" in cols else ""
            if not name or (idx == 1 and ("اسم" in name or "استاذ" in _norm_header(name))):
                continue
            t, new = Teacher.objects.get_or_create(
                name=name[:150], defaults={"subject": subject[:100], "phone": phone[:30]})
            if new:
                created += 1
            else:
                updated += 1
                t.subject = subject[:100] or t.subject
                t.phone = phone[:30] or t.phone
                t.is_active = True
                t.save()
    if not created and not updated:
        errors.append("لم يتم العثور على أي أستاذ في الملف.")
    return created, updated, errors


STUDENT_LIST_HEADERS = ["#", "رقم القيد", "اسم التلميذ", "القسم", "هاتف الوكيل", "الواتساب",
                        "اسم المستخدم", "حصص الغياب", "حصص التأخر"]


def students_list_workbook(students, title):
    wb = Workbook()
    ws = wb.active
    ws.title = title[:31]
    ws.append(STUDENT_LIST_HEADERS)
    for i, s in enumerate(students, start=1):
        ws.append([i, s.matricule or "", s.full_name, str(s.section or s.classe or ""), s.guardian_phone,
                   s.wa_number, s.username, s.n_absent, s.n_late])
    _style_header(ws, [6, 14, 32, 10, 16, 16, 16, 12, 12])
    return wb


def absentees_workbook(students, title, day, session_label):
    wb = Workbook()
    ws = wb.active
    ws.title = title[:31]
    ws.append([f"الغائبون · {title} · {day.isoformat()}"])
    ws.append(["#", "رقم القيد", "اسم التلميذ", "القسم", "هاتف الوكيل", "الواتساب"])
    for i, s in enumerate(students, start=1):
        ws.append([i, s.matricule or "", s.full_name or s.username, str(s.section or ""),
                   s.guardian_phone, s.wa_number])
    ws.sheet_view.rightToLeft = True
    ws["A1"].font = Font(bold=True, size=13)
    for cell in ws[2]:
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center")
    for col, w in zip("ABCDEFG", [6, 14, 32, 10, 16, 16, 16]):
        ws.column_dimensions[col].width = w
    return wb


def roll_sheet_workbook(students, section_code, day_label, session_label):
    """ورقة غياب فارغة للطباعة: يضع الأستاذ علامة في خانة الحالة لكل تلميذ."""
    wb = Workbook()
    ws = wb.active
    ws.title = section_code[:31]
    ws.sheet_view.rightToLeft = True
    thin = Side(style="thin", color="555555")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    ws.append([f"ورقة الغياب · القسم {section_code}"])
    ws.append([f"{day_label} · {session_label}"])
    ws.append(["الأستاذ: ....................................   المادة: ......................   التوقيع: ................"])
    ws.append([])
    ws.append(["#", "رقم القيد", "اسم التلميذ", "حاضر", "غائب", "متأخر", "ملاحظة"])
    for i, st in enumerate(students, start=1):
        ws.append([i, st.matricule or "", st.full_name or st.username, "", "", "", ""])
    for row in ws.iter_rows(min_row=5, max_row=ws.max_row):
        for cell in row:
            cell.border = box
            cell.alignment = Alignment(horizontal="center", vertical="center") if cell.column != 3 else Alignment(vertical="center")
    for cell in ws[5]:
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"].font = Font(bold=True, size=12)
    for r in range(6, ws.max_row + 1):
        ws.row_dimensions[r].height = 22
    for col, w in zip("ABCDEFG", [5, 12, 34, 9, 9, 9, 26]):
        ws.column_dimensions[col].width = w
    ws.print_title_rows = "5:5"
    ws.page_setup.orientation = "portrait"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    return wb
