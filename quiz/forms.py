from django import forms
from django.contrib.auth.forms import AuthenticationForm

from .models import Classe, Exam, Question, Subject, User

N_CHOICES = 4


class DateTimeInput(forms.DateTimeInput):
    input_type = "datetime-local"

    def __init__(self, **kwargs):
        super().__init__(format="%Y-%m-%dT%H:%M", **kwargs)


class ExamForm(forms.ModelForm):
    class Meta:
        model = Exam
        fields = [
            "title", "classe", "evening_group", "subject", "duration_minutes", "available_from", "available_until",
            "instructions", "is_published", "show_result", "shuffle_questions", "max_attempts",
        ]
        widgets = {
            "available_from": DateTimeInput(),
            "available_until": DateTimeInput(),
            "instructions": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.fields["classe"].queryset = user.allowed_classes()
        self.fields["subject"].queryset = user.allowed_subjects()

    def clean(self):
        data = super().clean()
        classe, subject = data.get("classe"), data.get("subject")
        if classe and subject and not subject.classes.filter(pk=classe.pk).exists():
            raise forms.ValidationError(f"مادة «{subject}» لا تُدرَّس في القسم {classe}.")
        start, end = data.get("available_from"), data.get("available_until")
        if start and end and end <= start:
            raise forms.ValidationError("تاريخ النهاية يجب أن يكون بعد تاريخ البداية.")
        return data


class QuestionForm(forms.ModelForm):
    class Meta:
        model = Question
        fields = ["text", "image", "points", "correct_answer", "written_answer", "level", "topic"]
        widgets = {"text": forms.Textarea(attrs={"rows": 3})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        letters = Question.LETTERS[:N_CHOICES]
        self.fields["correct_answer"] = forms.MultipleChoiceField(
            label="الإجابة الصحيحة", choices=[(l, l) for l in letters], required=False,
            widget=forms.CheckboxSelectMultiple(attrs={"class": "inline-checks"}),
            help_text="يمكن اختيار أكثر من جواب صحيح: تُقسم نقاط السؤال عليها.",
        )
        existing = {}
        if self.instance.pk:
            existing = {c.letter: c.text for c in self.instance.choices.all()}
        for l in letters:
            self.fields[f"choice_{l}"] = forms.CharField(
                label=f"الخيار {l}", required=False, max_length=500,
                initial=existing.get(l, ""),
            )
        if self.instance.pk:
            self.initial["correct_answer"] = self.instance.correct_letters

    def choice_fields(self):
        return [self[f"choice_{l}"] for l in Question.LETTERS[:N_CHOICES]]

    def clean(self):
        data = super().clean()
        if (data.get("written_answer") or "").strip():
            # سؤال يكتب فيه التلميذ الجواب: لا خيارات
            data["correct_answer"] = ""
            for l in Question.LETTERS[:N_CHOICES]:
                data[f"choice_{l}"] = ""
            return data
        correct = "".join(sorted(data.get("correct_answer") or []))
        data["correct_answer"] = correct
        filled = [l for l in Question.LETTERS[:N_CHOICES] if data.get(f"choice_{l}")]
        if len(filled) < 2:
            self.add_error("choice_B", "ضع خيارين على الأقل، أو اكتب «الجواب المكتوب» لسؤال يكتب فيه التلميذ الجواب.")
        if not correct:
            self.add_error("correct_answer", "اختر رمز الإجابة الصحيحة.")
        elif any(l not in filled for l in correct):
            self.add_error("correct_answer", "الخيار المحدد كإجابة صحيحة فارغ.")
        return data

    def save(self, commit=True):
        question = super().save(commit=commit)
        question.choices.all().delete()
        for l in Question.LETTERS[:N_CHOICES]:
            text = self.cleaned_data.get(f"choice_{l}")
            if text:
                question.choices.create(letter=l, text=text)
        return question


class ImportFileForm(forms.Form):
    file = forms.FileField(label="ملف Excel (‎.xlsx)")

    def clean_file(self):
        f = self.cleaned_data["file"]
        if not f.name.lower().endswith((".xlsx", ".xlsm")):
            raise forms.ValidationError("يجب أن يكون الملف بصيغة ‎.xlsx")
        return f


class UserForm(forms.ModelForm):
    password = forms.CharField(
        label="كلمة المرور", required=False, widget=forms.PasswordInput(render_value=False),
        help_text="اتركها فارغة للإبقاء على كلمة المرور الحالية.",
    )

    class Meta:
        model = User
        fields = [
            "username", "full_name", "role", "section", "classe", "matricule",
            "guardian_phone", "whatsapp", "guardian_phone2",
            "teaching_classes", "teaching_subjects", "supervised_sections", "is_active",
        ]
        widgets = {
            "teaching_classes": forms.CheckboxSelectMultiple,
            "teaching_subjects": forms.CheckboxSelectMultiple,
            "supervised_sections": forms.CheckboxSelectMultiple,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["username"].help_text = ""
        self.fields["classe"].label = "المستوى (للتلميذ)"
        self.fields["classe"].help_text = "يُحدَّد تلقائياً من الفصل إذا اخترته."
        if not self.instance.pk:
            self.fields["password"].required = True
            self.fields["password"].help_text = ""

    def clean(self):
        data = super().clean()
        role = data.get("role")
        if role == User.STUDENT and not data.get("classe") and not data.get("section"):
            self.add_error("section", "يجب تحديد قسم التلميذ.")
        if role == User.SUPERVISOR and not data.get("supervised_sections"):
            self.add_error("supervised_sections", "اختر الأقسام التي يراقبها.")
        return data

    def save(self, commit=True):
        user = super().save(commit=False)
        if self.cleaned_data.get("password"):
            user.set_password(self.cleaned_data["password"])
            user.must_change_password = True
        if user.role != User.STUDENT:
            user.classe = None
            user.section = None
            user.matricule = None
        user.is_staff = user.role == User.ADMIN
        if commit:
            user.save()
            self.save_m2m()
            if user.role != User.TEACHER:
                user.teaching_classes.clear()
                user.teaching_subjects.clear()
            if user.role != User.SUPERVISOR:
                user.supervised_sections.clear()
        return user


class ResultsFilterForm(forms.Form):
    classe = forms.ModelChoiceField(queryset=Classe.objects.none(), label="القسم", required=False)
    subject = forms.ModelChoiceField(queryset=Subject.objects.none(), label="المادة", required=False)

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["classe"].queryset = user.allowed_classes()
        self.fields["subject"].queryset = user.allowed_subjects()


class PasswordChangeForm(forms.Form):
    """تغيير كلمة المرور: الحالية ثم الجديدة مرتين. قاعدة بسيطة تناسب التلاميذ."""

    old_password = forms.CharField(label="كلمة المرور الحالية", widget=forms.PasswordInput)
    new_password1 = forms.CharField(label="كلمة المرور الجديدة", widget=forms.PasswordInput,
                                    help_text="4 أحرف أو أرقام على الأقل.")
    new_password2 = forms.CharField(label="أعد كتابة كلمة المرور الجديدة", widget=forms.PasswordInput)

    def __init__(self, user, *args, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_old_password(self):
        old = self.cleaned_data["old_password"]
        if not self.user.check_password(old):
            raise forms.ValidationError("كلمة المرور الحالية غير صحيحة.")
        return old

    def clean(self):
        data = super().clean()
        new1, new2 = data.get("new_password1"), data.get("new_password2")
        if new1 and new2:
            if new1 != new2:
                self.add_error("new_password2", "كلمتا المرور غير متطابقتين.")
            elif len(new1) < 4:
                self.add_error("new_password1", "كلمة المرور قصيرة: 4 أحرف أو أرقام على الأقل.")
            elif new1 == data.get("old_password") or new1 == self.user.username or new1 == (self.user.matricule or ""):
                self.add_error("new_password1", "اختر كلمة مرور جديدة تختلف عن القديمة وعن اسم المستخدم.")
        return data

    def save(self):
        self.user.set_password(self.cleaned_data["new_password1"])
        self.user.must_change_password = False
        self.user.save(update_fields=["password", "must_change_password"])
        return self.user


# حساب الوكيل رمزه 4 أرقام فقط: بعد عدد من المحاولات الخاطئة يُوقف الدخول إليه مؤقتا
LOCK_FAILURES = 5
LOCK_MINUTES = 15


class LoginForm(AuthenticationForm):
    error_messages = {
        **AuthenticationForm.error_messages,
        "invalid_login": "اسم المستخدم أو كلمة المرور غير صحيحة.",
        "locked": f"أُوقف الدخول إلى هذا الحساب {LOCK_MINUTES} دقيقة بسبب محاولات خاطئة متكررة. حاول لاحقا.",
    }

    def clean(self):
        username = (self.cleaned_data.get("username") or "").strip()
        account = User.objects.filter(username=username, role=User.GUARDIAN).first() if username else None
        if account:
            from django.utils import timezone
            from .models import ActivityLog
            since = timezone.now() - timezone.timedelta(minutes=LOCK_MINUTES)
            last_ok = (ActivityLog.objects.filter(user=account, kind=ActivityLog.LOGIN)
                       .order_by("-created_at").values_list("created_at", flat=True).first())
            if last_ok and last_ok > since:
                since = last_ok
            fails = ActivityLog.objects.filter(user=account, kind=ActivityLog.FAILED,
                                               created_at__gt=since).count()
            if fails >= LOCK_FAILURES:
                raise forms.ValidationError(self.error_messages["locked"], code="locked")
        return super().clean()


class StudentDetailsForm(forms.ModelForm):
    """تعديل بيانات التلميذ من صفحة حسابه في المحاسبة."""

    class Meta:
        model = User
        fields = ["full_name", "matricule", "section", "guardian_phone", "guardian_phone2",
                  "name_latin", "nni", "rim", "birth_place", "birth_date"]
        widgets = {"birth_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")}
        labels = {"guardian_phone": "هاتف الوكيل (TEL1)", "guardian_phone2": "الواتساب (TEL2W)"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["section"].required = True
        self.fields["full_name"].required = True
        self.fields["matricule"].required = True

    def clean_matricule(self):
        mat = (self.cleaned_data.get("matricule") or "").strip()
        if User.objects.filter(matricule=mat).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("رقم القيد مستعمل لتلميذ آخر.")
        return mat

    def save(self, commit=True):
        u = super().save(commit=False)
        if u.section_id:
            u.classe = u.section.classe
        if commit:
            u.save()
        return u
