import datetime
import io
import json
from decimal import Decimal

from django.test import TestCase, override_settings
from django.urls import reverse

from . import excel
from .models import Answer, Attempt, Choice, Classe, Exam, Question, Subject, User


class QuizFlowTests(TestCase):
    def setUp(self):
        self.c1 = Classe.objects.get(code="1AS")
        self.c7 = Classe.objects.get(code="7SN")
        self.math = Subject.objects.get(name="الرياضيات")
        self.physique = Subject.objects.get(name="الفيزياء والكيمياء")
        self.teacher = User.objects.create_user("prof", password="x", role=User.TEACHER)
        self.teacher.teaching_classes.set([self.c1, self.c7])
        self.teacher.teaching_subjects.set([self.math, self.physique])
        self.other_teacher = User.objects.create_user("prof2", password="x", role=User.TEACHER)
        self.s1 = User.objects.create_user("s1", password="x", role=User.STUDENT, classe=self.c1)
        self.s7 = User.objects.create_user("s7", password="x", role=User.STUDENT, classe=self.c7)
        self.exam = Exam.objects.create(
            title="T", classe=self.c1, subject=self.math, teacher=self.teacher, is_published=True,
        )
        for i, (correct, pts) in enumerate([("B", 2), ("A", 3)]):
            q = Question.objects.create(exam=self.exam, text=f"q{i}", correct_answer=correct, points=pts)
            for l in "ABC":
                Choice.objects.create(question=q, letter=l, text=l)

    def test_seeded_classes_and_subjects(self):
        self.assertEqual(Classe.objects.count(), 11)
        self.assertFalse(self.physique.classes.filter(code="1AS").exists())
        self.assertTrue(self.physique.classes.filter(code="7SN").exists())
        self.assertTrue(Subject.objects.get(name="العربية").classes.filter(code="4AS").exists())

    def test_student_only_sees_own_class(self):
        self.client.login(username="s7", password="x")
        r = self.client.get(reverse("student_dashboard"))
        self.assertNotContains(r, "ابدأ الامتحان")
        r = self.client.get(reverse("exam_intro", args=[self.exam.id]))
        self.assertEqual(r.status_code, 403)
        r = self.client.get(reverse("teacher_dashboard"))
        self.assertEqual(r.status_code, 403)

    def test_full_attempt_and_grading(self):
        self.client.login(username="s1", password="x")
        self.client.post(reverse("exam_intro", args=[self.exam.id]))
        q1, q2 = self.exam.questions.all()
        r = self.client.post(
            reverse("save_answer", args=[self.exam.id]),
            data=json.dumps({"question": q1.id, "selected": "B"}), content_type="application/json",
        )
        self.assertTrue(r.json()["ok"])
        # أثناء الامتحان: أي صفحة أخرى تعيده للامتحان
        r = self.client.get(reverse("student_dashboard"))
        self.assertRedirects(r, reverse("take_exam", args=[self.exam.id]))
        self.client.post(reverse("submit_exam", args=[self.exam.id]), {f"q_{q2.id}": "C"})
        a = Attempt.objects.get(student=self.s1)
        self.assertEqual(a.status, Attempt.SUBMITTED)
        self.assertEqual(a.score, 2)
        self.assertEqual(a.total, 5)
        # لا يمكن إعادة الامتحان
        r = self.client.get(reverse("exam_intro", args=[self.exam.id]))
        self.assertRedirects(r, reverse("attempt_result", args=[self.exam.id]))

    def test_max_attempts_keeps_last_result(self):
        self.exam.max_attempts = 2
        self.exam.save()
        q1, q2 = self.exam.questions.all()
        retake = reverse("attempt_retake", args=[self.exam.id])
        self.client.login(username="s1", password="x")
        self.client.post(reverse("exam_intro", args=[self.exam.id]))
        self.client.post(reverse("submit_exam", args=[self.exam.id]), {f"q_{q1.id}": "B", f"q_{q2.id}": "A"})
        a = Attempt.objects.get(student=self.s1)
        self.assertEqual((a.number, a.score), (1, 5))
        self.assertContains(self.client.get(reverse("attempt_result", args=[self.exam.id])), "المحاولة 2 من 2")
        self.assertRedirects(self.client.post(retake), reverse("take_exam", args=[self.exam.id]))
        a.refresh_from_db()
        self.assertEqual((a.number, a.status, a.answers.count()), (2, Attempt.IN_PROGRESS, 0))
        self.client.post(reverse("submit_exam", args=[self.exam.id]), {f"q_{q1.id}": "B", f"q_{q2.id}": "C"})
        a.refresh_from_db()
        # تُحفظ نتيجة آخر محاولة، حتى لو كانت أقل
        self.assertEqual((a.status, a.score), (Attempt.SUBMITTED, 2))
        self.assertEqual(Attempt.objects.filter(student=self.s1).count(), 1)
        # لا محاولة ثالثة
        self.assertNotContains(self.client.get(reverse("attempt_result", args=[self.exam.id])), "إعادة الامتحان")
        self.assertRedirects(self.client.post(retake), reverse("attempt_result", args=[self.exam.id]))
        a.refresh_from_db()
        self.assertEqual((a.number, a.status), (2, Attempt.SUBMITTED))

    def test_single_attempt_has_no_retake(self):
        self.client.login(username="s1", password="x")
        self.client.post(reverse("exam_intro", args=[self.exam.id]))
        self.client.post(reverse("submit_exam", args=[self.exam.id]))
        self.assertNotContains(self.client.get(reverse("attempt_result", args=[self.exam.id])), "إعادة الامتحان")
        self.client.post(reverse("attempt_retake", args=[self.exam.id]))
        self.assertEqual(Attempt.objects.get(student=self.s1).status, Attempt.SUBMITTED)

    @override_settings(EXAM_MAX_VIOLATIONS=2)
    def test_violations_auto_submit(self):
        self.client.login(username="s1", password="x")
        self.client.post(reverse("exam_intro", args=[self.exam.id]))
        url = reverse("report_violation", args=[self.exam.id])
        self.assertFalse(self.client.post(url).json()["submitted"])
        self.assertTrue(self.client.post(url).json()["submitted"])
        a = Attempt.objects.get(student=self.s1)
        self.assertTrue(a.auto_submitted)

    def test_teacher_cannot_manage_other_exam(self):
        self.client.login(username="prof2", password="x")
        self.assertEqual(self.client.get(reverse("exam_detail", args=[self.exam.id])).status_code, 403)

    def test_exam_subject_must_match_class(self):
        self.client.login(username="prof", password="x")
        r = self.client.post(reverse("exam_create"), {
            "title": "x", "classe": self.c1.id, "subject": self.physique.id, "duration_minutes": 10,
        })
        self.assertContains(r, "لا تُدرَّس")
        self.assertEqual(Exam.objects.count(), 1)

    def test_excel_import_questions(self):
        buf = io.BytesIO()
        excel.questions_template().save(buf)
        buf.seek(0)
        count, errors = excel.import_questions(self.exam, buf)
        self.assertEqual(errors, [])
        self.assertEqual(count, 4)
        q3, last = list(self.exam.questions.all())[-2:]
        self.assertEqual(q3.correct_answer, "D")  # «د» تحولت إلى D
        self.assertTrue(last.is_written)
        self.assertEqual(last.choices.count(), 0)

    def _template_file(self):
        buf = io.BytesIO()
        excel.questions_template().save(buf)
        buf.seek(0)
        buf.name = "q.xlsx"
        return buf

    def test_excel_import_replace_keeps_matching_images(self):
        old = self.exam.questions.first()
        old.text = "كم يساوي 5 + 7 ؟"
        old.image = "questions/fig.png"
        old.save()
        count, errors = excel.import_questions(self.exam, self._template_file(), replace=True)
        self.assertEqual((count, errors), (4, []))
        self.assertEqual(self.exam.questions.count(), 4)  # الأسئلة القديمة حُذفت
        q = self.exam.questions.get(text="كم يساوي 5 + 7 ؟")
        self.assertEqual(q.image.name, "questions/fig.png")
        # استيراد نفس الملف مرة ثانية لا يكرر الأسئلة
        excel.import_questions(self.exam, self._template_file(), replace=True)
        self.assertEqual(self.exam.questions.count(), 4)

    def test_import_view_replace_keeps_past_results(self):
        qs = list(self.exam.questions.all())
        a = Attempt.objects.create(exam=self.exam, student=self.s1, question_order=[q.id for q in qs])
        Answer.objects.create(attempt=a, question=qs[0], selected=qs[0].correct_answer)
        a.submit()
        old_score, old_total = a.score, a.total
        self.assertGreater(old_score, 0)
        self.client.login(username="prof", password="x")
        url = reverse("exam_import", args=[self.exam.id])
        with self.settings(BASE_DIR=self._tmp()):
            self.client.post(url, {"file": self._template_file(), "replace": "1"})
        self.assertEqual(self.exam.questions.count(), 4)  # الأسئلة القديمة لا تظهر في الامتحان
        a.refresh_from_db()
        self.assertEqual((a.score, a.total), (old_score, old_total))  # النتيجة محفوظة
        self.assertEqual(a.answers.count(), 1)
        self.assertEqual({q.id for q in a.graded_questions()}, {q.id for q in qs})
        r = self.client.get(reverse("attempt_report", args=[a.id]))
        self.assertEqual(r.status_code, 200)
        # بدون الاستبدال تُضاف الأسئلة
        self.client.post(url, {"file": self._template_file()})
        self.assertEqual(self.exam.questions.count(), 8)

    def test_excel_import_rejects_bad_answer(self):
        from openpyxl import Workbook
        wb = Workbook()
        wb.active.append(excel.QUESTION_HEADERS)
        wb.active.append(["س", "1", "2", "", "", "C", 1])
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        count, errors = excel.import_questions(self.exam, buf)
        self.assertEqual(count, 0)
        self.assertTrue(errors)

    def test_excel_import_students(self):
        buf = io.BytesIO()
        excel.students_template().save(buf)
        buf.seek(0)
        created, updated, errors = excel.import_students(buf)
        self.assertEqual((created, updated, errors), (2, 0, []))
        u = User.objects.get(username="fatima.7sn")
        self.assertEqual(u.classe.code, "7SN")
        self.assertTrue(u.check_password("abcd"))

    def test_class_results_and_export(self):
        Attempt.objects.create(exam=self.exam, student=self.s1, status=Attempt.SUBMITTED, score=4, total=5)
        self.client.login(username="prof", password="x")
        r = self.client.get(reverse("class_results"), {"classe": self.c1.id})
        self.assertContains(r, "s1")
        r = self.client.get(reverse("class_results"), {"classe": self.c1.id, "export": "xlsx"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("spreadsheetml", r["Content-Type"])

    def test_teacher_adds_question_with_image(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (10, 10), "red").save(buf, "PNG")
        img = SimpleUploadedFile("fig.png", buf.getvalue(), content_type="image/png")
        self.client.login(username="prof", password="x")
        with self.settings(MEDIA_ROOT=self._tmp()):
            r = self.client.post(reverse("question_add", args=[self.exam.id]), {
                "text": "مع صورة", "image": img, "points": "1.5", "correct_answer": "C",
                "choice_A": "a", "choice_B": "b", "choice_C": "c", "choice_D": "",
            })
            self.assertEqual(r.status_code, 302)
            q = self.exam.questions.get(text="مع صورة")
            self.assertTrue(q.image.name.startswith("questions/"))
            self.assertEqual(q.choices.count(), 3)

    def _tmp(self):
        import tempfile
        d = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, d, True)
        return d


class AttemptReportTests(TestCase):
    """تقرير التلميذ: المستوى، مؤشرات العشوائية، المحاور."""

    def setUp(self):
        from datetime import timedelta
        from django.utils import timezone
        from .models import Answer, Attempt, Choice, Classe, Exam, Question, Subject, User
        self.tz, self.td = timezone, timedelta
        self.Answer, self.Attempt = Answer, Attempt
        classe = Classe.objects.get(code="4AS")
        subject = Subject.objects.get(name="الرياضيات")
        self.teacher = User.objects.create_user("t_rep", password="x", role=User.TEACHER)
        self.teacher.teaching_classes.add(classe)
        self.teacher.teaching_subjects.add(subject)
        self.exam = Exam.objects.create(title="امتحان القبول في مدارس المعارف الحرة - الرياضيات", classe=classe,
                                        subject=subject, teacher=self.teacher, is_published=True)
        self.qs = []
        for i in range(40):
            lvl = "E" if i < 18 else ("M" if i < 36 else "H")
            text = f"Calcule : {i} + 3/4 =" if i % 2 else f"Le triangle ABC numéro {i} est :"
            q = Question.objects.create(exam=self.exam, text=text, correct_answer="ABCD"[i % 4],
                                        points={"E": 1, "M": 2, "H": 3}[lvl], level=lvl, order=i)
            Choice.objects.bulk_create([Choice(question=q, letter=l, text=f"{l}{i}") for l in "ABCD"])
            self.qs.append(q)

    def _attempt(self, username, pick, seconds=60):
        from .models import User
        s = User.objects.create_user(username, password="x", role=User.STUDENT, classe=self.exam.classe)
        start = self.tz.now() - self.td(minutes=90)
        a = self.Attempt.objects.create(exam=self.exam, student=s, question_order=[q.id for q in self.qs])
        self.Attempt.objects.filter(pk=a.pk).update(started_at=start)
        a.refresh_from_db()
        for i, q in enumerate(self.qs):
            self.Answer.objects.create(attempt=a, question=q, selected=pick(i, q),
                                       answered_at=start + self.td(seconds=seconds * (i + 1)))
        a.submit()
        return a

    def test_good_student(self):
        from .analysis import analyze
        a = self._attempt("good", lambda i, q: q.correct_answer if i not in (20, 30, 38) else "A")
        r = analyze(a)
        self.assertIn(r["grade"], ("جيد جدًا", "جيد"))
        self.assertEqual(r["verdict_css"], "ok")
        self.assertTrue(r["by_topic"])

    def test_random_student(self):
        from .analysis import analyze
        a = self._attempt("rnd", lambda i, q: "A", seconds=3)
        r = analyze(a)
        self.assertEqual(r["verdict_css"], "ko")
        self.assertTrue(any("الحرف A" in x for x in r["indicators"]))
        self.assertTrue(any("بسرعة" in x for x in r["indicators"]))

    def test_report_page(self):
        a = self._attempt("pg", lambda i, q: q.correct_answer if i % 3 else "B")
        self.client.login(username="t_rep", password="x")
        res = self.client.get(f"/teacher/attempts/{a.id}/report/")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "التوصيات")
        res = self.client.get(f"/teacher/exams/{self.exam.id}/results/")
        self.assertContains(res, "تقرير")
        res = self.client.get(f"/teacher/attempts/{a.id}/report/?lang=fr")
        self.assertContains(res, "Recommandations")
        self.assertContains(res, 'dir="ltr"')
        self.assertContains(res, "Imprimer en français")

    def test_french_report_texts(self):
        from .analysis import analyze
        a = self._attempt("frr", lambda i, q: "A", seconds=3)
        r = analyze(a, lang="fr")
        self.assertEqual(r["lang"], "fr")
        self.assertEqual(r["verdict"], "Réponses probablement données au hasard")
        self.assertTrue(all("ال" not in x for x in r["recs"]))


class AttendanceTests(TestCase):
    def setUp(self):
        from .models import Section
        self.Section = Section
        self.s1 = Section.objects.get(code="1AS1")
        self.s2 = Section.objects.get(code="7SN6")
        self.admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        self.sup = User.objects.create_user("sup", password="x", role=User.SUPERVISOR)
        self.sup.supervised_sections.set([self.s1])
        self.st = User.objects.create_user("1001", password="x", role=User.STUDENT, section=self.s1, full_name="أحمد")
        self.other = User.objects.create_user("2002", password="x", role=User.STUDENT, section=self.s2)

    def _xlsx(self, rows):
        from openpyxl import Workbook
        wb = Workbook()
        for r in rows:
            wb.active.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        buf.name = "list.xlsx"
        return buf

    def test_sections_seeded_and_linked_to_level(self):
        self.assertEqual(self.Section.objects.count(), 24)
        self.assertEqual(self.st.classe.code, "1AS")
        self.assertEqual(self.s2.classe.code, "7SN")

    def test_supervisor_only_sees_assigned_sections(self):
        self.client.login(username="sup", password="x")
        self.assertRedirects(self.client.get("/"), reverse("attendance_home"))
        r = self.client.get(reverse("attendance_home"))
        self.assertContains(r, "1AS1")
        self.assertNotContains(r, "7SN6")
        self.assertEqual(self.client.get(reverse("section_roll", args=[self.s2.id])).status_code, 403)
        self.assertEqual(self.client.get(reverse("student_file", args=[self.other.id])).status_code, 403)
        self.assertEqual(self.client.get(reverse("teacher_dashboard")).status_code, 403)
        self.assertEqual(self.client.get(reverse("user_list")).status_code, 403)

    def test_phone2_is_whatsapp_link(self):
        self.st.guardian_phone2 = "46 00 00 01"
        self.st.save()
        self.assertEqual(self.st.wa_link, "https://wa.me/22246000001")
        self.client.login(username="sup", password="x")
        r = self.client.get(reverse("student_file", args=[self.st.id]))
        self.assertContains(r, "https://wa.me/22246000001")

    def test_students_sorted_by_matricule(self):
        from .models import STUDENT_ORDER
        for mat in ("10", "9", "100"):
            User.objects.create_user(f"m{mat}", password="x", role=User.STUDENT, section=self.s1, matricule=mat, full_name="ا")
        self.st.matricule = "2"
        self.st.save()
        self.client.login(username="sup", password="x")
        r = self.client.get(reverse("section_roll", args=[self.s1.id]))
        self.assertEqual([x["student"].matricule for x in r.context["rows"]], ["2", "9", "10", "100"])

    def test_roll_call_notes_and_student_file(self):
        from .models import StudentAttendance, StudentNote
        self.client.login(username="sup", password="x")
        url = reverse("section_roll", args=[self.s1.id])
        r = self.client.post(url, {"date": "2026-10-05", "session": 1, f"s_{self.st.id}": "A", f"n_{self.st.id}": "لم يحضر الواجب"})
        self.assertEqual(r.status_code, 302)
        self.client.post(url, {"date": "2026-10-06", "session": 2, f"s_{self.st.id}": "L"})
        self.client.post(url, {"date": "2026-10-06", "session": 2, f"s_{self.st.id}": "L"})  # إعادة الحفظ لا تكرر
        self.client.post(url, {"date": "2026-10-06", "session": 3, f"s_{self.st.id}": "A"})
        self.assertEqual(StudentAttendance.objects.filter(student=self.st).count(), 3)
        r = self.client.get(reverse("section_tools", args=[self.s1.id]) + "?date=2026-10-06&session=1")
        self.assertEqual([len(x["late"]) for x in r.context["summary"]], [0, 1, 0])
        self.assertEqual(StudentNote.objects.get().text, "لم يحضر الواجب")
        r = self.client.get(reverse("section_report", args=[self.s1.id]) + "?from=2026-10-05&to=2026-10-06")
        self.assertContains(r, "غائب")
        self.assertContains(r, "لم يحضر الواجب")
        r = self.client.get(reverse("student_file", args=[self.st.id]))
        self.assertContains(r, "لم يحضر الواجب")
        self.assertEqual(r.context["totals"], {"present": 0, "absent": 2, "late": 1})

    def test_roster_import_keeps_history(self):
        from .models import StudentAttendance
        StudentAttendance.objects.create(student=self.st, date="2026-10-01", status="A")
        self.client.login(username="boss", password="x")
        f = self._xlsx([
            ["رقم قيد الطالب", "القسم", "اسم الطالب", "رقم هاتف الوكيل", "رقم الواتساب", "رقم هاتف الوكيل2"],
            [1001, "1AS2", "أحمد محمد", 22000001, 22000001, None],
            [3003, "7sn6", "مريم", "33000003", "", ""],
        ])
        self.client.post(reverse("roster_import"), {"file": f})
        self.st.refresh_from_db()
        self.assertEqual(self.st.section.code, "1AS2")
        self.assertEqual(self.st.matricule, "1001")
        self.assertEqual(self.st.guardian_phone, "22000001")
        self.assertEqual(self.st.attendance.count(), 1)
        new = User.objects.get(matricule="3003")
        self.assertEqual((new.section.code, new.classe.code, new.username), ("7SN6", "7SN", "3003"))
        self.assertTrue(new.check_password("3003"))
        # إعادة الاستيراد تحدّث ولا تكرر
        self.client.post(reverse("roster_import"), {"file": self._xlsx([[1001, "1AS1", "أحمد", "", "", ""]])})
        self.assertEqual(User.objects.filter(matricule="1001").count(), 1)
        self.assertEqual(self.st.attendance.count(), 1)

    def test_roster_import_retired_students_hidden(self):
        self.client.login(username="boss", password="x")
        head = ["رقم قيد الطالب", "القسم", "اسم الطالب", "رقم هاتف الوكيل", "Retiré"]
        self.client.post(reverse("roster_import"), {"file": self._xlsx([
            head, [6001, "1AS1", "باق في القسم", "", None], [6002, "1AS1", "منسحب من القسم", "", 1],
        ])})
        self.assertTrue(User.objects.get(matricule="6001").is_active)
        self.assertFalse(User.objects.get(matricule="6002").is_active)
        r = self.client.get(reverse("section_roll", args=[self.s1.id]))
        self.assertContains(r, "باق في القسم")
        self.assertNotContains(r, "منسحب من القسم")
        # إن عاد (العمود فارغ) يرجع إلى القسم
        self.client.post(reverse("roster_import"), {"file": self._xlsx([head, [6002, "1AS1", "منسحب من القسم", "", 0]])})
        self.assertTrue(User.objects.get(matricule="6002").is_active)

    def test_roster_import_detects_columns_in_any_order(self):
        self.client.login(username="boss", password="x")
        f = self._xlsx([
            ["لائحة التلاميذ 2026"],
            ["الرقم", "الإسم الكامل", "الفصل", "الواتساب", "هاتف الولي"],
            [4001, "زيدان محمد العربي", "1AS 1", 46000001, 22000001],
            [4002, "اسماء احمدو", "7sn2", None, 22000002],
        ])
        r = self.client.post(reverse("roster_import"), {"file": f}, follow=True)
        self.assertNotContains(r, "غير موجود")
        u = User.objects.get(matricule="4001")
        self.assertEqual((u.full_name, u.section.code, u.whatsapp, u.guardian_phone),
                         ("زيدان محمد العربي", "1AS1", "46000001", "22000001"))
        self.assertEqual(User.objects.get(matricule="4002").section.code, "7SN2")
        # بدون عناوين وبترتيب مختلف
        f = self._xlsx([[5001, "مريم سيدي", "5MA2", 33000001], [5002, "محمد", "6SN1", 33000002]])
        self.client.post(reverse("roster_import"), {"file": f})
        self.assertEqual(User.objects.get(matricule="5001").section.code, "5MA2")

    def test_roster_import_rejects_unknown_section(self):
        self.client.login(username="boss", password="x")
        r = self.client.post(reverse("roster_import"), {"file": self._xlsx([["رقم القيد", "القسم", "الاسم"], [5, "9XX1", "سالم"]])}, follow=True)
        self.assertContains(r, "غير موجود")
        self.assertFalse(User.objects.filter(matricule="5").exists())

    def test_roster_import_without_section_column_says_so(self):
        self.client.login(username="boss", password="x")
        f = self._xlsx([["رقم القيد", "الاسم"], [7001, "فاطمة وناني باري"], [7002, "محمد سالم"]])
        r = self.client.post(reverse("roster_import"), {"file": f}, follow=True)
        self.assertContains(r, "لم أجد عمود القسم")
        self.assertNotContains(r, "«فاطمة وناني باري» غير موجود")
        self.assertFalse(User.objects.filter(matricule="7001").exists())

    def test_roster_import_section_from_sheet_name_or_title(self):
        from openpyxl import Workbook
        self.client.login(username="boss", password="x")
        wb = Workbook()
        ws = wb.active
        ws.title = "7SN2"
        for row in [["رقم القيد", "الاسم"], [7101, "فاطمة وناني باري"], [7102, "محمد سالم"]]:
            ws.append(row)
        ws2 = wb.create_sheet("ورقة")
        for row in [["لائحة القسم 1AS1"], ["رقم القيد", "الاسم"], [7103, "أحمد"]]:
            ws2.append(row)
        buf = io.BytesIO(); wb.save(buf); buf.seek(0); buf.name = "list.xlsx"
        self.client.post(reverse("roster_import"), {"file": buf}, follow=True)
        self.assertEqual(User.objects.get(matricule="7101").section.code, "7SN2")
        self.assertEqual(User.objects.get(matricule="7101").full_name, "فاطمة وناني باري")
        self.assertEqual(User.objects.get(matricule="7103").section.code, "1AS1")

    def test_roster_import_mislabelled_header_detected_by_content(self):
        self.client.login(username="boss", password="x")
        # عنوان «القسم» فوق عمود الأسماء، والقسم الحقيقي في عمود بلا عنوان واضح
        f = self._xlsx([["رقم القيد", "القسم", "ملاحظة"], [7201, "فاطمة وناني باري", "7SN2"], [7202, "محمد سالم", "7SN2"]])
        self.client.post(reverse("roster_import"), {"file": f}, follow=True)
        u = User.objects.get(matricule="7201")
        self.assertEqual(u.section.code, "7SN2")
        self.assertEqual(u.full_name, "فاطمة وناني باري")

    def test_users_page_import_accepts_roster_and_section_codes(self):
        self.client.login(username="boss", password="x")
        # ملف لائحة التلاميذ يُرفع من صفحة المستخدمين: كان يعطي خطأ 500
        f = self._xlsx([["رقم قيد الطالب", "القسم", "اسم الطالب", "هاتف الوكيل"], [6001, "6AF", "سالم", 22000006]])
        r = self.client.post(reverse("students_import"), {"file": f}, follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(User.objects.get(matricule="6001").section.code, "6AF")
        # الصيغة القديمة مع رمز فصل مثل 1AS1، وقسم غير معروف لا يسبب خطأ 500
        f = self._xlsx([["اسم المستخدم", "الاسم الكامل", "كلمة المرور", "القسم"], ["ali", "علي", "1234", "1AS1"]])
        self.client.post(reverse("students_import"), {"file": f})
        self.assertEqual(User.objects.get(username="ali").section.code, "1AS1")
        f = self._xlsx([["اسم المستخدم", "الاسم الكامل", "كلمة المرور", "القسم"], ["bad", "x", "1", None]])
        r = self.client.post(reverse("students_import"), {"file": f}, follow=True)
        self.assertContains(r, "غير موجود")

    def test_reimport_does_not_log_students_out(self):
        student = self.client_class()
        student.login(username="1001", password="x")
        self.assertEqual(student.get(reverse("home")).wsgi_request.user.username, "1001")
        self.client.login(username="boss", password="x")
        f = self._xlsx([["اسم المستخدم", "الاسم الكامل", "كلمة المرور", "القسم"], ["1001", "أحمد", "x", "1AS1"]])
        self.client.post(reverse("students_import"), {"file": f})
        f = self._xlsx([["رقم قيد الطالب", "القسم", "اسم الطالب"], [1001, "1AS2", "أحمد"]])
        self.client.post(reverse("roster_import"), {"file": f})
        self.assertEqual(student.get(reverse("home")).wsgi_request.user.username, "1001")

    def test_teachers_import_and_monthly(self):
        from .models import Teacher, TeacherAttendance
        self.client.login(username="boss", password="x")
        self.client.post(reverse("teachers_import"), {"file": self._xlsx([["اسم الأستاذ", "المادة"], ["محمد", "الرياضيات"], ["Aicha", "الفرنسية"]])})
        self.assertEqual(Teacher.objects.count(), 2)
        t = Teacher.objects.get(name="محمد")
        self.client.logout()
        self.client.login(username="sup", password="x")
        self.client.post(reverse("teacher_roll"), {"date": "2026-10-05", "session": 1, f"s_{t.id}": "A", f"c_{t.id}": self.s1.id})
        self.client.post(reverse("teacher_roll"), {"date": "2026-10-06", "session": 1, f"s_{t.id}": "P", f"c_{t.id}": self.s1.id})
        self.client.post(reverse("teacher_roll"), {"date": "2026-10-06", "session": 3, f"s_{t.id}": "P", f"c_{t.id}": self.s2.id})
        self.assertEqual(
            list(TeacherAttendance.objects.filter(teacher=t, date="2026-10-06").values_list("session", "section__code")),
            [(1, "1AS1"), (3, "7SN6")],
        )
        # «لا حصة» يلغي التسجيل، واليوم التالي يبدأ فارغاً
        self.client.post(reverse("teacher_roll"), {"date": "2026-10-06", "session": 3, f"s_{t.id}": ""})
        self.assertEqual(TeacherAttendance.objects.filter(teacher=t, date="2026-10-06").count(), 1)
        r = self.client.get(reverse("teacher_roll") + "?date=2026-10-07&session=1")
        row = [x for x in r.context["rows"] if x["teacher"].id == t.id][0]
        self.assertEqual((row["status"], row["section"]), ("", None))
        self.client.logout()
        self.client.login(username="boss", password="x")
        self.client.post(reverse("teachers_import"), {"file": self._xlsx([["محمد", "الفيزياء"]])})
        self.assertEqual(TeacherAttendance.objects.filter(teacher=t).count(), 2)
        self.client.logout()
        self.client.login(username="sup", password="x")
        r = self.client.get(reverse("teacher_monthly") + "?month=2026-10")
        row = [x for x in r.context["teachers"] if x.id == t.id][0]
        self.assertEqual((row.n_present, row.n_absent, row.subject), (1, 1, "الفيزياء"))
        self.assertEqual(row.month_sections, ["1AS1"])
        self.assertEqual(self.client.get(reverse("teacher_file", args=[t.id]) + "?month=2026-10").status_code, 200)
        # المراقب لا يستورد
        self.assertEqual(self.client.post(reverse("teachers_import")).status_code, 403)

    def test_teachers_import_with_phone(self):
        from .models import Teacher
        self.client.login(username="boss", password="x")
        # الأعمدة بترتيب مختلف، والاستيراد من صفحة حضور الأساتذة يعود إليها
        r = self.client.post(reverse("teachers_import"), {"next": "teacher_roll", "file": self._xlsx([
            ["رقم الهاتف", "اسم الأستاذ", "المادة"], [22123456, "سيدي", "العربية"]])})
        self.assertRedirects(r, reverse("teacher_roll"), fetch_redirect_response=False)
        t = Teacher.objects.get(name="سيدي")
        self.assertEqual((t.subject, t.phone, t.wa_link), ("العربية", "22123456", "https://wa.me/22222123456"))
        self.client.post(reverse("teachers_import"), {"file": self._xlsx([["سيدي", "", ""]])})
        t.refresh_from_db()
        self.assertEqual(t.phone, "22123456")  # خانة فارغة لا تمسح الرقم
        self.assertContains(self.client.get(reverse("teacher_roll")), "22123456")

    def test_teachers_export_roundtrip(self):
        import io
        from openpyxl import load_workbook
        from .models import Teacher
        Teacher.objects.create(name="سيدي", subject="العربية", phone="22123456")
        Teacher.objects.create(name="قديم", is_active=False)
        self.client.login(username="sup", password="x")
        r = self.client.get(reverse("teachers_export"))
        self.assertEqual(r.status_code, 200)
        content = b"".join(r.streaming_content) if r.streaming else r.content
        rows = list(load_workbook(io.BytesIO(content)).active.iter_rows(values_only=True))
        self.assertEqual(rows[1], (1, "سيدي", "العربية", "22123456"))
        self.assertEqual(len(rows), 2)  # الأستاذ المحذوف من اللائحة لا يظهر
        # الملف المنزَّل يُعاد استيراده كما هو
        self.client.login(username="boss", password="x")
        self.client.post(reverse("teachers_import"), {"file": io.BytesIO(content)})
        self.assertEqual(Teacher.objects.filter(is_active=True).count(), 1)
        self.client.login(username="1001", password="x")
        self.assertNotEqual(self.client.get(reverse("teachers_export")).status_code, 200)

    def test_students_list_and_export(self):
        self.st.matricule, self.st.guardian_phone = "1001", "22000001"
        self.st.save()
        self.client.login(username="sup", password="x")
        r = self.client.get(reverse("students_list"))
        self.assertContains(r, "22000001")
        self.assertNotContains(r, "2002")  # تلميذ قسم لا يراقبه
        r = self.client.get(reverse("students_list") + "?section=1AS1&export=xlsx")
        self.assertEqual(r.status_code, 200)
        from openpyxl import load_workbook
        rows = list(load_workbook(io.BytesIO(r.content)).active.iter_rows(values_only=True))
        self.assertEqual(rows[1][1:5], ("1001", "أحمد", "1AS1", "22000001"))
        self.client.logout()
        self.client.login(username="boss", password="x")
        self.assertContains(self.client.get(reverse("students_list")), "2002")

    def test_section_tabs_students_and_absentees(self):
        self.st.guardian_phone = "22000001"
        self.st.save()
        other = User.objects.create_user("1009", password="x", role=User.STUDENT, section=self.s1, full_name="حاضر")
        self.client.login(username="sup", password="x")
        self.client.post(reverse("section_roll", args=[self.s1.id]),
                         {"date": "2026-10-05", "session": 2, f"s_{self.st.id}": "A", f"s_{other.id}": "P"})
        r = self.client.get(reverse("section_absentees", args=[self.s1.id]) + "?date=2026-10-05&session=2")
        self.assertContains(r, "22000001")
        self.assertNotContains(r, ">حاضر</a>")
        self.assertContains(r, "لائحة القسم")
        r = self.client.get(reverse("section_absentees", args=[self.s1.id]) + "?date=2026-10-05&session=1")
        self.assertContains(r, "لم يُسجَّل غياب هذه الحصة")
        r = self.client.get(reverse("section_absentees", args=[self.s1.id]) + "?date=2026-10-05&session=2&export=xlsx")
        from openpyxl import load_workbook
        rows = list(load_workbook(io.BytesIO(r.content)).active.iter_rows(values_only=True))
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[2][4], "22000001")
        r = self.client.get(reverse("section_students", args=[self.s1.id]))
        self.assertContains(r, "حاضر")
        self.assertEqual(self.client.get(reverse("section_students", args=[self.s1.id]) + "?export=xlsx").status_code, 200)
        self.assertEqual(self.client.get(reverse("section_students", args=[self.s2.id])).status_code, 403)

    def test_roll_sheet_print_and_excel(self):
        self.client.login(username="sup", password="x")
        url = reverse("section_sheet", args=[self.s1.id])
        r = self.client.get(url + "?date=2026-10-05&session=2")
        self.assertContains(r, "أحمد")
        self.assertContains(r, "الحصة 2")
        r = self.client.get(url + "?date=2026-10-05&session=2&export=xlsx")
        from openpyxl import load_workbook
        rows = list(load_workbook(io.BytesIO(r.content)).active.iter_rows(values_only=True))
        self.assertEqual(rows[4][:3], ("#", "رقم القيد", "اسم التلميذ"))
        self.assertEqual(rows[5][2], "أحمد")
        self.assertEqual(self.client.get(reverse("section_sheet", args=[self.s2.id])).status_code, 403)

    def test_admin_creates_supervisor(self):
        self.client.login(username="boss", password="x")
        r = self.client.post(reverse("user_create"), {
            "username": "mourakib", "full_name": "م", "role": "supervisor", "password": "p",
            "supervised_sections": [self.s1.id, self.s2.id], "is_active": "on",
        })
        self.assertEqual(r.status_code, 302)
        u = User.objects.get(username="mourakib")
        self.assertEqual(u.supervised_sections.count(), 2)
        for name in ["user_create", "attendance_home", "teacher_roll", "teacher_monthly"]:
            self.assertEqual(self.client.get(reverse(name)).status_code, 200)


class LibraryTests(TestCase):
    def setUp(self):
        from .models import Section
        self.sec = Section.objects.get(code="7SN6")
        self.sec2 = Section.objects.get(code="7SN1")
        self.lib = User.objects.create_user("lib", password="x", role=User.LIBRARIAN)
        self.a = User.objects.create_user("a1", password="x", role=User.STUDENT, section=self.sec, full_name="أ")
        self.b = User.objects.create_user("b1", password="x", role=User.STUDENT, section=self.sec, full_name="ب")
        self.c = User.objects.create_user("c1", password="x", role=User.STUDENT, section=self.sec2, full_name="ج")

    def test_level_stock_shared_by_sections(self):
        from .models import BookDelivery
        url = reverse("library_section", args=[self.sec.id])
        self.client.login(username="lib", password="x")
        self.assertRedirects(self.client.get(reverse("home")), reverse("library_home"), fetch_redirect_response=False)
        home = self.client.get(reverse("library_home"))
        self.assertNotContains(home, "1AS1")  # من 3AS فقط
        self.client.post(reverse("library_level", args=[self.sec.classe_id]), {"stock_math_1": "30", "stock_math_2": "25"})
        # تلميذ يستلم النسخة 1، والمتأخر يستلم النسختين معاً، وتلميذ من فصل آخر لنفس المستوى
        self.client.post(url, {f"d_{self.a.id}_math_1": "1", f"d_{self.b.id}_math_1": "1", f"d_{self.b.id}_math_2": "1"})
        self.client.post(reverse("library_section", args=[self.sec2.id]), {f"d_{self.c.id}_math_1": "1"})
        self.assertEqual(BookDelivery.objects.count(), 4)
        r = self.client.get(url)
        math1, math2 = r.context["summary"][0]["parts"]
        self.assertEqual((math1["stock"], math1["given"], math1["left"], math1["in_section"]), (30, 3, 27, 2))
        self.assertEqual(math2["left"], 24)
        # إلغاء علامة يلغي التسليم
        self.client.post(url, {f"d_{self.b.id}_math_1": "1", f"d_{self.b.id}_math_2": "1"})
        self.assertFalse(BookDelivery.objects.filter(student=self.a).exists())
        self.assertEqual(self.client.get(url + "?export=xlsx").status_code, 200)

    def test_others_cannot_open_library(self):
        self.client.login(username="a1", password="x")
        self.assertEqual(self.client.get(reverse("library_home")).status_code, 403)


class ActivityLogTests(TestCase):
    def setUp(self):
        from .models import ActivityLog  # noqa: F401
        self.c1 = Classe.objects.get(code="1AS")
        self.math = Subject.objects.get(name="الرياضيات")
        self.admin = User.objects.create_user("boss", password="x", role=User.ADMIN, full_name="المدير")
        self.teacher = User.objects.create_user("prof", password="x", role=User.TEACHER, full_name="الأستاذ")
        self.teacher.teaching_classes.set([self.c1])
        self.teacher.teaching_subjects.set([self.math])
        self.s1 = User.objects.create_user("s1", password="x", role=User.STUDENT, classe=self.c1)
        self.exam = Exam.objects.create(title="امتحان تجريبي", classe=self.c1, subject=self.math,
                                        teacher=self.teacher, is_published=True)
        q = Question.objects.create(exam=self.exam, text="q", correct_answer="A", points=1)
        for l in "AB":
            Choice.objects.create(question=q, letter=l, text=l)

    def logs(self):
        from .models import ActivityLog
        return ActivityLog.objects.order_by("created_at")

    def test_login_logout_and_failed_login_are_logged(self):
        self.client.post(reverse("login"), {"username": "prof", "password": "wrong"})
        self.client.post(reverse("login"), {"username": "prof", "password": "x"})
        self.assertIsNotNone(User.objects.get(pk=self.teacher.pk).last_seen)
        self.client.post(reverse("logout"))
        kinds = list(self.logs().values_list("kind", "username"))
        self.assertEqual(kinds, [("failed", "الأستاذ"), ("login", "الأستاذ"), ("logout", "الأستاذ")])
        self.assertIsNone(User.objects.get(pk=self.teacher.pk).last_seen)

    def test_changes_are_logged_with_target_even_after_delete(self):
        self.client.login(username="prof", password="x")
        self.client.post(reverse("exam_toggle_publish", args=[self.exam.id]))
        self.client.post(reverse("exam_delete", args=[self.exam.id]))
        rows = list(self.logs().exclude(kind="login").values_list("kind", "action", "target"))
        self.assertEqual(rows[0], ("edit", "إخفاء امتحان", "امتحان تجريبي (1AS)"))
        self.assertEqual(rows[1], ("delete", "حذف امتحان", "امتحان تجريبي (1AS)"))

    def test_student_exam_events_but_not_each_answer(self):
        self.client.login(username="s1", password="x")
        self.client.post(reverse("exam_intro", args=[self.exam.id]))
        q = self.exam.questions.first()
        self.client.post(reverse("save_answer", args=[self.exam.id]),
                         data=json.dumps({"question": q.id, "selected": "A"}), content_type="application/json")
        self.client.post(reverse("submit_exam", args=[self.exam.id]))
        actions = list(self.logs().exclude(kind="login").values_list("action", flat=True))
        self.assertEqual(actions, ["بدء امتحان", "تسليم امتحان"])

    def test_report_page_shows_online_users_and_exports(self):
        self.client.login(username="s1", password="x")
        self.client.get(reverse("student_dashboard"))
        self.client.login(username="boss", password="x")
        r = self.client.get(reverse("activity_report"))
        self.assertEqual(r.status_code, 200)
        self.assertIn(self.s1, r.context["online"])
        self.assertContains(r, "تسجيل الدخول")
        r = self.client.get(reverse("activity_report") + "?mode=month")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.context["per_day"]), 1)
        r = self.client.get(reverse("activity_report") + "?mode=month&export=1")
        self.assertEqual(r["Content-Type"].split(";")[0],
                         "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    def test_report_is_admin_only(self):
        self.client.login(username="prof", password="x")
        self.assertEqual(self.client.get(reverse("activity_report")).status_code, 403)

    def test_superuser_is_logged_as_admin_not_student(self):
        User.objects.create_superuser("root", password="x")  # خانة الدور تبقى «تلميذ» افتراضياً
        self.client.post(reverse("login"), {"username": "root", "password": "x"})
        self.assertEqual(self.logs().get(kind="login").role, User.ADMIN)
        r = self.client.get(reverse("activity_report"))
        self.assertContains(r, "<td>مشرف</td>", html=True)


class TimetableTests(TestCase):
    def setUp(self):
        from .models import Section
        self.c1 = Classe.objects.get(code="1AS")
        self.admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        self.s1 = User.objects.create_user("s1", password="x", role=User.STUDENT, classe=self.c1,
                                           section=Section.objects.get(code="1AS1"))
        self.s2 = User.objects.create_user("s2", password="x", role=User.STUDENT, classe=self.c1,
                                           section=Section.objects.get(code="1AS2"))

    def general_file(self):
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "General"
        ws["D4"] = "PLANNING"
        ws.append([])
        for col, code in zip("CDEF", ["1A1", "1A2", "5C1", "7D9"]):
            ws[f"{col}5"] = code
        ws["J5"] = "6D3"  # ملاحظة جانبية بعد فراغ: ليست فصلاً
        rows = [
            ("Lun", "8-10", "AR3", "M10-M8", "PC(3,5)", "Ti"),
            (None, "10-12", "Fr1", None, "SN1", "CH"),
            (None, None, None, None, None, None),
            ("Mar", "8-10", "M1", "HG1", None, None),
        ]
        for i, r in enumerate(rows, start=6):
            for j, v in enumerate(r, start=1):
                ws.cell(i, j, v)
        for col, code in zip("CDEF", ["1A1", "1A2", "5C1", "7D9"]):
            ws[f"{col}10"] = code
        ws["J10"], ws["K10"] = "المادة", "الاسم"
        legend = [("AR3", "محفوظ  محمد فال"), ("M10", "احمد اسحاق"), ("M8-M6", "حرمه بن حمود"),
                  ("Fr1", "دم مامادو"), ("PC3", "أستاذ الفيزياء")]
        for i, (code, name) in enumerate(legend, start=11):
            ws[f"J{i}"], ws[f"K{i}"] = code, name
        ws["A30"], ws["B30"], ws["C30"] = "Lun", "8-10", "IR9"  # جدول قديم أسفل الورقة
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        buf.name = "emploi.xlsx"
        return buf

    def test_import_splits_general_into_sections(self):
        from .models import TimetableEntry
        self.client.login(username="boss", password="x")
        resp = self.client.post(reverse("timetable_import"), {"file": self.general_file()}, follow=True)
        self.assertContains(resp, "4 قسماً")
        self.assertEqual(sorted(set(TimetableEntry.objects.values_list("section_code", flat=True))),
                         ["1AS1", "1AS2", "5MA1", "7SN9"])
        e = TimetableEntry.objects.get(section_code="1AS1", day=0, slot="8-10")
        self.assertEqual((e.subject, e.teacher), ("اللغة العربية", "محفوظ محمد فال"))
        e = TimetableEntry.objects.get(section_code="1AS2", day=0)
        self.assertEqual((e.subject, e.teacher), ("الرياضيات", "احمد اسحاق / حرمه بن حمود"))
        e = TimetableEntry.objects.get(section_code="5MA1", day=0, slot="8-10")
        self.assertEqual((e.subject, e.teacher), ("الفيزياء والكيمياء", "أستاذ الفيزياء"))
        self.assertEqual(TimetableEntry.objects.get(section_code="7SN9", slot="8-10").subject, "المعلوماتية والتكنولوجيا")
        self.assertEqual(TimetableEntry.objects.get(section_code="7SN9", slot="10-12").subject, "الكيمياء")
        self.assertFalse(TimetableEntry.objects.filter(code="IR9").exists())
        self.assertContains(resp, "7SN9")  # فصل غير موجود في التطبيق
        # إعادة الاستيراد تحلّ محلّ الجدول القديم
        self.client.post(reverse("timetable_import"), {"file": self.general_file()})
        self.assertEqual(TimetableEntry.objects.filter(section_code="1AS1").count(), 3)

    def test_student_sees_only_own_section(self):
        from .timetable import import_timetable
        import_timetable(self.general_file())
        self.client.login(username="s1", password="x")
        resp = self.client.get(reverse("my_timetable"))
        self.assertContains(resp, "اللغة الفرنسية")
        self.assertNotContains(resp, "التاريخ والجغرافيا")
        self.assertNotContains(resp, "محفوظ محمد فال")  # اسم الأستاذ لا يظهر
        self.assertContains(self.client.get(reverse("student_dashboard")), "اللغة الفرنسية")
        self.assertEqual(self.client.get(reverse("timetable_home")).status_code, 403)
        self.client.login(username="s2", password="x")
        self.assertContains(self.client.get(reverse("my_timetable")), "التاريخ والجغرافيا")

    def test_only_admin_imports(self):
        teacher = User.objects.create_user("prof", password="x", role=User.TEACHER)
        self.client.login(username="prof", password="x")
        self.assertEqual(self.client.get(reverse("timetable_home")).status_code, 200)
        resp = self.client.post(reverse("timetable_import"), {"file": self.general_file()})
        self.assertEqual(resp.status_code, 403)
        self.assertIsNotNone(teacher)

    def test_bad_file_keeps_old_timetable(self):
        from openpyxl import Workbook
        from .models import TimetableEntry
        from .timetable import import_timetable
        import_timetable(self.general_file())
        buf = io.BytesIO()
        Workbook().save(buf)
        buf.seek(0)
        buf.name = "x.xlsx"
        self.client.login(username="boss", password="x")
        resp = self.client.post(reverse("timetable_import"), {"file": buf}, follow=True)
        self.assertContains(resp, "لم يتغيّر الجدول السابق")
        self.assertTrue(TimetableEntry.objects.exists())


@override_settings(MEDIA_ROOT="/tmp/claude-0/test-media")
class LessonTests(TestCase):
    def setUp(self):
        from .models import LessonScope, Section
        self.sec = Section.objects.get(code="2AS1")
        self.other = Section.objects.get(code="2AS2")
        self.admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        self.rec = User.objects.create_user("rec", password="x", role=User.RECORDER, full_name="المسجّل")
        self.scope = LessonScope.objects.create(user=self.rec, section=self.sec, subject="M")
        self.s1 = User.objects.create_user("s1", password="x", role=User.STUDENT, section=self.sec)

    def photo(self, w=1200, h=1600):
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (w, h), "white").save(buf, "JPEG")
        buf.seek(0)
        buf.name = "p.jpg"
        return buf

    def test_recorder_saves_lesson_and_pdf_grows(self):
        from .models import Lesson
        self.client.login(username="rec", password="x")
        self.assertContains(self.client.get(reverse("lessons_home")), "تصوير درس جديد")
        url = reverse("lesson_new", args=[self.scope.id])
        r = self.client.post(url, {"date": "2026-10-12", "title": "الدرس 1", "pages": [self.photo(), self.photo(3000, 4000)]})
        self.assertRedirects(r, reverse("lessons_home"))
        lesson = Lesson.objects.get()
        self.assertEqual((lesson.subject, lesson.section, lesson.pages.count()), ("M", self.sec, 2))
        self.assertLessEqual(max(lesson.pages.last().image.width, lesson.pages.last().image.height), 1600)
        self.client.post(url, {"date": "2026-10-14", "pages": [self.photo()]})
        pdf = self.client.get(reverse("lesson_pdf", args=[self.sec.id, "M"]))
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        self.assertTrue(pdf.content.startswith(b"%PDF"))
        self.assertIn(b"/Count 3", pdf.content)
        one_day = self.client.get(reverse("lesson_pdf", args=[self.sec.id, "M"]) + "?from=2026-10-14&to=2026-10-14")
        self.assertIn(b"/Count 1", one_day.content)
        self.client.login(username="boss", password="x")
        r = self.client.get(reverse("lesson_board", args=[self.sec.id, "M"]))
        self.assertContains(r, "الدرس 2")
        self.assertEqual(r.content.count(b'class="nb-page"'), 3)
        z = self.client.get(reverse("lessons_zip"))
        import zipfile
        names = zipfile.ZipFile(io.BytesIO(b"".join(z.streaming_content))).namelist()
        self.assertEqual(names, ["2AS1/2AS1_Maths.pdf"])

    def test_recorder_limited_to_assigned_scopes(self):
        from .models import LessonScope
        other_scope = LessonScope.objects.create(user=self.admin, section=self.other, subject="AR")
        self.client.login(username="rec", password="x")
        self.assertEqual(self.client.get(reverse("lesson_new", args=[other_scope.id])).status_code, 404)
        self.assertEqual(self.client.get(reverse("lesson_board", args=[self.other.id, "AR"])).status_code, 403)
        self.assertEqual(self.client.get(reverse("lessons_overview")).status_code, 403)
        r = self.client.post(reverse("lesson_new", args=[self.scope.id]), {"date": "2026-10-12"})
        self.assertContains(r, "صوّر صفحة واحدة على الأقل")

    def test_admin_overview_and_scopes(self):
        from .models import Lesson, LessonScope
        Lesson.objects.create(section=self.sec, subject="M", date=datetime.date(2026, 10, 15),
                              title="المعادلات", uploaded_by=self.rec)
        self.client.login(username="boss", password="x")
        r = self.client.get(reverse("lessons_overview"))
        self.assertContains(r, "المعادلات")
        self.assertContains(r, "15/10/2026")
        self.client.post(reverse("lesson_scopes", args=[self.rec.id]),
                         {"scope": [f"{self.other.id}:AR", f"{self.sec.id}:M"]})
        self.assertEqual(set(LessonScope.objects.filter(user=self.rec).values_list("section__code", "subject")),
                         {("2AS2", "AR"), ("2AS1", "M")})
        self.client.login(username="s1", password="x")
        self.assertEqual(self.client.get(reverse("lessons_overview")).status_code, 403)

    def test_new_recorder_account_goes_to_scopes(self):
        self.client.login(username="boss", password="x")
        r = self.client.post(reverse("user_create"), {"username": "rec2", "full_name": "x", "role": "recorder",
                                                      "password": "pw12345", "is_active": "on"})
        self.assertRedirects(r, reverse("lesson_scopes", args=[User.objects.get(username="rec2").id]))


class TimetableEditTests(TimetableTests):
    def test_supervisor_imports_and_edits_cells(self):
        from .models import TimetableEntry
        sup = User.objects.create_user("sup", password="x", role=User.SUPERVISOR)
        self.client.login(username="sup", password="x")
        self.client.post(reverse("timetable_import"), {"file": self.general_file()})
        self.assertTrue(TimetableEntry.objects.filter(section_code="1AS1").exists())
        url = reverse("timetable_edit", args=["1AS1"])
        r = self.client.get(url)
        self.assertContains(r, 'value="AR" selected')
        # الاثنين 8-10: العربية ← الرياضيات، والثلاثاء 8-10 يصبح فارغاً، وخانة جديدة للفلسفة
        r = self.client.post(url, {"c_0_0": "M", "c_0_1": "FR", "c_1_0": "", "c_1_1": "PH"})
        self.assertRedirects(r, reverse("timetable_home") + "?s=1AS1")
        got = {(e.day, e.slot): e.subject for e in TimetableEntry.objects.filter(section_code="1AS1")}
        self.assertEqual(got, {(0, "8-10"): "الرياضيات", (0, "10-12"): "اللغة الفرنسية", (1, "10-12"): "الفلسفة"})
        self.assertEqual(TimetableEntry.objects.filter(section_code="1AS2").count(), 2)  # الفصول الأخرى لم تتغير
        self.assertIsNotNone(sup)

    def test_edit_creates_timetable_for_section_without_one(self):
        from .models import TimetableEntry
        self.client.login(username="boss", password="x")
        self.client.post(reverse("timetable_edit", args=["2AS1"]), {"c_2_2": "SN"})
        e = TimetableEntry.objects.get(section_code="2AS1")
        self.assertEqual((e.day, e.slot, e.subject), (2, "12-14", "العلوم الطبيعية"))
        self.client.login(username="s1", password="x")
        self.assertEqual(self.client.get(reverse("timetable_edit", args=["1AS1"])).status_code, 403)


class EveningTests(TestCase):
    def setUp(self):
        from .models import EveningGroup, Section
        self.admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        self.sup = User.objects.create_user("sup", password="x", role=User.SUPERVISOR)
        self.g = EveningGroup.objects.get(code="G1_7MA")
        User.objects.create_user("777", password="x", role=User.STUDENT, matricule="777", full_name="تلميذ نهاري",
                                 guardian_phone="22000000", guardian_phone2="36000000",
                                 section=Section.objects.get(code="7MA1"))

    def roster(self, rows):
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.append(["رقم القيد", "اسم التلميذ", "تاريخ التسجيل", "هاتف الوكيل", "الواتساب", "القسم"])
        for r in rows:
            ws.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        buf.name = "evening.xlsx"
        return buf

    def test_admin_only_and_default_groups(self):
        self.client.force_login(self.sup)
        self.assertEqual(self.client.get(reverse("evening_home")).status_code, 403)
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("evening_home"))
        self.assertContains(resp, "G1_7MA")
        self.assertContains(resp, "G1_7SN")
        self.client.post(reverse("evening_home"), {"code": "g2_7ma"})
        self.assertContains(self.client.get(reverse("evening_home")), "G2_7MA")

    def test_import_roll_and_absentees(self):
        import datetime
        from .models import EveningAttendance, EveningStudent
        self.client.force_login(self.admin)
        today = datetime.date.today()
        later = today + datetime.timedelta(days=5)
        f = self.roster([
            ("101", "أحمد", today.strftime("%d/%m/%Y"), "22111111", "36111111", ""),
            ("102", "مريم", later, "22222222", "", ""),
            ("777", "", "", "", "", "G1_7SN"),
        ])
        resp = self.client.post(reverse("evening_students", args=[self.g.id]), {"file": f}, follow=True)
        self.assertContains(resp, "3 تلميذ جديد")
        self.assertEqual(self.g.students.count(), 2)
        day_st = EveningStudent.objects.get(matricule="777")
        self.assertEqual(day_st.group.code, "G1_7SN")
        self.assertEqual((day_st.full_name, day_st.guardian_phone, day_st.whatsapp), ("تلميذ نهاري", "22000000", "36000000"))
        self.assertEqual(EveningStudent.objects.get(matricule="102").registered_on, later)

        # مريم سُجّلت بعد اليوم فلا تظهر في غياب اليوم
        roll = self.client.get(reverse("evening_roll", args=[self.g.id]))
        self.assertContains(roll, "أحمد")
        self.assertNotContains(roll, "مريم")
        ahmed = EveningStudent.objects.get(matricule="101")
        self.client.post(reverse("evening_roll", args=[self.g.id]), {"date": today.isoformat(), f"s_{ahmed.id}": "A"})
        self.assertEqual(EveningAttendance.objects.get(student=ahmed, date=today).status, "A")
        absent = self.client.get(reverse("evening_absent", args=[self.g.id]))
        self.assertContains(absent, "22111111")
        self.assertContains(absent, "wa.me/22236111111")
        xlsx = self.client.get(reverse("evening_absent", args=[self.g.id]) + "?export=xlsx")
        self.assertEqual(xlsx.status_code, 200)

        # إعادة الاستيراد تحدّث ولا تكرّر
        self.client.post(reverse("evening_students", args=[self.g.id]),
                         {"file": self.roster([("101", "أحمد محمد", "", "22999999", "", "")])})
        ahmed.refresh_from_db()
        self.assertEqual((ahmed.full_name, ahmed.guardian_phone), ("أحمد محمد", "22999999"))
        self.assertEqual(self.g.students.count(), 2)

    def test_import_from_home_page(self):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("evening_home"))
        self.assertContains(resp, "استيراد لائحة التلاميذ")
        resp = self.client.post(reverse("evening_import"), {"group": self.g.id, "file": self.roster([("5", "سالم", "", "", "", "")])})
        self.assertRedirects(resp, reverse("evening_students", args=[self.g.id]))
        self.assertEqual(self.g.students.count(), 1)

    def test_add_one_student_by_hand(self):
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse("evening_students", args=[self.g.id])), "إضافة تلميذ")
        url = reverse("evening_student_add", args=[self.g.id])
        self.client.post(url, {"matricule": "900", "full_name": "خديجة", "registered_on": "2026-10-01",
                               "guardian_phone": "22333333", "whatsapp": ""})
        self.client.post(url, {"matricule": "777", "full_name": "", "registered_on": ""})
        self.assertEqual(self.g.students.count(), 2)
        st = self.g.students.get(matricule="777")
        self.assertEqual((st.full_name, st.whatsapp), ("تلميذ نهاري", "36000000"))
        self.client.post(url, {"matricule": "901", "full_name": ""})  # لا اسم ولا تلميذ بهذا الرقم
        self.assertEqual(self.g.students.count(), 2)

    def test_evening_students_get_accounts_and_group_exams(self):
        from .models import Section
        self.client.force_login(self.admin)
        url = reverse("evening_student_add", args=[self.g.id])
        self.client.post(url, {"matricule": "950", "full_name": "سالم المسائي"})
        self.client.post(url, {"matricule": "777"})  # تلميذ المدرسة: يحتفظ بحسابه
        new = User.objects.get(username="950")
        self.assertTrue(new.is_student and new.check_password("950"))
        self.assertIsNone(new.classe)
        day_user = User.objects.get(username="777")
        self.assertEqual(self.g.students.get(matricule="777").user, day_user)
        other = User.objects.create_user("888", password="x", role=User.STUDENT, classe=Classe.objects.get(code="7MA"),
                                         section=Section.objects.get(code="7MA1"))
        math = Subject.objects.get(name="الرياضيات")
        ev = Exam.objects.create(title="امتحان مسائي", classe=Classe.objects.get(code="7MA"), subject=math,
                                 teacher=self.admin, is_published=True, evening_group=self.g)
        day = Exam.objects.create(title="امتحان النهار", classe=Classe.objects.get(code="7MA"), subject=math,
                                  teacher=self.admin, is_published=True)
        self.assertEqual(set(Exam.for_student(new)), {ev})
        self.assertEqual(set(Exam.for_student(other)), {day})
        self.assertEqual(set(Exam.for_student(day_user)), {ev, day})
        self.client.force_login(other)
        self.assertEqual(self.client.get(reverse("exam_intro", args=[ev.id])).status_code, 403)
        self.assertTrue(new.must_change_password)
        new.must_change_password = False
        new.save()
        self.client.force_login(new)
        self.assertContains(self.client.get(reverse("student_dashboard")), "امتحان مسائي")
        self.assertEqual(self.client.get(reverse("exam_intro", args=[ev.id])).status_code, 200)
        self.client.force_login(self.admin)
        rows = self.client.get(reverse("exam_results", args=[ev.id])).context["rows"]
        self.assertEqual({s.username for s, _ in rows}, {"950", "777"})

    def test_bad_group_rejects_whole_file(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("evening_students", args=[self.g.id]),
                         {"file": self.roster([("1", "أ", "", "", "", ""), ("2", "ب", "", "", "", "XX")])})
        self.assertEqual(self.g.students.count(), 0)


class EveningTeacherTests(TestCase):
    def setUp(self):
        from .models import EveningGroup
        self.admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        self.g = EveningGroup.objects.get(code="G1_7MA")

    def test_seeded_roll_and_monthly(self):
        import datetime
        from .models import EveningTeacher, EveningTeacherAttendance
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("evening_teachers"))
        for name in ["احمد كييه", "النم حمدن", "محمد الامين", "حرمه محمد يحي", "فاضل", "سليمان"]:
            self.assertContains(resp, name)
        a, b = EveningTeacher.objects.get(name="احمد كييه"), EveningTeacher.objects.get(name="فاضل")
        day = datetime.date.today().replace(day=1)
        self.client.post(reverse("evening_teachers"), {"date": day.isoformat(), f"s_{a.id}": "P", f"g_{a.id}": self.g.id,
                                                      f"h_{a.id}": "4", f"s_{b.id}": "A", f"h_{b.id}": "4"})
        self.assertEqual(EveningTeacherAttendance.objects.get(teacher=a).hours, 4)
        self.assertEqual(EveningTeacherAttendance.objects.get(teacher=b).hours, 0)
        a.refresh_from_db()
        self.assertEqual(a.group, self.g)  # المجموعة تُحفظ للأيام القادمة
        month = self.client.get(reverse("evening_teachers_monthly") + f"?month={day:%Y-%m}")
        self.assertContains(month, "سحب الورقة")
        row = next(r for r in month.context["rows"] if r["teacher"] == b)
        self.assertEqual((row["absent"], row["hours"]), (1, 0))
        xlsx = self.client.get(reverse("evening_teachers_monthly") + f"?month={day:%Y-%m}&export=xlsx")
        self.assertEqual(xlsx.status_code, 200)


class PasswordChangeTests(TestCase):
    def setUp(self):
        self.classe = Classe.objects.get(code="7MA")
        self.student = User.objects.create_user(
            "s1", password="s1", role=User.STUDENT, classe=self.classe, must_change_password=True)

    def test_forced_then_free(self):
        self.client.login(username="s1", password="s1")
        r = self.client.get(reverse("student_dashboard"))
        self.assertRedirects(r, reverse("password_change"))
        r = self.client.post(reverse("password_change"), {
            "old_password": "s1", "new_password1": "s1", "new_password2": "s1"})
        self.assertEqual(r.status_code, 200)  # نفس القديمة مرفوضة
        r = self.client.post(reverse("password_change"), {
            "old_password": "s1", "new_password1": "abcd9", "new_password2": "abcd9"})
        self.assertRedirects(r, reverse("home"), target_status_code=302)
        self.student.refresh_from_db()
        self.assertFalse(self.student.must_change_password)
        self.assertTrue(self.student.check_password("abcd9"))
        # الجلسة باقية بعد التغيير
        self.assertEqual(self.client.get(reverse("student_dashboard")).status_code, 200)

    def test_admin_reset_asks_again(self):
        self.student.must_change_password = False
        self.student.save()
        admin = User.objects.create_user("adm", password="x", role=User.ADMIN)
        self.client.force_login(admin)
        r = self.client.get(reverse("password_change"))
        self.assertEqual(r.status_code, 200)
        from .forms import UserForm
        form = UserForm({"username": "s1", "role": User.STUDENT, "classe": self.classe.pk,
                         "password": "new1", "is_active": True}, instance=self.student)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.student.refresh_from_db()
        self.assertTrue(self.student.must_change_password)


class ExcelEmbeddedImageTests(TestCase):
    def test_image_pasted_in_row_is_attached(self):
        import tempfile
        from openpyxl import Workbook
        from openpyxl.drawing.image import Image as XLImage
        from PIL import Image
        teacher = User.objects.create_user("p", password="x", role=User.TEACHER)
        exam = Exam.objects.create(title="T", classe=Classe.objects.get(code="7SN"),
                                   subject=Subject.objects.first(), teacher=teacher)
        png = io.BytesIO()
        Image.new("RGB", (20, 10), "red").save(png, "PNG")
        wb = Workbook()
        ws = wb.active
        ws.append(excel.QUESTION_HEADERS)
        ws.append(["sans image", "a", "b", "", "", "A", 1])
        ws.append(["avec image", "a", "b", "", "", "B", 1])
        png.seek(0)
        ws.add_image(XLImage(png), "I3")
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        with tempfile.TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media):
            n, errors = excel.import_questions(exam, buf)
            self.assertEqual((n, errors), (2, []))
            self.assertFalse(exam.questions.get(text="sans image").image)
            self.assertTrue(exam.questions.get(text="avec image").image.name.endswith(".png"))


class WrittenAnswerTests(TestCase):
    def test_matching_is_lenient(self):
        from .models import written_matches
        self.assertTrue(written_matches("Les Mitochondries", "mitochondries"))
        self.assertTrue(written_matches("l'acrosome", "acrosome"))
        self.assertTrue(written_matches("flagele", "queue | flagelle"))
        self.assertTrue(written_matches("spermatocyte I", "spermatocyte I"))
        self.assertFalse(written_matches("spermatocyte II", "spermatocyte I"))
        self.assertFalse(written_matches("noyau", "acrosome"))
        self.assertFalse(written_matches("", "acrosome"))

    def test_student_writes_answer(self):
        classe = Classe.objects.get(code="7SN")
        teacher = User.objects.create_user("p", password="x", role=User.TEACHER)
        student = User.objects.create_user("s", password="x", role=User.STUDENT, classe=classe)
        exam = Exam.objects.create(title="T", classe=classe, subject=Subject.objects.first(),
                                   teacher=teacher, is_published=True)
        q = Question.objects.create(exam=exam, text="Le n° 3 ?", written_answer="acrosome", points=2)
        q2 = Question.objects.create(exam=exam, text="Le n° 1 ?", written_answer="noyau", points=2)
        self.client.force_login(student)
        self.client.post(reverse("exam_intro", args=[exam.id]))
        r = self.client.get(reverse("take_exam", args=[exam.id]))
        self.assertContains(r, 'class="written-input"')
        r = self.client.post(reverse("save_answer", args=[exam.id]),
                             json.dumps({"question": q.id, "text": "L'Acrosome"}), content_type="application/json")
        self.assertEqual(r.json(), {"ok": True})
        self.client.post(reverse("submit_exam", args=[exam.id]), {f"q_{q2.id}": "centriole"})
        a = Attempt.objects.get(exam=exam, student=student)
        self.assertEqual((a.status, a.score, a.total), (Attempt.SUBMITTED, 2, 4))
        r = self.client.get(reverse("attempt_result", args=[exam.id]))
        self.assertContains(r, "L&#x27;Acrosome")
        self.assertContains(r, "noyau")


class MultiAnswerTests(TestCase):
    def setUp(self):
        classe = Classe.objects.get(code="7MA")
        self.teacher = User.objects.create_user("p", password="x", role=User.TEACHER)
        self.student = User.objects.create_user("s", password="x", role=User.STUDENT, classe=classe)
        self.exam = Exam.objects.create(title="T", classe=classe, subject=Subject.objects.first(),
                                        teacher=self.teacher, is_published=True)

    def _question(self, correct, points=2):
        q = Question.objects.create(exam=self.exam, text=f"q {correct}", correct_answer=correct, points=points)
        for l in "ABCD":
            Choice.objects.create(question=q, letter=l, text=l)
        return q

    def test_points_split_across_correct_answers(self):
        q = self._question("ABD", points=3)
        self.assertTrue(q.is_multi)
        self.assertEqual(q.earned("ABD"), 3)
        self.assertEqual(q.earned("AB"), 2)
        self.assertEqual(q.earned("AC"), 0)  # صحيح واحد وخاطئ واحد
        self.assertEqual(q.earned("C"), 0)
        self.assertEqual(q.clean_selection("ABCD"), "ABCD")  # يمكن اختيار كل الخيارات
        self.assertEqual(q.earned("ABCD"), 2)  # لكن الخيار الخاطئ يُنقص نصيباً
        self.assertTrue(q.is_right("DBA"))
        self.assertFalse(q.is_right("AB"))
        single = self._question("B")
        self.assertFalse(single.is_multi)
        self.assertEqual((single.earned("B"), single.earned("A")), (2, 0))
        self.assertEqual(single.clean_selection("BA"), "A")  # جواب وحيد: خيار واحد

    def test_excel_accepts_several_letters(self):
        self.assertEqual(excel.normalize_letters("A, D"), "AD")
        self.assertEqual(excel.normalize_letters("da"), "AD")
        self.assertEqual(excel.normalize_letters("أ، د"), "AD")
        self.assertEqual(excel.normalize_letters("1;4"), "AD")
        self.assertEqual(excel.normalize_letters("C"), "C")
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.append(excel.QUESTION_HEADERS)
        ws.append(["deux bonnes", "a", "b", "c", "d", "A,D", 2])
        ws.append(["mauvaise", "a", "b", "", "", "A,D", 2])
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        n, errors = excel.import_questions(self.exam, buf)
        self.assertEqual(n, 0)
        self.assertIn("السطر 3", errors[0])
        ws.delete_rows(3)
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        self.assertEqual(excel.import_questions(self.exam, buf), (1, []))
        self.assertEqual(self.exam.questions.get().correct_answer, "AD")

    def test_student_picks_several_answers(self):
        q = self._question("AD", points=2)
        q2 = self._question("BC", points=2)
        self.client.force_login(self.student)
        self.client.post(reverse("exam_intro", args=[self.exam.id]))
        r = self.client.get(reverse("take_exam", args=[self.exam.id]))
        self.assertContains(r, 'type="checkbox"')
        self.assertContains(r, "plusieurs réponses peuvent être justes")
        r = self.client.post(reverse("save_answer", args=[self.exam.id]),
                             json.dumps({"question": q.id, "selected": "DA"}), content_type="application/json")
        self.assertEqual(r.json(), {"ok": True})
        # الإرسال الاحتياطي مع التسليم: عدة قيم لنفس السؤال
        self.client.post(reverse("submit_exam", args=[self.exam.id]), {f"q_{q2.id}": ["B", "C", "D"]})
        a = Attempt.objects.get(exam=self.exam, student=self.student)
        self.assertEqual(a.answers.get(question=q2).selected, "BCD")
        self.assertEqual((a.score, a.total), (3, 4))
        r = self.client.get(reverse("attempt_result", args=[self.exam.id]))
        self.assertContains(r, "1 / 2 ن")

    def test_teacher_form_saves_several_answers(self):
        self.client.force_login(self.teacher)
        r = self.client.post(reverse("question_add", args=[self.exam.id]), {
            "text": "multi", "points": "2", "correct_answer": ["A", "C"],
            "choice_A": "a", "choice_B": "b", "choice_C": "c", "save": "1",
        })
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Question.objects.get(text="multi").correct_answer, "AC")


class VideoTests(TestCase):
    def setUp(self):
        import tempfile
        self.media = tempfile.mkdtemp()
        self.c7 = Classe.objects.get(code="7SN")
        self.c5 = Classe.objects.get(code="5SN")
        self.sci = self.c7.subjects.first()
        self.teacher = User.objects.create_user("prof", password="x", role=User.TEACHER)
        self.teacher.teaching_classes.set([self.c7])
        self.teacher.teaching_subjects.set([self.sci])
        self.s7 = User.objects.create_user("s7", password="x", role=User.STUDENT, classe=self.c7)
        self.s5 = User.objects.create_user("s5", password="x", role=User.STUDENT, classe=self.c5)

    def test_teacher_adds_and_students_see_own_class(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .models import EveningGroup, EveningStudent, Video
        self.client.force_login(self.teacher)
        with self.settings(MEDIA_ROOT=self.media):
            r = self.client.post(reverse("video_new"), {
                "classe": self.c7.id, "subject": self.sci.id, "lesson_number": 2, "lesson": "La reproduction",
                "order": 1, "youtube_url": "https://youtu.be/dQw4w9WgXcQ"})
            self.assertEqual(r.status_code, 302)
            self.client.post(reverse("video_new"), {
                "classe": self.c7.id, "subject": self.sci.id, "lesson_number": 1, "lesson": "La cellule",
                "order": 1, "file": SimpleUploadedFile("a.mp4", b"0123456789", content_type="video/mp4")})
            # بلا رابط ولا ملف: مرفوض
            r = self.client.post(reverse("video_new"), {
                "classe": self.c7.id, "subject": self.sci.id, "lesson_number": 1, "lesson": "x", "order": 1})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(Video.objects.count(), 2)
            yt, f = Video.objects.get(lesson_number=2), Video.objects.get(lesson_number=1)
            self.assertEqual(yt.youtube_id, "dQw4w9WgXcQ")

            self.client.force_login(self.s7)
            r = self.client.get(reverse("videos_home"))
            content = r.content.decode()
            self.assertLess(content.index("La cellule"), content.index("La reproduction"))
            self.assertContains(self.client.get(reverse("video_watch", args=[yt.id])), "youtube-nocookie.com/embed/dQw4w9WgXcQ")
            r = self.client.get(reverse("video_file", args=[f.id]), HTTP_RANGE="bytes=2-5")
            self.assertEqual(r.status_code, 206)
            self.assertEqual(b"".join(r.streaming_content), b"2345")
            self.assertEqual(r["Content-Range"], "bytes 2-5/10")

            self.client.force_login(self.s5)
            self.assertEqual(self.client.get(reverse("video_watch", args=[yt.id])).status_code, 403)
            self.assertNotContains(self.client.get(reverse("videos_home")), "La reproduction")

            # تلميذ الحصص المسائية G1_7SN يرى فيديوهات 7SN
            g = EveningGroup.objects.get_or_create(code="G1_7SN")[0]
            ev = User.objects.create_user("ev", password="x", role=User.STUDENT)
            EveningStudent.objects.create(group=g, matricule="900", full_name="ev", user=ev,
                                          registered_on=datetime.date.today())
            self.client.force_login(ev)
            self.assertEqual(self.client.get(reverse("video_watch", args=[yt.id])).status_code, 200)

            self.client.force_login(self.teacher)
            self.client.post(reverse("video_delete", args=[f.id]))
            self.assertEqual(Video.objects.count(), 1)


class EveningAccountsTests(TestCase):
    def setUp(self):
        import datetime
        from .models import EveningGroup, EveningStudent, evening_school_year
        self.admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        self.g = EveningGroup.objects.get(code="G1_7MA")
        self.st = EveningStudent.objects.create(group=self.g, matricule="501", full_name="سيدي محمد",
                                                guardian_phone="22111111", whatsapp="36111111",
                                                registered_on=datetime.date(2020, 1, 1))
        self.year = evening_school_year()
        self.client.force_login(self.admin)

    def pay(self, **kw):
        data = {"year": self.year, "student": self.st.id, "amount": 1000, "receipt_no": "R1",
                "paid_on": "2026-10-20", "months": ["0", "1", "2"]}
        data.update(kw)
        return self.client.post(reverse("evening_pay", args=[self.g.id]), data)

    def test_split_is_equal_and_sums_to_amount(self):
        from .models import EveningPayment, split_amount
        self.assertEqual(split_amount(3000, 3), [1000, 1000, 1000])
        self.assertEqual(split_amount(1000, 3), [334, 333, 333])
        self.assertEqual(self.pay().status_code, 302)
        p = EveningPayment.objects.get()
        self.assertEqual(p.shares, {0: 334, 1: 333, 2: 333})
        self.assertEqual(sum(p.shares.values()), 1000)

    def test_duplicate_receipt_and_missing_months_rejected(self):
        from .models import EveningPayment
        self.pay()
        resp = self.pay(months=["3"])
        self.assertContains(resp, "مسجّل من قبل")
        resp = self.pay(receipt_no="R2", months=[])
        self.assertContains(resp, "حدد الشهر")
        self.assertEqual(EveningPayment.objects.count(), 1)

    def test_display_page_totals_late_and_receipt(self):
        from .models import EveningPayment
        self.client.post(reverse("evening_account", args=[self.g.id]), {"year": self.year, "monthly_fee": "1500"})
        self.g.refresh_from_db()
        self.assertEqual(self.g.monthly_fee, 1500)
        self.pay(amount=13500, months=[str(i) for i in range(9)], receipt_no="ALL")
        resp = self.client.get(reverse("evening_account", args=[self.g.id]), {"year": self.year})
        self.assertContains(resp, "سيدي محمد")
        self.assertContains(resp, "36111111")
        self.assertContains(resp, "13500")
        self.assertEqual(resp.context["rows"][0]["cells"][8]["amount"], 1500)
        self.assertEqual(resp.context["n_late"], 0)
        xlsx = self.client.get(reverse("evening_account", args=[self.g.id]), {"year": self.year, "export": "xlsx"})
        self.assertEqual(xlsx.status_code, 200)
        p = EveningPayment.objects.get()
        self.assertContains(self.client.get(reverse("evening_receipt", args=[p.id])), "ALL")
        self.client.post(reverse("evening_payment_delete", args=[p.id]))
        self.assertFalse(EveningPayment.objects.exists())

    def test_late_list_for_past_year(self):
        # سنة ماضية: كل الأشهر حلّت، ولم يدفع إلا أكتوبر
        year = self.year - 1
        self.client.post(reverse("evening_account", args=[self.g.id]), {"year": year, "monthly_fee": "1000"})
        self.pay(year=year, amount=1000, months=["0"])
        resp = self.client.get(reverse("evening_late", args=[self.g.id]), {"year": year})
        row = resp.context["rows"][0]
        self.assertEqual(row["unpaid"], list(range(1, 9)))
        self.assertEqual(row["unpaid_amount"], 8000)
        self.assertContains(resp, "wa.me/22236111111?text=")

    def test_admin_only(self):
        sup = User.objects.create_user("sup", password="x", role=User.SUPERVISOR)
        self.client.force_login(sup)
        self.assertEqual(self.client.get(reverse("evening_account", args=[self.g.id])).status_code, 403)
        self.assertEqual(self.client.get(reverse("evening_pay", args=[self.g.id])).status_code, 403)

    def test_manual_month_amounts_and_student_fee(self):
        from .models import EveningPayment
        url = reverse("evening_pay", args=[self.g.id])
        # مبالغ مكتوبة لكل شهر بدون مبلغ إجمالي
        self.client.post(url, {"year": self.year, "student": self.st.id, "receipt_no": "M1",
                               "amt_0": "500", "amt_1": "1500", "amt_2": ""})
        p = EveningPayment.objects.get(receipt_no="M1")
        self.assertEqual((p.amount, p.shares), (2000, {0: 500, 1: 1500}))
        # مجموع لا يساوي المبلغ: يُرفض
        resp = self.client.post(url, {"year": self.year, "student": self.st.id, "receipt_no": "M2",
                                      "amount": "3000", "amt_3": "1000"})
        self.assertContains(resp, "لا يساوي")
        # رسوم خاصة بالتلميذ تغلب رسوم القسم
        self.g.monthly_fee = 1000
        self.g.save()
        self.client.post(url, {"year": self.year, "student": self.st.id, "student_fee": "2500", "set_fee": "1"})
        self.st.refresh_from_db()
        self.assertEqual(self.st.fee, 2500)
        resp = self.client.get(reverse("evening_account", args=[self.g.id]), {"year": self.year - 1})
        self.assertEqual(resp.context["rows"][0]["fee"], 2500)
        self.client.post(url, {"year": self.year, "student": self.st.id, "student_fee": "", "set_fee": "1"})
        self.st.refresh_from_db()
        self.assertEqual(self.st.fee, 1000)

    def test_cancel_month_and_special_month_fee(self):
        from .models import EveningMonthFee
        year = self.year - 1  # سنة ماضية: كل الأشهر حلّت
        self.g.monthly_fee = 1000
        self.g.save()
        url = reverse("evening_pay", args=[self.g.id])
        # أكتوبر ملغى، نوفمبر بـ 600 بدل 1000
        self.client.post(url, {"year": year, "student": self.st.id, "set_months": "1",
                               "off_0": "1", "due_1": "600", "due_2": ""})
        self.assertEqual(EveningMonthFee.objects.count(), 2)
        self.pay(year=year, amount=600, months=["1"], receipt_no="S1")
        resp = self.client.get(reverse("evening_account", args=[self.g.id]), {"year": year})
        row = resp.context["rows"][0]
        self.assertEqual(row["cells"][0]["state"], "off")
        self.assertEqual(row["cells"][1]["state"], "full")
        self.assertEqual(row["expected"], 600 + 7 * 1000)
        self.assertEqual(row["unpaid"], list(range(2, 9)))
        self.assertContains(resp, "ملغى")
        # إلغاء الأشهر الخاصة يعيد الرسوم المعتادة
        self.client.post(url, {"year": year, "student": self.st.id, "set_months": "1"})
        self.assertFalse(EveningMonthFee.objects.exists())


class GradesTests(TestCase):
    def setUp(self):
        from .models import Section
        self.admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        self.sec = Section.objects.get(code="7MA1")
        self.other = Section.objects.get(code="1AS1")
        self.a = User.objects.create_user("701", password="x", role=User.STUDENT, matricule="701",
                                          full_name="أحمد", section=self.sec)
        self.b = User.objects.create_user("702", password="x", role=User.STUDENT, matricule="702",
                                          full_name="مريم", section=self.sec)

    def url(self, subject="MATH"):
        from .models import GradeAssessment
        return reverse("grades_entry", args=[self.sec.id, GradeAssessment.objects.get(name="اختبار 1").id, subject])

    def test_subjects_per_level(self):
        from .models import grade_subjects
        self.assertEqual(len(grade_subjects("1AS")), 9)
        self.assertEqual(len(grade_subjects("2AS")), 10)
        self.assertEqual(len(grade_subjects("4AS")), 9)
        self.assertEqual(len(grade_subjects("5MA")), 9)
        self.assertEqual(len(grade_subjects("7SN")), 7)
        self.assertIn(("PHILO", "الفلسفة"), grade_subjects("6SN"))

    def test_enter_edit_and_validate(self):
        from .models import Grade
        self.client.force_login(self.admin)
        resp = self.client.get(self.url())
        self.assertContains(resp, "أحمد")
        self.assertContains(resp, "701")
        # أكثر من 20: لا يُحفظ شيء
        resp = self.client.post(self.url(), {f"s_{self.a.id}": "21", f"n_{self.a.id}": "",
                                             f"s_{self.b.id}": "12", f"n_{self.b.id}": ""})
        self.assertContains(resp, "لم يُحفظ شيء")
        self.assertFalse(Grade.objects.exists())
        # تلميذ بلا نتيجة، وآخر بنتيجة وملاحظة
        self.client.post(self.url(), {f"s_{self.a.id}": "", f"n_{self.a.id}": "",
                                      f"s_{self.b.id}": "12,5", f"n_{self.b.id}": "ممتاز"})
        g = Grade.objects.get()
        self.assertEqual((g.student, str(g.score), g.note, g.section), (self.b, "12.50", "ممتاز", self.sec))
        # تعديل سطر واحد: السطر المقفل (غير المرسل) لا يتغيّر
        self.client.post(self.url(), {f"s_{self.a.id}": "15", f"n_{self.a.id}": ""})
        self.assertEqual(Grade.objects.count(), 2)
        self.assertEqual(str(Grade.objects.get(student=self.b).score), "12.50")
        # المادة تظهر مُدخلة في صفحة القسم
        resp = self.client.get(reverse("grades_section", args=[self.sec.id]))
        self.assertContains(resp, "✓ أُدخلت (2 / 2)")
        self.assertEqual(resp.context["n_done"], 1)

    def test_access(self):
        from .models import Classe
        sup = User.objects.create_user("sup", password="x", role=User.SUPERVISOR)
        sup.supervised_sections.add(self.other)
        self.client.force_login(sup)
        self.assertEqual(self.client.get(self.url()).status_code, 403)
        self.assertEqual(self.client.get(reverse("grades_section", args=[self.other.id])).status_code, 200)
        prof = User.objects.create_user("prof", password="x", role=User.TEACHER)
        prof.teaching_classes.add(Classe.objects.get(code="7MA"))
        self.client.force_login(prof)
        self.assertEqual(self.client.get(self.url()).status_code, 200)
        self.assertEqual(self.client.get(self.url("HG")).status_code, 403)  # لا تاريخ في 7MA
        st = User.objects.get(username="701")
        self.client.force_login(st)
        self.assertNotEqual(self.client.get(reverse("grades_home")).status_code, 200)

    def test_excel_export(self):
        from openpyxl import load_workbook
        from .models import Grade, GradeAssessment
        a = GradeAssessment.objects.get(name="اختبار 1")
        Grade.objects.create(assessment=a, student=self.a, section=self.sec, subject="MATH", score=14)
        Grade.objects.create(assessment=a, student=self.a, section=self.sec, subject="AR", score=10, note="حسن")
        Grade.objects.create(assessment=a, student=self.b, section=self.sec, subject="MATH", score=16)
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("grades_export", args=[self.sec.id]), {"a": a.id})
        wb = load_workbook(io.BytesIO(resp.content))
        self.assertEqual(len(wb.sheetnames), 1 + 7)
        ws = wb["كل المواد"]
        head = [c.value for c in ws[2]]
        self.assertEqual(head[:4], ["#", "رقم القيد", "اسم التلميذ", "اللغة العربية"])
        first = {h: c.value for h, c in zip(head, ws[3])}
        self.assertEqual((first["الرياضيات"], first["المعدل"], first["الترتيب"]), (14, 12, 2))
        second = {h: c.value for h, c in zip(head, ws[4])}
        self.assertEqual((second["المعدل"], second["الترتيب"]), (16, 1))
        self.assertEqual(wb["اللغة العربية"]["E3"].value, "حسن")

    def test_print_sheet(self):
        from .models import GradeAssessment
        a = GradeAssessment.objects.get(name="اختبار 1")
        self.client.force_login(self.admin)
        url = reverse("grades_sheet", args=[self.sec.id])
        one = self.client.get(url, {"a": a.id, "subject": "MATH"})
        self.assertContains(one, "الرياضيات")
        self.assertContains(one, "702")
        self.assertContains(one, 'class="page"', count=1)
        self.assertContains(self.client.get(url, {"a": a.id}), 'class="page"', count=7)
        self.assertEqual(self.client.get(url, {"a": a.id, "subject": "HG"}).status_code, 403)

    def test_print_all_sections(self):
        from .models import Grade, GradeAssessment
        a = GradeAssessment.objects.get(name="اختبار 1")
        User.objects.create_user("101", password="x", role=User.STUDENT, matricule="101", full_name="سالم",
                                 section=self.other)
        Grade.objects.create(assessment=a, student=self.a, section=self.sec, subject="MATH", score=14)
        Grade.objects.create(assessment=a, student=self.a, section=self.sec, subject="AR", score=9)
        Grade.objects.create(assessment=a, student=self.b, section=self.sec, subject="MATH", score=16.5)
        self.client.force_login(self.admin)
        url = reverse("grades_print")
        resp = self.client.get(url, {"a": a.id})
        self.assertEqual(len(resp.context["pages"]), 2)  # الأقسام التي فيها تلاميذ فقط
        self.assertContains(resp, 'class="page"', count=2)
        page = next(p for p in resp.context["pages"] if p["section"] == self.sec)
        self.assertEqual([(r["avg"], r["rank"]) for r in page["rows"]], [(11.5, 2), (16.5, 1)])
        self.assertContains(resp, "16.5")
        self.assertContains(resp, "سالم")
        level = self.client.get(url, {"a": a.id, "level": "7MA"})
        self.assertEqual([p["section"] for p in level.context["pages"]], [self.sec])
        one = self.client.get(url, {"a": a.id, "section": self.other.id})
        self.assertNotContains(one, "أحمد")
        # المراقب يرى أقسامه فقط
        sup = User.objects.create_user("sup", password="x", role=User.SUPERVISOR)
        sup.supervised_sections.add(self.other)
        self.client.force_login(sup)
        self.assertEqual([p["section"] for p in self.client.get(url).context["pages"]], [self.other])
        self.assertEqual(self.client.get(url, {"section": self.sec.id}).status_code, 403)

    def test_whatsapp_messages(self):
        from urllib.parse import unquote
        from .models import Grade, GradeAssessment
        a = GradeAssessment.objects.get(name="اختبار 1")
        self.a.guardian_phone2 = "36123456"
        self.a.save()
        Grade.objects.create(assessment=a, student=self.a, section=self.sec, subject="MATH", score=14.5)
        Grade.objects.create(assessment=a, student=self.b, section=self.sec, subject="MATH", score=9)
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("grades_whatsapp", args=[self.sec.id]), {"a": a.id})
        rows = resp.context["rows"]
        first = rows[0]
        self.assertTrue(first["link"].startswith("https://wa.me/22236123456?text="))
        text = unquote(first["link"].split("text=")[1])
        self.assertIn("نتائج اختبار 1 للتلميذ(ة): أحمد", text)
        self.assertIn("القسم: 7MA1", text)
        self.assertIn("الرياضيات: 14.5 / 20", text)
        self.assertIn("مسؤول الشؤون الطلابية: محمد اسحاق", text)
        self.assertEqual(rows[1]["link"], "")  # مريم بلا رقم
        self.assertEqual(resp.context["n_ready"], 1)


class GuardiansTests(TestCase):
    def setUp(self):
        from .models import Section
        self.admin = User.objects.create_user("adm", password="x", role=User.ADMIN)
        c1 = Classe.objects.get(code="1AS")
        sec = Section.objects.filter(classe=c1).first() or Section.objects.create(classe=c1, code="1AS1")

        def st(m, name, phone="", wa=""):
            return User.objects.create_user(m, password="x", role=User.STUDENT, section=sec, matricule=m,
                                            full_name=name, guardian_phone=phone, guardian_phone2=wa)
        # إخوة برقمين، وأخ ثالث برقم واحد (بصيغة +222)
        self.a = st("101", "احمد محمد سالم", "22334455", "44556677")
        self.b = st("102", "فاطمة محمد سالم", "22 33 44 55", "44556677")
        self.c = st("103", "سيد محمد سالم", "+222 22334455")
        # اسم الأب نفسه برقم مختلف: احتمال فقط
        self.d = st("104", "مريم بنت محمد سالم", "36000000")
        self.e = st("105", "علي عبد الله", "47000000")
        self.f = st("106", "خديجة احمدو", "")
        self.client.login(username="adm", password="x")

    def test_suggestions(self):
        from . import guardians
        data = guardians.build_suggestions()
        self.assertEqual(len(data["groups"]), 1)
        g = data["groups"][0]
        shared = {m["s"].matricule: m["shared"] for m in g["members"]}
        self.assertEqual(shared, {"101": 2, "102": 2, "103": 1})
        self.assertEqual(g["level"], "جيد")
        self.assertEqual([s.matricule for s in data["singles"]], ["104", "105"])
        self.assertTrue(data["singles"][0].in_names)
        self.assertEqual([s.matricule for s in data["nonumber"]], ["106"])
        self.assertEqual(len(data["names"]), 1)
        self.assertEqual({m["s"].matricule for m in data["names"][0]["members"]}, {"101", "102", "103", "104"})
        for tab in guardians.TABS:
            self.assertEqual(self.client.get(reverse("guardians_home") + f"?tab={tab}").status_code, 200)
        self.assertEqual(self.client.get(reverse("guardians_export")).status_code, 200)

    def test_confirm_split_merge(self):
        from .models import Guardian
        url = reverse("guardians_confirm")
        self.client.post(url, {"students": [self.a.id, self.b.id], "name": "محمد سالم"})
        g = Guardian.objects.get()
        self.assertEqual(g.phone, "22334455")
        self.assertEqual(set(g.students.values_list("matricule", flat=True)), {"101", "102"})
        # الثالث لم يؤكَّد فيبقى مقترحا للإضافة إلى الوكيل نفسه
        r = self.client.get(reverse("guardians_home"))
        self.assertContains(r, "الإضافة تكون إليه")
        self.client.post(reverse("guardians_singles"), {"skip_names": "1"})
        self.assertFalse(User.objects.get(pk=self.d.pk).guardian_id)
        self.assertTrue(User.objects.get(pk=self.e.pk).guardian_id)
        upd = reverse("guardian_update", args=[g.id])
        self.client.post(upd, {"action": "merge", "matricule": "105"})
        self.assertEqual(Guardian.objects.count(), 1)
        self.assertEqual(g.students.count(), 3)
        self.client.post(upd, {"action": "remove", "student": self.e.id})
        self.client.post(upd, {"action": "add", "matricule": "103"})
        self.assertEqual(set(g.students.values_list("matricule", flat=True)), {"101", "102", "103"})
        self.client.post(upd, {"action": "delete"})
        self.assertFalse(Guardian.objects.exists())

    def test_admin_only(self):
        User.objects.create_user("t", password="x", role=User.TEACHER)
        self.client.login(username="t", password="x")
        self.assertNotEqual(self.client.get(reverse("guardians_home")).status_code, 200)


class GuardianAccountsTests(TestCase):
    def setUp(self):
        from .models import Guardian, Section, StudentNote, StudentAttendance, Grade, GradeAssessment
        self.admin = User.objects.create_user("adm", password="x", role=User.ADMIN)
        c1 = Classe.objects.get(code="1AS")
        sec = Section.objects.filter(classe=c1).first() or Section.objects.create(classe=c1, code="1AS1")
        self.g = Guardian.objects.create(name="محمد سالم", whatsapp="44556677")
        self.a = User.objects.create_user("101", password="x", role=User.STUDENT, section=sec, matricule="101",
                                          full_name="احمد محمد سالم", guardian_phone2="44556677", guardian=self.g)
        self.b = User.objects.create_user("102", password="x", role=User.STUDENT, section=sec, matricule="102",
                                          full_name="فاطمة محمد سالم", guardian_phone2="36363636", guardian=self.g)
        self.other = User.objects.create_user("103", password="x", role=User.STUDENT, section=sec, matricule="103")
        StudentNote.objects.create(student=self.a, date=datetime.date.today(), text="ملاحظة عامة جيدة")
        StudentAttendance.objects.create(student=self.a, date=datetime.date.today(), session=1, status="A")
        Grade.objects.create(assessment=GradeAssessment.objects.first() or GradeAssessment.objects.create(name="اختبار 1"),
                             student=self.a, section=sec, subject="MATH", score=15)
        self.client.login(username="adm", password="x")

    def test_create_send_and_parent_view(self):
        self.client.post(reverse("guardian_accounts_create"))
        self.g.refresh_from_db()
        self.assertEqual(self.g.user.username, "44556677")
        self.assertRegex(self.g.pin, r"^\d{4}$")
        r = self.client.get(reverse("guardian_accounts"))
        self.assertContains(r, "رقم القيد: 101")
        self.assertContains(r, "أرقام الواتساب مختلفة")
        self.assertContains(r, "https://wa.me/22244556677?text=")
        self.client.post(reverse("guardian_account_update", args=[self.g.id]), {"action": "sent"},
                         HTTP_X_REQUESTED_WITH="fetch")
        self.g.refresh_from_db()
        self.assertIsNotNone(self.g.sent_at)
        # الوكيل يدخل برقمه ورمزه ويرى أبناءه فقط
        self.client.logout()
        self.assertTrue(self.client.login(username="44556677", password=self.g.pin))
        r = self.client.get(reverse("home"), follow=True)
        self.assertContains(r, "احمد محمد سالم")
        self.assertContains(r, "فاطمة محمد سالم")
        r = self.client.get(reverse("parent_child", args=[self.a.id]))
        self.assertContains(r, "ملاحظة عامة جيدة")
        self.assertContains(r, "غائب")
        self.assertEqual(self.client.get(reverse("parent_child", args=[self.other.id])).status_code, 404)
        self.assertNotEqual(self.client.get(reverse("guardians_home")).status_code, 200)

    def test_change_number_and_lockout(self):
        self.client.post(reverse("guardian_accounts_create"))
        self.client.post(reverse("guardian_account_update", args=[self.g.id]), {"action": "number", "number": "36363636"})
        self.g.refresh_from_db()
        self.assertEqual(self.g.user.username, "36363636")
        self.client.logout()
        for _ in range(5):
            self.client.post(reverse("login"), {"username": "36363636", "password": "wrong"})
        r = self.client.post(reverse("login"), {"username": "36363636", "password": self.g.pin})
        self.assertContains(r, "أُوقف الدخول")

    def test_cancel_guardian_deletes_account(self):
        from .models import Guardian
        self.client.post(reverse("guardian_accounts_create"))
        uid = Guardian.objects.get().user_id
        self.client.post(reverse("guardian_update", args=[self.g.id]), {"action": "delete"})
        self.assertFalse(User.objects.filter(pk=uid).exists())


class GuardianAccountsMigrationTests(TestCase):
    def test_migration_function_creates_accounts(self):
        import importlib
        from django.apps import apps
        from .models import Guardian
        mig = importlib.import_module("quiz.migrations.0032_create_guardian_accounts")
        g = Guardian.objects.create(whatsapp="+222 44 55 66 77")
        User.objects.create_user("101", password="x", role=User.STUDENT, matricule="101", guardian=g)
        mig.create_accounts(apps, None)
        g.refresh_from_db()
        self.assertEqual(g.user.username, "44556677")
        self.assertTrue(g.user.check_password(g.pin))


class GuardianAccountsSearchTests(GuardianAccountsTests):
    def test_search(self):
        from .models import Guardian
        other = Guardian.objects.create(name="آخر", whatsapp="22002200")
        User.objects.filter(pk=self.other.pk).update(guardian=other)
        self.client.post(reverse("guardian_accounts_create"))
        url = reverse("guardian_accounts")
        r = self.client.get(url, {"q": "101"})
        self.assertContains(r, "احمد محمد سالم")
        self.assertNotContains(r, "22002200")
        r = self.client.get(url, {"q": "فاطمة"})
        self.assertContains(r, "44556677")
        self.assertEqual(len(r.context["rows"]), 1)


class ParentAllAssessmentsTests(TestCase):
    def test_all_assessments_listed(self):
        from .models import Grade, GradeAssessment, Guardian
        g = Guardian.objects.create(whatsapp="44556677")
        st = User.objects.create_user("101", password="x", role=User.STUDENT, matricule="101", guardian=g,
                                      classe=Classe.objects.get(code="1AS"))
        a1 = GradeAssessment.objects.first() or GradeAssessment.objects.create(name="اختبار 1")
        a2 = GradeAssessment.objects.create(name="اختبار 2", order=9)
        a3 = GradeAssessment.objects.create(name="اختبار 3", order=10)
        Grade.objects.create(assessment=a1, student=st, subject="MATH", score=14)
        Grade.objects.create(assessment=a2, student=st, subject="SN", score=11)
        g.user = User.objects.create_user("44556677", password="1234", role=User.GUARDIAN)
        g.save()
        self.client.login(username="44556677", password="1234")
        r = self.client.get(reverse("parent_child", args=[st.id]))
        self.assertContains(r, a1.name)
        self.assertContains(r, "اختبار 2")
        self.assertContains(r, "اختبار 3")
        self.assertNotContains(r, "المعدل")
        rows = {x["name"]: x["cells"] for x in r.context["grade_rows"]}
        self.assertEqual(rows["الرياضيات"][:3], [14, None, None])


class EveningUpdateTests(TestCase):
    def setUp(self):
        import datetime
        from .models import EveningGroup, EveningPayment, EveningStudent
        self.admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        self.g7sn = EveningGroup.objects.get(code="G1_7SN")
        self.g7sn.monthly_fee = 3000
        self.g7sn.save()
        mk = lambda **kw: EveningStudent.objects.create(registered_on=datetime.date(2026, 10, 15), **kw)
        self.a = mk(group=self.g7sn, matricule="51", full_name="خديجة سيد الطاهر", guardian_phone="37673730", whatsapp="37673730")
        self.a.ensure_account()
        # أختان بنفس الهاتف: الاسم هو الذي يفرّق بينهما
        self.b = mk(group=self.g7sn, matricule="52", full_name="صفية احمد محمود", guardian_phone="36303103")
        self.c = mk(group=self.g7sn, matricule="53", full_name="احمد شريف بويه", guardian_phone="36303103")
        self.d = mk(group=self.g7sn, matricule="54", full_name="تلميذ غائب عن اللائحة", guardian_phone="11112222")
        self.e = mk(group=self.g7sn, matricule="55", full_name="محمد الامين محمد", guardian_phone="49729217")
        EveningPayment.objects.create(student=self.a, year=2026, amount=3000, receipt_no="R1", months="0")
        self.client.force_login(self.admin)

    def test_preview_then_apply_keeps_payments_and_renames_group(self):
        from .models import EveningGroup, EveningStudent
        text = ("2055\tخديجة سيد الطاهر\t7SNCS\t37673730\t💬 37673730\n"
                "2056\tصفية احمد محمود\t7SNCS\t36303103\t💬 36303103\n"
                "2058\tاحمد شريف بوية\t7SNCS\t36303103\t💬 36303103\n"
                "2057\tمحمد الأمين محمد عبدي\t7SNCS\t49729217\t💬 27705983\n"
                "2090\tمحمد سيد محمد حوي\t7SNCS\t\t\n")
        resp = self.client.post(reverse("evening_update"), {"text": text})
        self.assertRedirects(resp, reverse("evening_update"))
        resp = self.client.get(reverse("evening_update"))
        self.assertContains(resp, "G1_7SN")
        self.assertContains(resp, "تلميذ غائب عن اللائحة")
        items = resp.context["items"]
        self.assertEqual([it["student"] and it["student"].id for it in items], [self.a.id, self.b.id, self.c.id, self.e.id, None])
        data = {"step": "apply", "deactivate": [str(self.d.id)]}
        for it in items:
            data[f"row_{it['i']}"] = str(it["student"].id) if it["student"] else "new"
        self.client.post(reverse("evening_update"), data)
        self.a.refresh_from_db()
        self.assertEqual((self.a.matricule, self.a.group.code), ("2055", "7SNCS"))
        self.assertEqual(self.a.group_id, self.g7sn.id)  # القسم نفسه أُعيدت تسميته فبقيت رسومه
        self.assertEqual(self.a.payments.count(), 1)
        self.assertEqual(self.a.user.username, "2055")
        self.assertTrue(self.a.user.check_password("2055"))
        self.c.refresh_from_db()
        self.assertEqual((self.c.matricule, self.c.full_name), ("2058", "احمد شريف بوية"))
        self.e.refresh_from_db()
        self.assertEqual((self.e.matricule, self.e.whatsapp), ("2057", "27705983"))
        self.assertTrue(EveningStudent.objects.filter(matricule="2090", group=self.g7sn).exists())
        self.d.refresh_from_db()
        self.assertFalse(self.d.is_active)
        self.assertFalse(EveningGroup.objects.filter(code="G1_7SN").exists())

    def test_nothing_changes_before_confirm(self):
        self.client.post(reverse("evening_update"), {"text": "2055\tخديجة سيد الطاهر\t7SNCS\t37673730\t37673730"})
        self.client.get(reverse("evening_update"))
        self.a.refresh_from_db()
        self.assertEqual(self.a.matricule, "51")

    def test_video_class_from_new_group_codes(self):
        from .models import EveningGroup, EveningStudent, Video
        g = EveningGroup.objects.create(code="5MAFOR")
        st = EveningStudent.objects.create(group=g, matricule="2031", full_name="س")
        u = st.ensure_account()
        self.assertEqual([c.code for c in Video.classes_for_student(u)], ["5MA"])


class EveningBulkReceiptsTests(TestCase):
    def setUp(self):
        import datetime
        from .models import EveningGroup, EveningPayment, EveningStudent
        self.admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        self.g = EveningGroup.objects.create(code="4ASCS", monthly_fee=3000)
        mk = lambda m, n: EveningStudent.objects.create(group=self.g, matricule=m, full_name=n,
                                                        registered_on=datetime.date(2026, 10, 15))
        self.a, self.b, self.c = mk("2024", "نهلة اسويدات"), mk("2001", "محمد فال امعيليم"), mk("2015", "فاطمة احمدو")
        self.d = mk("2009", "محمد سيدي محمد عبد الدائم")
        EveningPayment.objects.create(student=self.c, year=2026, amount=3000, receipt_no="3706", months="1",
                                      paid_on=datetime.date(2026, 11, 6))
        EveningPayment.objects.create(student=self.c, year=2026, amount=3000, receipt_no="3600", months="0")
        self.client.force_login(self.admin)

    def test_check_then_record_missing(self):
        from .models import EveningPayment
        url = reverse("evening_pay_bulk", args=[self.g.id]) + "?year=2026"
        text = ("06/11/2026\t\t3706\t3 000\t2015\tفاطمة احمدو\t4ASCS\n"
                "25/11/2026\t\t3713\t6 000\t2001\tمحمد فال امعيليم\t4ASCS\n"
                "02/12/2026\t\t3716\t6 000\t2009\tمحمد سيدي محمد عبد الدائم\t4ASCS\n"
                "09/12/2026\t\t3723\t3 000\t2024\tنهلة اسويدات\t4ASCS\n"
                "16/02/2026\t\t3727\t3 000\t2024\tنهلة اسويدات\t4ASCS\n"
                "تحقق من هذ جميع الدفعات\n")
        self.client.post(url, {"text": text, "year": "2026"})
        resp = self.client.get(url)
        rows = {r["receipt"]: r for r in resp.context["rows"]}
        self.assertEqual(rows["3723"]["name"], "نهلة اسويدات")
        self.assertIsNotNone(rows["3706"]["recorded"])
        self.assertEqual(rows["3706"]["diffs"], [])
        self.assertEqual(rows["3713"]["months"], [1, 2])
        self.assertEqual(rows["3723"]["months"], [2])
        self.assertEqual(rows["3716"]["months"], [1, 2])
        self.assertEqual(rows["3727"]["months"], [])
        self.assertEqual([p.receipt_no for p in resp.context["not_listed"]], ["3600"])
        self.client.post(url, {"step": "apply", "year": "2026", "m_2_1": "full", "m_2_2": "full", "m_4_2": "full",
                               "date_5": "2026-12-16", "m_5_3": "half", "skip_3": "1"})
        self.assertEqual(EveningPayment.objects.get(receipt_no="3713").shares, {1: 3000, 2: 3000})
        p = EveningPayment.objects.get(receipt_no="3723")
        self.assertEqual((p.student_id, p.shares, str(p.paid_on)), (self.a.id, {2: 3000}, "2026-12-09"))
        p27 = EveningPayment.objects.get(receipt_no="3727")
        self.assertEqual((str(p27.paid_on), p27.shares), ("2026-12-16", {3: 3000}))
        self.assertEqual(EveningPayment.objects.count(), 5)

    def test_suggest_half_months(self):
        import datetime
        from .evening_accounts import _month_due, _plan_shares, _suggest_plan
        dues = _month_due(4000, {}, 9, True)  # باكالوريا: أكتوبر 2000
        plan, left = _suggest_plan(24000, dues, 0, datetime.date(2026, 10, 9), set())
        self.assertEqual((plan, left), ({0: "full", 1: "full", 2: "full", 3: "full", 4: "full", 5: "full", 6: "half"}, 0))
        plan, left = _suggest_plan(3000, _month_due(3000, {}, 9, True), 1, datetime.date(2026, 11, 11), set())
        self.assertEqual(plan, {1: "full"})
        self.assertEqual(_plan_shares(4500, {0: "full", 1: "full"}, _month_due(3000, {}, 9, True)), {0: 1500, 1: 3000})
        self.assertEqual(_plan_shares(1500, {2: "half"}, _month_due(3000, {}, 9, False)), {2: 1500})


class EveningCalendarMonthsTests(TestCase):
    def test_calendar_months_and_half_first_month(self):
        import datetime
        from .evening_accounts import _month_due, _periods
        from .models import EveningGroup
        p = _periods(2026)
        self.assertEqual((p[2]["name"], p[2]["start"], p[2]["range"]), ("ديسمبر", datetime.date(2026, 12, 1), "01/12–31/12"))
        self.assertEqual(p[3]["range"], "01/01–31/01")
        self.assertTrue(EveningGroup.objects.create(code="7SNCS").half_first_month)
        self.assertFalse(EveningGroup.objects.create(code="4ASCS").half_first_month)
        self.assertEqual(_month_due(3000, {}, 3, True), [1500, 3000, 3000])
        self.assertEqual(_month_due(3000, {0: 0}, 2, True), [0, 3000])


class EveningWithdrawalTests(TestCase):
    def test_withdraw_hides_from_roll_keeps_accounts(self):
        import datetime
        from .evening_accounts import _account_rows
        from .models import EveningGroup, EveningPayment, EveningStudent
        admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        g = EveningGroup.objects.create(code="4ASCS", monthly_fee=3000)
        st = EveningStudent.objects.create(group=g, matricule="2000", full_name="زيدان",
                                           registered_on=datetime.date(2026, 10, 1))
        EveningPayment.objects.create(student=st, year=2026, amount=3000, receipt_no="3701", months="1")
        self.client.force_login(admin)
        url = reverse("evening_pay", args=[g.id]) + "?year=2026"
        self.client.post(url, {"year": "2026", "student": st.id, "withdraw": "1", "withdrawn_on": "2026-11-20",
                               "refunded": "1", "refund_amount": "1500", "refund_note": "سافر"})
        st.refresh_from_db()
        self.assertEqual((st.is_active, str(st.withdrawn_on), st.refund_amount), (False, "2026-11-20", 1500))
        self.client.get(url)  # يستهلك رسالة النجاح
        self.assertNotContains(self.client.get(reverse("evening_roll", args=[g.id])), "زيدان")
        resp = self.client.get(reverse("evening_account", args=[g.id]) + "?year=2026")
        self.assertContains(resp, "منسحب 20/11")
        _p, rows, _t = _account_rows(g, 2026)
        self.assertEqual(rows[0]["unpaid"], [0])  # أكتوبر فقط؛ لا أشهر بعد الانسحاب
        self.assertContains(self.client.get(url + f"&student={st.id}"), "أُرجع له")
        self.client.post(url, {"year": "2026", "student": st.id, "unwithdraw": "1"})
        st.refresh_from_db()
        self.assertTrue(st.is_active)
        self.assertIsNone(st.withdrawn_on)


class EveningPaymentEditTests(TestCase):
    def test_edit_payment(self):
        import datetime
        from .models import EveningGroup, EveningPayment, EveningStudent
        admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        g = EveningGroup.objects.create(code="4ASCS", monthly_fee=3000)
        a = EveningStudent.objects.create(group=g, matricule="2000", full_name="أ")
        b = EveningStudent.objects.create(group=g, matricule="2001", full_name="ب")
        p = EveningPayment.objects.create(student=a, year=2026, amount=3000, receipt_no="3713", months="2",
                                          paid_on=datetime.date(2026, 11, 25))
        EveningPayment.objects.create(student=a, year=2026, amount=3000, receipt_no="3714", months="1")
        self.client.force_login(admin)
        url = reverse("evening_payment_edit", args=[p.id])
        self.assertContains(self.client.get(url), "3713")
        self.client.post(url, {"student": b.id, "receipt_no": "3714", "paid_on": "2026-11-25", "amt_1": "3000"})
        p.refresh_from_db()
        self.assertEqual(p.receipt_no, "3713")  # رقم مكرر: لم يتغيّر شيء
        self.client.post(url, {"student": b.id, "receipt_no": "3713", "paid_on": "2026-11-26",
                               "amt_1": "3000", "amt_2": "3000", "note": "شهران"})
        p.refresh_from_db()
        self.assertEqual((p.student_id, p.amount, p.shares, str(p.paid_on), p.note),
                         (b.id, 6000, {1: 3000, 2: 3000}, "2026-11-26", "شهران"))


class EveningFreeStudentTests(TestCase):
    def test_free_student_owes_nothing(self):
        import datetime
        from .evening_accounts import _account_rows
        from .models import EveningGroup, EveningStudent
        admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        g = EveningGroup.objects.create(code="4ASCS", monthly_fee=3000)
        st = EveningStudent.objects.create(group=g, matricule="2000", full_name="زيدان",
                                           registered_on=datetime.date(2026, 10, 1))
        self.client.force_login(admin)
        url = reverse("evening_pay", args=[g.id]) + "?year=2026"
        self.client.post(url, {"year": "2026", "student": st.id, "set_free": "1", "free_by": "teacher",
                               "free_note": "الأستاذ فاضل"})
        st.refresh_from_db()
        self.assertEqual(st.free_by, "teacher")
        _p, rows, _t = _account_rows(g, 2026)
        self.assertEqual((rows[0]["unpaid"], rows[0]["expected"]), ([], 0))
        self.assertContains(self.client.get(reverse("evening_account", args=[g.id]) + "?year=2026"), "مجاني من طرف الأستاذ")
        self.assertNotContains(self.client.get(reverse("evening_late", args=[g.id]) + "?year=2026"), "زيدان")


class EveningReceiptSearchTests(TestCase):
    def test_search_all_groups(self):
        from .models import EveningGroup, EveningPayment, EveningStudent
        admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        g = EveningGroup.objects.create(code="7SNCS")
        st = EveningStudent.objects.create(group=g, matricule="2080", full_name="محمد محمود اعل أوبك")
        EveningPayment.objects.create(student=st, year=2025, amount=6000, receipt_no="3757", months="1,2")
        self.client.force_login(admin)
        url = reverse("evening_receipt_search")
        resp = self.client.get(url, {"q": "3757"})
        self.assertContains(resp, "محمد محمود اعل أوبك")
        self.assertContains(resp, "2025-2026")
        self.assertContains(self.client.get(url, {"q": "9999"}), "لم يُسجَّل")


class EveningStudentPurgeTests(TestCase):
    def test_purge_student_payments_and_account(self):
        from .models import EveningGroup, EveningPayment, EveningStudent
        admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        g = EveningGroup.objects.create(code="7SNCS")
        st = EveningStudent.objects.create(group=g, matricule="2080", full_name="مكرر")
        u = st.ensure_account()
        EveningPayment.objects.create(student=st, year=2026, amount=6000, receipt_no="3757", months="1,2")
        self.client.force_login(admin)
        url = reverse("evening_student_purge", args=[st.id])
        self.client.post(url, {"confirm": "999"})
        self.assertTrue(EveningStudent.objects.filter(pk=st.pk).exists())
        self.client.post(url, {"confirm": "2080"})
        self.assertFalse(EveningStudent.objects.filter(pk=st.pk).exists())
        self.assertFalse(EveningPayment.objects.filter(receipt_no="3757").exists())
        self.assertFalse(User.objects.filter(pk=u.pk).exists())


class TuitionTests(TestCase):
    def setUp(self):
        from .models import Guardian, Section
        self.admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        s4 = Section.objects.get(code="4AS1")
        s7 = Section.objects.get(code="7SN1")
        mk = lambda m, n, s: User.objects.create_user(m, password="x", role=User.STUDENT, matricule=m, full_name=n,
                                                      section=s)
        self.a = mk("1006", "نهلة اسويدات", s4)
        self.b = mk("1003", "دنيا محمد الوداني", s7)
        self.c = mk("1050", "محمد سيدي مولود", s4)
        self.g = Guardian.objects.create(name="وكيل")
        self.g.user = User.objects.create_user("22222222", password="x", role=User.GUARDIAN)
        self.g.save()
        self.c.guardian = self.g
        self.c.save()
        self.client.force_login(self.admin)

    def test_fees_seeded(self):
        from .models import TuitionFee
        fees = {f.classe.code: f.amount for f in TuitionFee.objects.select_related("classe")}
        self.assertEqual((fees["6AF"], fees["1AS"], fees["4AS"], fees["7SN"]), (35000, 35000, 40000, 49000))

    def test_parse_and_import_with_inferred_discount(self):
        from .models import TuitionAccount, TuitionPayment
        url = reverse("tuition_bulk") + "?year=2026"
        text = ("CtrlDate\t\tReçu\tMont2.\tMTR\tNom\tClas.\tpource\n"
                "17/09/2026\t\t3106\t36 000\t1006\tنهلة اسويدات\t4AS1\t10%\n"
                "25/08/2026\t\t3103\t20 000\t1003\tدنيا محمد الوداني\t7SN1\t0%\n"
                "30/09/2026\t\t3202\t36 000\t1050\tمحمد سيدي مولود\t4AS1\t0%\n"
                "29/09/2026\t\t3151\t0\t1801\tغير موجود\t3AS2\t100%\n")
        self.client.post(url, {"text": text, "year": "2026"})
        resp = self.client.get(url)
        self.assertContains(resp, "خصم 10%: دفع 36000 من 40000")
        self.assertContains(resp, "لا يوجد في الموقع تلميذ برقم القيد 1801")
        disc = {f"disc_{s.id}": v for s, v in ((self.a, "10"), (self.b, "0"), (self.c, "10"))}
        self.client.post(url, {"step": "apply", "year": "2026", **disc})
        self.assertEqual(TuitionPayment.objects.count(), 3)
        self.assertEqual(TuitionAccount.objects.get(student=self.c).discount, 10)
        resp = self.client.get(reverse("tuition_home") + "?year=2026&show=all")
        rows = {r["student"].matricule: r for r in resp.context["rows"]}
        self.assertEqual(rows["1006"]["status"], "done")
        self.assertEqual(rows["1003"]["status"], "first")  # 20000 < 24500
        # بداية الدفعة الثانية يحدّدها المدير لكل سنة (2026: 31/12/2026)؛ قبلها يُطالب بالنصف فقط
        from .models import TuitionYear
        import datetime
        self.client.post(reverse("tuition_home") + "?year=2026", {"year": "2026", "save_second": "1",
                                                                  "second_half_from": "2027-02-01"})
        self.assertEqual(TuitionYear.objects.get(year=2026).second_half_from, datetime.date(2027, 2, 1))
        resp = self.client.get(reverse("tuition_home") + "?year=2026&show=all")
        rows = {r["student"].matricule: r for r in resp.context["rows"]}
        self.assertEqual(rows["1003"]["late_amount"], 4500)
        self.client.post(reverse("tuition_home") + "?year=2026", {"year": "2026", "save_second": "1",
                                                                  "second_half_from": "2026-09-01"})
        resp = self.client.get(reverse("tuition_home") + "?year=2026&show=all")
        rows = {r["student"].matricule: r for r in resp.context["rows"]}
        self.assertEqual(rows["1003"]["late_amount"], 29000)  # كل المتبقي
        d = resp.context["debt"]
        self.assertEqual((d["none_n"], d["part_n"], d["part_sum"]), (0, 1, 29000))
        self.assertContains(resp, "بقي عليهم جزء (الدفعة الثانية)")
        self.assertEqual(self.client.get(reverse("tuition_home") + "?year=2026&show=late&excel=1").status_code, 200)

    def test_family_reminder(self):
        from .models import TuitionPayment
        # 1050 (وكيل مؤكَّد) وأخ له في قسم آخر بنفس الوكيل: رسالة واحدة
        from .models import Section
        sib = User.objects.create_user("1099", password="x", role=User.STUDENT, matricule="1099", full_name="أخ",
                                       section=Section.objects.get(code="7SN1"), guardian=self.g)
        self.g.whatsapp = "22222222"
        self.g.save()
        TuitionPayment.objects.create(student=self.c, year=2026, receipt_no="1", amount=10000)
        resp = self.client.get(reverse("tuition_home") + f"?year=2026&show=late&section={self.c.section_id}")
        row = [r for r in resp.context["rows"] if r["student"] == self.c][0]
        self.assertEqual(len(row["family"]["members"]), 2)
        self.assertIn("wa.me/22222222222", row["wa_message"])
        self.assertContains(resp, "تذكير العائلة (2)")
        self.assertEqual(row["family"]["total"], 30000 + 49000)
        from urllib.parse import unquote
        text = unquote(row["wa_message"].split("?text=", 1)[1])
        self.assertTrue(text.endswith("🏦 الدفع عبر جميع التطبيقات البنكية على نفس الرقم"))
        self.assertIn("📞 اتصال | 💬 واتساب: 47633333", text)

    def test_school_year_october(self):
        import datetime
        from .models import tuition_school_year
        self.assertEqual(tuition_school_year(datetime.date(2026, 12, 31)), 2026)
        self.assertEqual(tuition_school_year(datetime.date(2027, 9, 30)), 2026)
        self.assertEqual(tuition_school_year(datetime.date(2027, 10, 1)), 2027)
        self.assertContains(self.client.get(reverse("tuition_home") + "?year=2026"), "01/10/2027")

    def test_second_half_and_none(self):
        from .tuition import _summary
        import datetime
        s = _summary(self.a, 40000, None, 20000, datetime.date(2026, 12, 30), 2026)
        self.assertEqual((s["status"], s["late"]), ("second", False))
        s = _summary(self.a, 40000, None, 20000, datetime.date(2027, 2, 1), 2026)
        self.assertEqual((s["status"], s["late_amount"]), ("second", 20000))
        s = _summary(self.a, 40000, None, 0, datetime.date(2026, 12, 30), 2026)
        self.assertEqual((s["status"], s["late_amount"]), ("none", 20000))

    def test_withdraw_refund_and_guardian(self):
        from .models import TuitionAccount, TuitionPayment
        TuitionPayment.objects.create(student=self.c, year=2026, receipt_no="1", amount=20000)
        url = reverse("tuition_student", args=[self.c.id]) + "?year=2026"
        self.client.post(url, {"action": "withdraw", "year": "2026", "withdrawn_on": "2026-12-01", "refund": "part",
                               "refund_amount": "5000"})
        self.c.refresh_from_db()
        self.g.user.refresh_from_db()
        acc = TuitionAccount.objects.get(student=self.c)
        self.assertEqual(acc.refund_amount, 5000)
        self.assertFalse(self.c.is_active)
        self.assertFalse(self.g.user.is_active)
        # re-importing the roster with Retiré empty keeps the withdrawn student off
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.append(["رقم قيد الطالب", "القسم", "اسم الطالب", "رقم هاتف الوكيل", "رقم الواتساب", "رقم هاتف الوكيل2", "Retiré"])
        ws.append(["1050", "4AS1", "محمد سيدي مولود", "", "", "", ""])
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        excel.import_roster(buf)
        self.c.refresh_from_db()
        self.assertFalse(self.c.is_active)
        self.client.post(url, {"action": "unwithdraw", "year": "2026"})
        self.c.refresh_from_db()
        self.g.user.refresh_from_db()
        self.assertTrue(self.c.is_active and self.g.user.is_active)

    def test_full_refund_and_student_page(self):
        from .models import TuitionPayment
        TuitionPayment.objects.create(student=self.b, year=2026, receipt_no="3410", amount=73000)
        url = reverse("tuition_student", args=[self.b.id]) + "?year=2026"
        self.assertContains(self.client.get(url), "زيادة على المطلوب")
        self.client.post(url, {"action": "withdraw", "year": "2026", "refund": "all"})
        resp = self.client.get(reverse("tuition_home") + "?year=2026&show=withdrawn")
        self.assertEqual(resp.context["rows"][0]["refund"], 73000)
        self.assertEqual(self.client.get(reverse("tuition_home") + "?year=2026&show=late&excel=1").status_code, 200)
        self.assertContains(self.client.get(reverse("tuition_search") + "?q=3410"), "3410")


class TuitionVoidRulesTests(TestCase):
    def setUp(self):
        from .models import EveningGroup, Section
        self.admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        s4 = Section.objects.get(code="4AS1")
        mk = lambda m, s=s4: User.objects.create_user(m, password="x", role=User.STUDENT, matricule=m,
                                                       full_name="تلميذ " + m, section=s)
        self.a, self.b, self.c, self.free = mk("1006"), mk("1007"), mk("1008"), mk("1844")
        self.ev = User.objects.create_user("2005", password="x", role=User.STUDENT, matricule="2005", full_name="مسائي")
        EveningGroup.objects.get_or_create(code="7SNCS")
        from .models import TuitionAccount
        TuitionAccount.objects.create(student=self.b, year=2026, discount=20)
        self.client.force_login(self.admin)

    def test_void_evening_discounts_free(self):
        from .models import TuitionAccount, TuitionPayment, TuitionVoidReceipt
        url = reverse("tuition_bulk") + "?year=2026"
        text = ("17/09/2026\t3106\t30 000\t1006\tتلميذ 1006\t4AS1\t0%\n"     # 75%: no inference
                "17/09/2026\t3107\t32 000\t1007\tتلميذ 1007\t4AS1\t10%\n"    # saved 20% kept, flagged
                "17/09/2026\t3108\t36 000\t1008\tتلميذ 1008\t4AS1\t0%\n"     # 90%: 10%
                "17/09/2026\t3109\t0\t1844\tتلميذ 1844\t4AS1\t\n"            # free range
                "18/09/2026\t3562\t5 000\t9999\tلاغي\t\t\n"
                "\t3732\t0\t9999\tلاغي\t\t\n"
                "18/09/2026\t3563\t0\t4501\t0\t\t\n"
                "15/12/2026\t3751\t3 000\t2005\tمسائي\t7SNCS\t\n"
                "15/12/2026\t3752\t3 000\t2099\tغير موجود\t7SNCS\t0%\n")
        self.client.post(url, {"text": text, "year": "2026"})
        resp = self.client.get(url)
        st = {i["student"].matricule: i for i in resp.context["students"]}
        self.assertEqual(st["1006"]["discount"], 0)
        self.assertEqual(st["1007"]["discount"], 20)
        self.assertTrue(st["1007"]["conflict"])
        self.assertEqual(st["1008"]["discount"], 10)
        self.assertEqual(st["1844"]["discount"], 100)
        self.assertEqual(resp.context["n_void"], 2)
        self.assertEqual(resp.context["n_evening"], 2)
        self.assertContains(resp, "وصل الحصص المسائية")
        self.assertContains(resp, "رقم الوصل اللاغي صار 9999 بدل 4501")
        disc = {f"disc_{i['student'].id}": str(i["discount"]) for i in resp.context["students"]}
        self.client.post(url, {"step": "apply", "year": "2026", **disc})
        self.assertEqual(set(TuitionPayment.objects.values_list("receipt_no", flat=True)), {"3106", "3107", "3108"})
        self.assertEqual(set(TuitionVoidReceipt.objects.values_list("receipt_no", flat=True)), {"3562", "3732"})
        self.assertEqual(TuitionAccount.objects.get(student=self.b).discount, 20)
        # اختيار صريح لنسبة اللائحة يغيّر المحفوظ
        self.client.post(url, {"text": "17/09/2026\t3110\t4 000\t1007\tتلميذ 1007\t4AS1\t10%\n", "year": "2026"})
        self.assertContains(self.client.get(url), "اعتمد نسبة اللائحة (10%)")
        self.client.post(url, {"step": "apply", "year": "2026", f"disc_{self.b.id}": "20", f"use_list_{self.b.id}": "1"})
        self.assertEqual(TuitionAccount.objects.get(student=self.b).discount, 10)
        self.assertEqual(TuitionAccount.objects.get(student=self.c).discount, 10)
        self.assertContains(self.client.get(reverse("tuition_search") + "?q=3562"), "وصل لاغٍ")
        # خصم عشري 17,5% من صفحة التلميذ
        self.client.post(reverse("tuition_student", args=[self.a.id]) + "?year=2026",
                         {"action": "discount", "year": "2026", "discount": "17,5"})
        from decimal import Decimal
        self.assertEqual(TuitionAccount.objects.get(student=self.a).discount, Decimal("17.5"))
        TuitionPayment.objects.create(student=self.a, year=2026, receipt_no="9001", amount=3000)
        resp = self.client.get(reverse("tuition_home") + "?year=2026&show=all")
        row = [r for r in resp.context["rows"] if r["student"] == self.a][0]
        self.assertEqual((row["due"], row["status"]), (33000, "done"))
        # 1008 دفع 36000 وعليه 36000 (10%)؛ نزيد له 4500 فيظهر في «دفعوا زيادة»
        TuitionPayment.objects.create(student=self.c, year=2026, receipt_no="9002", amount=4500)
        resp = self.client.get(reverse("tuition_home") + "?year=2026&show=extra")
        self.assertEqual([r["student"].matricule for r in resp.context["rows"]], ["1008"])
        self.assertEqual(resp.context["totals"]["extra"], 4500)
        from .tuition import _summary
        import datetime
        s = _summary(self.free, 40000, None, 0, datetime.date(2026, 12, 30), 2026)
        self.assertEqual(s["due"], 0)


class TuitionStudentsImportTests(TestCase):
    TEXT = ("MATR\tPOUR\tالاسم\tالقسم\tTEL1\tTEL2W\tRetiré\tStudent Name\tNNI\tRIM\tBirth Place\tBirth Date\t\n"
            "1001\t\tزيدان محمد العربي مولاي الزين\t3AS2\t36343740\t22343740\t\tN/A\tNNI8135803512\tRIM2047902\t\t31/12/2012\t\n"
            "1004\t50%\tعيشة محمد محمود محمدو\t7SN1\t46452118\t22452118\t1\t\t\t\t\t\t\n"
            "1007\t10%\tالشيباني آدم البشير\t7MA1\t22094408\t49269419\t\tCheibany Adema El Bechir\t3587826592\tRIM0754695\tArafat\t2009-12-22\t\n"
            "1102\t\tسلمى زين\t5SN1\t49899899\t8,61599E+12\t\t\t\t\t\t\t\n"
            "1116\t10%\tامنة النهاه تاج الدين\t2AS1\t36657755\t36657755\t\tAminetou Nahah Tajidine\t9259241895\tRIM0802203\t26/09/2013\t\t\n"
            "1283\t\tمريم محمد سالم الصوفي\t7SN3\t26320109\t22310109\t1\t\t\t\t\t\t\n"
            "1166\t\tسكينة محمد خونه\t1AS1\t36306051\t34647750936\t\t\t\t\t\t\t\n"
            "1103\t\tسلمى زين\t5SN1\t49899899\t008615988534040\t\t\t\t\t\t\t\n"
            "1204\t\tمحمد سالم مولاي احمد\t2AS2\t383616386\t22015637\t\t\t\t\t\t\t\n"
            "1348\t\tمريم محمد سالم الصوفي\t7SN3\t22310109\t26320109\t1\t\t\t\t\t\t\n")

    def setUp(self):
        from .models import Section
        self.admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        self.old = User.objects.create_user("1001", password="x", role=User.STUDENT, matricule="1001",
                                            full_name="زيدان محمد العربي", section=Section.objects.get(code="3AS1"),
                                            guardian_phone2="11111111")
        self.client.force_login(self.admin)

    def test_preview_and_apply(self):
        import datetime
        from .models import TuitionAccount, TuitionPayment
        url = reverse("tuition_students_import") + "?year=2026"
        self.client.post(url, {"text": self.TEXT, "year": "2026"})
        resp = self.client.get(url)
        self.assertContains(resp, "TEL2W غير مفهوم")
        self.assertContains(resp, "TEL1 فيه 9 أرقام")
        self.assertNotContains(resp, "34647750936)")
        self.assertNotContains(resp, "8615988534040)")
        self.assertContains(resp, "نفس الاسم برقم القيد 1348")
        self.assertContains(resp, "القسم: 3AS1 ← 3AS2")
        self.client.post(url, {"step": "apply", "year": "2026"})
        self.old.refresh_from_db()
        self.assertEqual((self.old.section.code, self.old.guardian_phone2, self.old.rim, self.old.birth_date),
                         ("3AS2", "22343740", "RIM2047902", datetime.date(2012, 12, 31)))
        self.assertEqual(self.old.name_latin, "")
        u = User.objects.get(matricule="1004")
        self.assertFalse(u.is_active)
        acc = TuitionAccount.objects.get(student=u, year=2026)
        self.assertTrue(acc.withdrawn_on and acc.refund_all)
        self.assertEqual(acc.discount, 50)
        a = User.objects.get(matricule="1116")
        self.assertEqual((a.birth_date, a.birth_place), (datetime.date(2013, 9, 26), ""))
        self.assertEqual(User.objects.get(matricule="1102").guardian_phone2, "")
        self.assertEqual(TuitionAccount.objects.get(student__matricule="1007").discount, 10)
        self.assertEqual(User.objects.get(matricule="1166").wa_link, "https://wa.me/34647750936")
        self.assertEqual(User.objects.get(matricule="1103").wa_link, "https://wa.me/8615988534040")
        self.assertEqual(User.objects.get(matricule="1001").wa_link, "https://wa.me/22222343740")
        # receipts added later are refunded in full for a withdrawn student
        TuitionPayment.objects.create(student=u, year=2026, receipt_no="1", amount=12250)
        resp = self.client.get(reverse("tuition_home") + "?year=2026&show=withdrawn")
        row = [r for r in resp.context["rows"] if r["student"].matricule == "1004"][0]
        self.assertEqual(row["refund"], 12250)
        self.assertContains(self.client.get(reverse("tuition_student", args=[u.id]) + "?year=2026"), "كل ما دفع")


class TuitionStudentEditTests(TestCase):
    def test_edit_details(self):
        import datetime
        from .models import Section
        admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        u = User.objects.create_user("1204", password="x", role=User.STUDENT, matricule="1204", full_name="محمد",
                                     section=Section.objects.get(code="2AS2"), guardian_phone="383616386")
        User.objects.create_user("1205", password="x", role=User.STUDENT, matricule="1205", full_name="x",
                                 section=Section.objects.get(code="2AS2"))
        self.client.force_login(admin)
        url = reverse("tuition_student", args=[u.id]) + "?year=2026"
        self.assertContains(self.client.get(url + "&edit=1"), "تعديل بيانات التلميذ")
        data = {"action": "details", "year": "2026", "full_name": "محمد سالم مولاي احمد", "matricule": "1204",
                "section": Section.objects.get(code="2AS1").id, "guardian_phone": "38361638",
                "guardian_phone2": "22015637", "name_latin": "Mohamed Salem", "nni": "123", "rim": "RIM1",
                "birth_place": "Ksar", "birth_date": "2013-05-02"}
        self.client.post(url, data)
        u.refresh_from_db()
        self.assertEqual((u.guardian_phone, u.section.code, u.classe.code, u.birth_date),
                         ("38361638", "2AS1", "2AS", datetime.date(2013, 5, 2)))
        resp = self.client.post(url, {**data, "matricule": "1205"})
        self.assertContains(resp, "رقم القيد مستعمل لتلميذ آخر")


class TuitionImportResultsTests(TestCase):
    def test_name_mismatch_skipped_and_results_kept(self):
        from .models import Grade, GradeAssessment, Section
        admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        u = User.objects.create_user("1500", password="x", role=User.STUDENT, matricule="1500", full_name="فاطمة الزهراء",
                                     section=Section.objects.get(code="3AS1"))
        v = User.objects.create_user("1501", password="x", role=User.STUDENT, matricule="1501", full_name="سيدي محمد",
                                     section=Section.objects.get(code="3AS1"))
        a = GradeAssessment.objects.first() or GradeAssessment.objects.create(name="اختبار 1")
        for st in (u, v):
            Grade.objects.create(assessment=a, student=st, section=st.section, subject="M", score=12)
        self.client.force_login(admin)
        url = reverse("tuition_students_import") + "?year=2026"
        text = ("MATR\tPOUR\tالاسم\tالقسم\tTEL1\tTEL2W\tRetiré\n"
                "1500\t\tعبد الله ولد احمد\t3AS2\t22222222\t22222222\t\n"
                "1501\t\tسيدي محمد\t3AS2\t22222223\t22222223\t\n")
        self.client.post(url, {"text": text, "year": "2026"})
        resp = self.client.get(url)
        self.assertContains(resp, "متروك تلقائياً")
        self.assertContains(resp, "تبقى نتائجه كما هي")
        self.client.post(url, {"step": "apply", "year": "2026", "skip_2": "1"})
        u.refresh_from_db()
        v.refresh_from_db()
        self.assertEqual((u.full_name, u.section.code), ("فاطمة الزهراء", "3AS1"))
        self.assertEqual(v.section.code, "3AS2")
        self.assertEqual(Grade.objects.filter(score=12).count(), 2)


class TuitionEveningExcludedTests(TestCase):
    def test_evening_only_hidden(self):
        from .models import EveningGroup, EveningStudent, Section
        admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        ev = User.objects.create_user("2002", password="x", role=User.STUDENT, matricule="2002", full_name="مسائي")
        both = User.objects.create_user("1001", password="x", role=User.STUDENT, matricule="1001", full_name="صباحي",
                                        section=Section.objects.get(code="7SN1"))
        lost = User.objects.create_user("1999", password="x", role=User.STUDENT, matricule="1999", full_name="بلا قسم")
        g = EveningGroup.objects.create(code="7SNCS")
        EveningStudent.objects.create(group=g, matricule="2002", full_name="مسائي", user=ev)
        EveningStudent.objects.create(group=g, matricule="1001", full_name="صباحي", user=both)
        self.client.force_login(admin)
        rows = self.client.get(reverse("tuition_home") + "?year=2026&show=all").context["rows"]
        mats = {r["student"].matricule: r["status"] for r in rows}
        self.assertNotIn("2002", mats)
        self.assertEqual(mats["1001"], "none")
        self.assertEqual(mats["1999"], "nosection")


class CashBoxTests(TestCase):
    """الصندوق: الرصيد = الوصولات + المداخيل الأخرى + السحب − المصاريف − الإيداع، والاستيراد من Excel (بيانات وهمية)."""

    def setUp(self):
        import datetime
        from .models import CashAccount, CashSettings, EveningGroup, EveningPayment, EveningStudent, Section, TuitionPayment
        self.d = datetime.date
        self.admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        st = User.objects.create_user("1001", password="x", role=User.STUDENT, matricule="1001", full_name="تلميذ",
                                      section=Section.objects.get(code="4AS1"))
        TuitionPayment.objects.create(student=st, year=2026, receipt_no="1", amount=20000, paid_on=self.d(2026, 10, 2))
        TuitionPayment.objects.create(student=st, year=2026, receipt_no="2", amount=5000, paid_on=self.d(2026, 9, 1))
        g = EveningGroup.objects.create(code="GX")
        es = EveningStudent.objects.create(group=g, matricule="2001", full_name="مسائي")
        EveningPayment.objects.create(student=es, year=2026, amount=3000, receipt_no="E1", months="0", paid_on=self.d(2026, 10, 2))
        self.exp = CashAccount.objects.create(code="6062", name="طباشير")
        self.dep = CashAccount.objects.create(code="5506", name="إيداع في البنك", default_kind="dep")
        s = CashSettings.get()
        s.receipts_from = self.d(2026, 10, 1)
        s.save()
        self.client.force_login(self.admin)

    def test_balance_and_journal(self):
        from .cash import summary
        from .models import CashEntry
        CashEntry.objects.create(date=self.d(2026, 10, 2), account=self.exp, kind="out", amount=1500)
        CashEntry.objects.create(date=self.d(2026, 10, 3), account=self.dep, kind="dep", amount=10000)
        s = summary(self.d(2026, 10, 1), self.d(2026, 10, 31))
        # وصل 1 سبتمبر قبل بداية الصندوق فلا يُحسب
        self.assertEqual((s["morning"], s["evening"], s["out"], s["deposits"]), (20000, 3000, 1500, 10000))
        self.assertEqual(s["closing"], 20000 + 3000 - 1500 - 10000)
        self.assertEqual(summary(self.d(2026, 10, 3), self.d(2026, 10, 31))["opening"], 21500)
        r = self.client.get("/cash/?from=2026-10-01&to=2026-10-31")
        self.assertContains(r, "الدخل اليومي من الأوصال")
        self.assertEqual(r.context["rows"][-1]["balance"], 11500)

    def test_add_entry_and_receipts_code_refused(self):
        from .models import CashAccount, CashEntry
        r = self.client.post("/cash/", {"date": "2026-10-05", "account_code": "6062 — طباشير", "kind": "out", "amount": "700", "note": "n"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(CashEntry.objects.get().amount, 700)
        CashAccount.objects.create(code="5501", name="الدخل اليومي من الأوصال")
        self.client.post("/cash/", {"date": "2026-10-05", "account_code": "5501", "kind": "in", "amount": "9"})
        self.assertEqual(CashEntry.objects.count(), 1)

    def test_admin_only(self):
        t = User.objects.create_user("t", password="x", role=User.TEACHER)
        self.client.force_login(t)
        self.assertNotEqual(self.client.get("/cash/").status_code, 200)

    def _workbook(self):
        import datetime
        import io
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "tout"
        ws.append([None, None, "X", None, None, None, -1700, 0, 2200, 500, 0])
        ws.append([])
        ws.append([])
        ws.append(["Numero", None, "Date", None, None, "Libellé", "Cpte", "Credit", "Debit", "Retrait", "Versmt B", "Solde"])
        ws.append([1, None, datetime.datetime(2026, 7, 28), None, None, "الدخل اليومي من الأوصال", 5501, 0])
        ws.append([2, None, datetime.datetime(2026, 7, 28), None, "ملاحظة", "طباشير", 6062, 0, 1200])
        ws.append([3, None, None, None, None, "مصاريف", 6999, 0, 1000])
        ws.append([4, None, datetime.datetime(2026, 7, 29), None, None, "سحب", 4605, 0, None, 500])
        lc = wb.create_sheet("ListeCaisse")
        lc.append([6062, "طباشير"])
        lc.append([6999, "مصاريف مختلفة"])
        lc.append([4605, "سحب من ودائع"])
        lc.append([5501, "الدخل اليومي من الأوصال"])
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        buf.name = "caisse.xlsx"
        return buf

    def test_import_preview_then_confirm_replaces_imported_only(self):
        from .models import CashAccount, CashEntry
        manual = CashEntry.objects.create(date=self.d(2026, 12, 1), account=self.exp, kind="out", amount=50)
        r = self.client.post("/cash/import/", {"action": "upload", "file": self._workbook()})
        self.assertEqual(r.status_code, 302)
        prev = self.client.session["cash_import"]
        self.assertEqual(len(prev["entries"]), 3)
        self.assertEqual(prev["skipped_receipts"], 1)
        self.assertEqual(prev["totals"]["out"], 2200)
        r = self.client.get("/cash/import/")
        self.assertContains(r, "متطابق")
        self.assertEqual(CashEntry.objects.count(), 1)  # لا شيء قبل الاعتماد
        self.client.post("/cash/import/", {"action": "confirm"})
        self.assertEqual(CashEntry.objects.filter(imported=True).count(), 3)
        row = CashEntry.objects.get(account__code="6999")
        self.assertEqual(row.date, self.d(2026, 7, 28))  # تاريخ فارغ = تاريخ السطر السابق
        self.assertEqual(CashEntry.objects.get(account__code="4605").kind, "wd")
        self.assertEqual(CashAccount.objects.get(code="4605").default_kind, "wd")
        self.assertEqual(CashEntry.objects.get(account__code="6062", imported=True).note, "ملاحظة")
        # إعادة الاستيراد تحل محل المستورد فقط
        self.client.post("/cash/import/", {"action": "upload", "file": self._workbook()})
        self.client.post("/cash/import/", {"action": "confirm"})
        self.assertEqual(CashEntry.objects.filter(imported=True).count(), 3)
        self.assertTrue(CashEntry.objects.filter(pk=manual.pk).exists())

    def test_encrypted_file_needs_password(self):
        from .cash import ImportError_, open_workbook
        with self.assertRaises(ImportError_):
            open_workbook(b"\xd0\xcf\x11\xe0" + b"0" * 100, "")

    def test_report_and_exports(self):
        from .models import CashEntry
        CashEntry.objects.create(date=self.d(2026, 10, 2), account=self.exp, kind="out", amount=1500)
        r = self.client.get("/cash/report/?from=2026-10-01&to=2026-11-30")
        self.assertEqual(r.context["months"][0]["balance"], 21500)
        self.assertEqual(r.context["months"][1]["balance"], 21500)
        for url in ("/cash/report/?export=xlsx", "/cash/?export=xlsx", "/cash/accounts/"):
            self.assertEqual(self.client.get(url).status_code, 200)


@override_settings(PRIVATE_MEDIA_ROOT="/tmp/claude-0/test-private")
class ExamPaperTests(TestCase):
    def setUp(self):
        from .models import Section
        self.sec = Section.objects.get(code="7SN1")
        self.admin = User.objects.create_user("boss", password="x", role=User.ADMIN)
        self.a = User.objects.create_user("a", password="x", role=User.STUDENT, section=self.sec,
                                          matricule="9101", full_name="سالم بابا")
        self.b = User.objects.create_user("b", password="x", role=User.STUDENT, section=self.sec,
                                          matricule="9102", full_name="ليلى عمر")
        self.c = User.objects.create_user("c", password="x", role=User.STUDENT, section=self.sec,
                                          matricule="9103", full_name="فاطمة محمد")

    def marks(self, rows):
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.append(["Titre"])
        ws.append(["رقم القيد", "الاسم", "النقطة", "ملاحظة", "الملف"])
        for r in rows:
            ws.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        buf.name = "notes.xlsx"
        return buf

    def pdf(self, name):
        buf = io.BytesIO(b"%PDF-1.4 test " + name.encode())
        buf.name = name
        return buf

    def test_name_similarity_across_scripts(self):
        from .papers import name_similarity
        self.assertGreaterEqual(name_similarity("Salem Baba", "سالم بابا"), 0.75)
        self.assertGreaterEqual(name_similarity("Mohamed Lemine Ahmed", "محمد الأمين احمد"), 0.75)
        self.assertLess(name_similarity("Leila Omar", "فاطمة محمد"), 0.5)

    def test_preview_then_apply_and_student_access(self):
        from .models import ExamPaper, Grade, GradeAssessment
        a = GradeAssessment.objects.get(name="امتحان الفصل الأول")
        self.client.login(username="boss", password="x")
        r = self.client.post(reverse("papers_import"), {
            "assessment": a.id, "subject": "MATH",
            "marks": self.marks([["9101", "Salem Baba", 17.5, "Bravo", "Salem9101MA.pdf"],
                                 ["9102", "Vatimetou Mohamed", 12, "", ""],
                                 ["", "Ahmed Zein", 3, "", ""]]),
            "pdfs": [self.pdf("Salem9101MA.pdf"), self.pdf("9102 - Leila Omar.pdf")],
        })
        self.assertContains(r, "الاسم لا يطابق صاحب رقم القيد")
        rows = {x["name"]: x for x in r.context["rows"]}
        self.assertEqual(rows["Salem Baba"]["status"], "ok")
        self.assertTrue(rows["Salem Baba"]["checked"])
        self.assertFalse(rows["Vatimetou Mohamed"]["checked"])
        self.assertEqual(rows["Vatimetou Mohamed"]["suggestion"]["matricule"], "9103")
        self.assertEqual(rows["Ahmed Zein"]["status"], "bad")
        # الملف «9102 - Leila Omar» يُربط بالسطر 9102 لأنه الوحيد برقمه
        self.assertEqual(rows["Vatimetou Mohamed"]["pdf"], "9102 - Leila Omar.pdf")
        token = r.context["token"]
        fk = rows["Vatimetou Mohamed"]["key"]
        r = self.client.post(reverse("papers_import"), {
            "step": "apply", "token": token, "row": [rows["Salem Baba"]["key"], fk], f"mat_{fk}": "9103"})
        self.assertRedirects(r, reverse("papers_import"))
        self.assertEqual(Grade.objects.get(student=self.a, assessment=a, subject="MATH").score, Decimal("17.5"))
        self.assertEqual(Grade.objects.get(student=self.c, assessment=a, subject="MATH").score, 12)
        self.assertFalse(Grade.objects.filter(student=self.b).exists())
        paper = ExamPaper.objects.get(student=self.a)
        self.client.login(username="a", password="x")
        page = self.client.get(reverse("my_papers"))
        self.assertContains(page, "امتحان الفصل الأول")
        self.assertContains(page, "17.5")
        f = self.client.get(reverse("paper_file", args=[paper.id]) + "?download=1")
        self.assertEqual(f["Content-Type"], "application/pdf")
        self.assertIn("attachment", f["Content-Disposition"])
        self.assertTrue(b"".join(f.streaming_content).startswith(b"%PDF"))
        # تلميذ آخر لا يرى ورقة غيره
        self.client.login(username="b", password="x")
        self.assertEqual(self.client.get(reverse("paper_file", args=[paper.id])).status_code, 403)
        self.assertNotContains(self.client.get(reverse("my_papers")), "17.5")
        # الأستاذ يرى الرابط في جدول النقاط
        self.client.login(username="boss", password="x")
        r = self.client.get(reverse("grades_entry", args=[self.sec.id, a.id, "MATH"]))
        self.assertContains(r, reverse("paper_file", args=[paper.id]))

    def test_zip_with_marks_inside(self):
        import zipfile
        from .models import GradeAssessment
        a = GradeAssessment.objects.get(name="امتحان الفصل الأول")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("marks.xlsx", self.marks([["9101", "Salem Baba", 17.5, "", "9101 - Salem.pdf"]]).getvalue())
            z.writestr("9101 - Salem.pdf", b"%PDF-1.4 x")
        buf.seek(0)
        buf.name = "MATH_7SN.zip"
        self.client.login(username="boss", password="x")
        r = self.client.post(reverse("papers_import"), {"assessment": a.id, "subject": "MATH", "pdfs": [buf]})
        rows = r.context["rows"]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["status"], rows[0]["pdf"], rows[0]["score"]), ("ok", "9101 - Salem.pdf", "17.5"))
