"""The rep's app on a phone: the bottom bar is one row whatever the number of its tabs, and nothing sits under it —
the «حفظ الفاتورة» bar of the sale screen stands on the bar's real height (it was hidden under a two-row bar)."""
import re

from django.test import TestCase
from django.urls import reverse

from apps.tenant.core.tests.factories import build_world, login, make_user
from apps.tenant.invoicing import van_services as van
from apps.tenant.invoicing.models import SalesRep


class RepAppPhoneTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.user = make_user('phone_rep', role='SALES_REP', branch=cls.w.branch, perms=('invoicing.use_rep_app',))
        cls.rep = SalesRep.objects.create(employee=cls.user.employee_profile, source_warehouse=cls.w.warehouse)
        van.ensure_rep_setup(cls.rep, create_van=True, create_treasury=True)

    def setUp(self):
        login(self.client, self.user)

    def test_the_bottom_bar_is_one_row_of_all_its_tabs(self):
        html = self.client.get(reverse('invoicing:rep_app_home')).content.decode()
        nav_css = re.search(r'nav\.bottom \{([^}]*)\}', html).group(1)
        self.assertIn('grid-auto-flow: column', nav_css)
        self.assertNotIn('grid-template-columns', nav_css)       # a fixed count put a 6th tab on a second row
        tabs = re.search(r'<nav class="bottom">(.*?)</nav>', html, re.S).group(1).count('<a ')
        self.assertGreaterEqual(tabs, 6)
        self.assertIn("setProperty('--nav-h'", html)
        self.assertIn('padding-bottom: calc(var(--nav-h', html)

    def test_the_save_bar_stands_on_the_bottom_bar(self):
        html = self.client.get(reverse('invoicing:rep_app_sell')).content.decode()
        bar_css = re.search(r'\.bar \{ position: sticky; ([^}]*)\}', html).group(1)
        self.assertIn('bottom: var(--nav-h', bar_css)
        self.assertNotRegex(bar_css, r'bottom: calc\(\d+px')
