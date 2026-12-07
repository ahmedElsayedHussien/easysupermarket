"""SavedReport: a user's selection kept under a name — personal, or for the whole company (a permission). Only the
choices are kept: who opens it always sees it through the source's own rules (its permissions, their branch)."""
from django.conf import settings
from django.db import models
from django.db.models import Q


class SavedReport(models.Model):
    name = models.CharField(max_length=150, verbose_name='الاسم')
    dataset = models.CharField(max_length=50, verbose_name='المصدر')
    selection = models.JSONField(verbose_name='الاختيارات')
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='saved_reports',
                              verbose_name='صاحب التقرير')
    shared = models.BooleanField(default=False, verbose_name='للشركة')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'تقرير محفوظ'
        verbose_name_plural = 'تقارير محفوظة'
        ordering = ('name',)
        permissions = [('share_savedreport', 'Can share a saved report with the whole company')]

    def __str__(self):
        return self.name

    @classmethod
    def visible_to(cls, user):
        return cls.objects.filter(Q(owner=user) | Q(shared=True))
