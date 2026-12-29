"""جرد للقراءة فقط (طلب المدير 2026-12-29): لكل اختبار، لكل قسم، كم نقطة أُدخلت في كل مادة.

لا يغيّر أي بيانات: يكتب tmp/import_report.txt فقط (يطبعه سير النشر في GitHub).
"""
from pathlib import Path

from django.conf import settings
from django.db import migrations
from django.db.models import Count

from quiz.models import GRADE_SUBJECTS, _SEC


def report(apps, schema_editor):
    Section = apps.get_model("quiz", "Section")
    User = apps.get_model("quiz", "User")
    Grade = apps.get_model("quiz", "Grade")
    GradeAssessment = apps.get_model("quiz", "GradeAssessment")

    students = dict(User.objects.filter(role="student", is_active=True, section__isnull=False)
                    .values_list("section").annotate(n=Count("id")))
    if not students:  # قاعدة بيانات فارغة (الاختبارات الآلية)
        return
    counts = {}
    for a, s, subj, n in (Grade.objects.filter(score__isnull=False).values_list("assessment", "section", "subject")
                          .annotate(n=Count("id"))):
        counts[(a, s, subj)] = n
    lines = ["assessment\tsection\tstudents\tsubject\tentered"]
    for a in GradeAssessment.objects.order_by("order", "id"):
        for sec in Section.objects.select_related("classe").order_by("order", "code"):
            if sec.id not in students:
                continue
            level = sec.classe.code
            subjects = GRADE_SUBJECTS.get(level) or (_SEC if level.startswith(("5", "6")) else [])
            for subj in subjects:
                lines.append(f"{a.name}\t{sec.code}\t{students[sec.id]}\t{subj}\t{counts.get((a.id, sec.id, subj), 0)}")
    try:
        out = Path(settings.BASE_DIR) / "tmp"
        out.mkdir(exist_ok=True)
        (out / "import_report.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass


class Migration(migrations.Migration):
    dependencies = [("quiz", "0034_grades_test2_sheets_b")]
    operations = [migrations.RunPython(report, migrations.RunPython.noop)]
