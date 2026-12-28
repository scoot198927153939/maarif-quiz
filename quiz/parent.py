"""صفحات الوكيل: يرى التلاميذ التابعين له فقط، للاطلاع على النقاط والغياب والملاحظات. لا تعديل."""
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, render
from django.utils import timezone

from .attendance import MONTHS, _counts, _day_label
from .models import (
    ABSENT, LATE, SESSION_TIMES, STUDENT_ORDER, Attempt, Grade, GradeAssessment, Guardian, User, grade_subjects,
)
from .views import role_required

guardian_required = role_required("guardian")


def _guardian(user):
    g = Guardian.objects.filter(user=user).first()
    if not g:
        raise PermissionDenied
    return g


def _children(g):
    return list(g.students.filter(role=User.STUDENT, is_active=True)
                .select_related("section", "classe").order_by(*STUDENT_ORDER))


@guardian_required
def parent_home(request):
    g = _guardian(request.user)
    children = _children(g)
    month_start = timezone.localdate().replace(day=1)
    for s in children:
        s.month = _counts(s.attendance.filter(date__gte=month_start))
        s.total = _counts(s.attendance.all())
        s.n_notes = s.notes.count()
        s.n_grades = Grade.objects.filter(student=s, score__isnull=False).count()
    return render(request, "quiz/parent/home.html", {
        "guardian": g, "children": children,
        "month_label": f"{MONTHS[month_start.month - 1]} {month_start.year}",
    })


@guardian_required
def parent_child(request, student_id):
    g = _guardian(request.user)
    student = get_object_or_404(User.objects.select_related("section", "classe"),
                                pk=student_id, guardian=g, role=User.STUDENT, is_active=True)
    names = dict(grade_subjects(student.classe.code)) if student.classe else {}
    grades = {}
    for gr in Grade.objects.filter(student=student).select_related("assessment"):
        grades.setdefault(gr.assessment_id, {})[gr.subject] = gr
    # كل الاختبارات تظهر، حتى التي لم تُدخل نقاطها بعد، وكل مواد المستوى في كل اختبار
    assessments = []
    for a in GradeAssessment.objects.all():
        got = grades.get(a.id, {})
        rows, scores = [], []
        codes = list(names) + [c for c in got if c not in names]
        for code in codes:
            gr = got.get(code)
            score = gr.score if gr else None
            rows.append({"name": names.get(code, code), "score": score, "note": gr.note if gr else ""})
            if score is not None:
                scores.append(score)
        avg = round(sum(scores) / len(scores), 2) if scores else None
        assessments.append({"a": a, "rows": rows, "avg": avg, "n": len(scores), "empty": not got})
    attempts = (Attempt.objects.filter(student=student, status=Attempt.SUBMITTED)
                .select_related("exam__subject").order_by("-submitted_at"))
    events = list(student.attendance.filter(status__in=[ABSENT, LATE]).order_by("-date", "session"))
    for e in events:
        e.day_label = _day_label(e.date)
        e.times = SESSION_TIMES.get(e.session)
    month_start = timezone.localdate().replace(day=1)
    return render(request, "quiz/parent/child.html", {
        "guardian": g, "student": student, "assessments": assessments, "attempts": attempts,
        "events": events, "totals": _counts(student.attendance.all()),
        "month_totals": _counts(student.attendance.filter(date__gte=month_start)),
        "month_label": f"{MONTHS[month_start.month - 1]} {month_start.year}",
        "notes": student.notes.all(), "siblings": [s for s in _children(g) if s.pk != student.pk],
    })
