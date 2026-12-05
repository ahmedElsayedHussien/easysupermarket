"""البونص والعروض — phase 1: the promotions, their validation and compute_bonus."""
import datetime
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.core.tests.factories import build_world, login, make_branch, make_product, make_user
from apps.tenant.pricing import promotions as svc
from apps.tenant.pricing.models import Promotion

TODAY = datetime.date(2026, 12, 5)


def promo(w, product=None, buy='10', free='1', branches=(), **kw):
    p = Promotion(name=kw.pop('name', 'عرض'), buy_product=product or w.product, buy_qty=D(buy),
                  free_product=kw.pop('free_product', None) or product or w.product, free_qty=D(free),
                  date_from=kw.pop('date_from', datetime.date(2026, 12, 1)), **kw)
    return svc.save_promotion(p, [b.pk for b in branches])


def line(product, qty, factor='1', bonus=False):
    return {'product_id': product.pk, 'quantity': D(str(qty)), 'conversion_factor': D(factor), 'is_bonus': bonus}


class ComputeBonusTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def bonus(self, lines, channel=svc.REP_APP, branch=None, date=TODAY):
        return [(b['free_product'].pk, b['free_qty']) for b in
                svc.compute_bonus(lines, branch or self.w.branch, channel, date)]

    def test_known_figures(self):
        promo(self.w)                                                       # buy 10 get 1
        p = self.w.product.pk
        self.assertEqual(self.bonus([line(self.w.product, 9)]), [])
        self.assertEqual(self.bonus([line(self.w.product, 10)]), [(p, D('1'))])
        self.assertEqual(self.bonus([line(self.w.product, 25)]), [(p, D('2'))])
        self.assertEqual(self.bonus([line(self.w.product, 6), line(self.w.product, 4)]), [(p, D('1'))])   # summed

    def test_max_per_invoice(self):
        promo(self.w, max_free_per_invoice=D('3'))
        self.assertEqual(self.bonus([line(self.w.product, 100)]), [(self.w.product.pk, D('3'))])

    def test_a_carton_unit_counts_its_factor_and_bonus_lines_never_count(self):
        promo(self.w)
        self.assertEqual(self.bonus([line(self.w.product, 2, factor='12')]), [(self.w.product.pk, D('2'))])  # 24
        self.assertEqual(self.bonus([line(self.w.product, 9), line(self.w.product, 5, bonus=True)]), [])

    def test_another_free_product(self):
        gift = make_product(self.w.category, 'هدية العرض')
        promo(self.w, free_product=gift, free='2')
        self.assertEqual(self.bonus([line(self.w.product, 20)]), [(gift.pk, D('4'))])

    def test_channel_branch_and_dates(self):
        b2 = make_branch('فرع العروض 2')
        promo(self.w, for_rep_app=True, for_office=False, branches=[b2], date_to=datetime.date(2026, 12, 31))
        qty = [line(self.w.product, 10)]
        self.assertEqual(self.bonus(qty, branch=b2), [(self.w.product.pk, D('1'))])
        self.assertEqual(self.bonus(qty, branch=b2, channel=svc.OFFICE), [])           # not for the office
        self.assertEqual(self.bonus(qty, branch=self.w.branch), [])                     # another branch
        self.assertEqual(self.bonus(qty, branch=b2, date=datetime.date(2026, 11, 30)), [])    # before
        self.assertEqual(self.bonus(qty, branch=b2, date=datetime.date(2027, 1, 1)), [])      # after
        self.assertEqual(self.bonus(qty, channel='pos'), [])                            # the POS: never

    def test_a_stopped_promotion_gives_nothing(self):
        p = promo(self.w)
        p.is_active = False
        p.save()
        self.assertEqual(self.bonus([line(self.w.product, 50)]), [])

    def test_one_query(self):
        promo(self.w)
        promo(self.w, product=make_product(self.w.category, 'صنف تاني للعروض'))
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        svc.compute_bonus([line(self.w.product, 30)], self.w.branch, svc.REP_APP, TODAY)      # warm-up
        with CaptureQueriesContext(connection) as q:
            svc.compute_bonus([line(self.w.product, 30)], self.w.branch, svc.REP_APP, TODAY)
        selects = [x['sql'] for x in q.captured_queries if x['sql'].lstrip().upper().startswith('SELECT')]
        self.assertEqual(len(selects), 1, selects)                       # one query (search_path aside)


class PromotionValidationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_overlapping_promotions_on_the_same_product_are_refused(self):
        b2 = make_branch('فرع التداخل')
        promo(self.w, name='الأول', date_to=datetime.date(2026, 12, 31))
        with self.assertRaisesMessage(ValidationError, 'فيه عرض شغّال تاني'):
            promo(self.w, name='متداخل', date_from=datetime.date(2026, 12, 20))
        with self.assertRaisesMessage(ValidationError, 'فيه عرض شغّال تاني'):
            promo(self.w, name='فرع معيّن جوّه كل الفروع', branches=[b2], date_from=datetime.date(2026, 12, 20))
        promo(self.w, name='قناة تانية', for_rep_app=False, for_office=True, date_from=datetime.date(2026, 12, 20))
        promo(self.w, name='بعده', date_from=datetime.date(2027, 1, 1))
        stopped = promo(self.w, name='موقوف', is_active=False, date_from=datetime.date(2026, 12, 2),
                        for_rep_app=True)
        self.assertFalse(stopped.is_active)

    def test_different_branches_do_not_overlap(self):
        b1, b2 = make_branch('فرع أ'), make_branch('فرع ب')
        promo(self.w, name='أ', branches=[b1])
        promo(self.w, name='ب', branches=[b2])
        self.assertEqual(Promotion.objects.count(), 2)

    def test_quantities_products_and_channel(self):
        serial = make_product(self.w.category, 'صنف سيريال للعروض', product_type='SERIALIZED')
        inactive = make_product(self.w.category, 'صنف موقوف للعروض', is_active=False)
        for kw, words in (({'buy': '0'}, 'أكبر من صفر'), ({'free': '0'}, 'أكبر من صفر'),
                          ({'product': serial}, 'سيريال'), ({'product': inactive}, 'مش نشط'),
                          ({'for_rep_app': False, 'for_office': False}, 'قناة واحدة')):
            with self.subTest(kw), self.assertRaisesMessage(ValidationError, words):
                promo(self.w, **kw)


class PromotionScreenTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def test_manage_create_toggle_delete_and_view_only(self):
        manager = make_user('promo_manager', branch=self.w.branch,
                            perms=('pricing.view_promotion', 'pricing.manage_promotion'))
        login(self.client, manager)
        r = self.client.post(reverse('pricing:promotion_create'), {
            'name': 'عرض الشاشة', 'buy_product': self.w.product.pk, 'buy_qty': '12', 'free_qty': '1',
            'date_from': '2026-12-01', 'for_rep_app': 'on', 'is_active': 'on'})
        self.assertRedirects(r, reverse('pricing:promotion_list'))
        p = Promotion.objects.get(name='عرض الشاشة')
        self.assertEqual((p.free_product_id, p.buy_qty, p.created_by), (self.w.product.pk, D('12'), manager))
        self.client.post(reverse('pricing:promotion_toggle', args=[p.pk]))
        p.refresh_from_db()
        self.assertFalse(p.is_active)
        self.assertContains(self.client.get(reverse('pricing:promotion_list')), 'عرض الشاشة')
        viewer = make_user('promo_viewer', branch=self.w.branch, perms=('pricing.view_promotion',))
        login(self.client, viewer)
        self.assertEqual(self.client.get(reverse('pricing:promotion_list')).status_code, 200)
        self.assertEqual(self.client.get(reverse('pricing:promotion_create')).status_code, 302)
        self.client.post(reverse('pricing:promotion_delete', args=[p.pk]))
        self.assertTrue(Promotion.objects.filter(pk=p.pk).exists())                 # not his to delete
        login(self.client, manager)
        self.client.post(reverse('pricing:promotion_delete', args=[p.pk]))
        self.assertFalse(Promotion.objects.filter(pk=p.pk).exists())                # unused: deleted

    def test_the_account_and_the_permissions(self):
        from apps.tenant.accounting.account_mapping import ROLE_CODES
        from apps.tenant.accounting.models import Account
        from apps.tenant.core.permission_catalog import ALL_PERMS, ROLE_DEFAULTS
        acc = Account.objects.get(code='5260')
        self.assertEqual((acc.name, acc.account_type, acc.parent.code), ('مصروف عروض وبونص', 'EXPENSE', '5200'))
        self.assertIn('5260', ROLE_CODES)
        for perm in ('pricing.view_promotion', 'pricing.manage_promotion'):
            self.assertIn(perm, ALL_PERMS)
            self.assertIn(perm, ROLE_DEFAULTS['MANAGER'])
        self.assertTrue(timezone.localdate())


class PromotionsAccountTests(TestCase):
    """«مصروف عروض وبونص» is found by its mapping; a company's own account 5260 is never renamed; the chart tree
    stays sound."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        from apps.tenant.accounting.account_mapping import clear_cache
        clear_cache()
        self.addCleanup(clear_cache)

    def tree(self):
        from apps.tenant.accounting.models import Account
        return list(Account.objects.order_by('pk').values_list('pk', 'lft', 'rght', 'tree_id', 'level', 'parent_id'))

    def test_a_new_company_has_it_mapped_under_5200_and_a_sound_tree(self):
        from apps.tenant.accounting.models import Account, AccountMapping
        from apps.tenant.accounting.promotions_account import promotions_account
        acc = Account.objects.get(code='5260')
        self.assertEqual((acc.name, acc.parent.code, acc.account_type), ('مصروف عروض وبونص', '5200', 'EXPENSE'))
        self.assertEqual(AccountMapping.objects.get(code='5260').account, acc)
        self.assertEqual(promotions_account(), acc)
        before = self.tree()
        Account.objects.rebuild()
        self.assertEqual(self.tree(), before)                            # rebuild() changes nothing

    def test_a_hand_made_5260_is_left_alone_and_the_next_free_code_is_used(self):
        from apps.tenant.accounting.account_mapping import clear_cache
        from apps.tenant.accounting.models import Account, AccountMapping
        from apps.tenant.accounting.promotions_account import promotions_account
        from apps.tenant.core.management.commands.setup_chart_of_accounts import setup_chart_of_accounts_data
        AccountMapping.objects.filter(code='5260').delete()
        Account.objects.filter(code='5260').update(name='مصاريف دعاية وإعلان')     # the company's own 5260
        clear_cache()
        with self.assertLogs('apps.tenant.accounting.promotions_account', 'WARNING') as logs:
            setup_chart_of_accounts_data()
        self.assertIn('5261', '\n'.join(logs.output))
        self.assertEqual(Account.objects.get(code='5260').name, 'مصاريف دعاية وإعلان')   # never renamed
        acc = promotions_account()
        self.assertEqual((acc.code, acc.name, acc.parent.code), ('5261', 'مصروف عروض وبونص', '5200'))
        setup_chart_of_accounts_data()                                   # again: nothing new
        self.assertEqual(Account.objects.filter(name='مصروف عروض وبونص').count(), 1)
        before = self.tree()
        Account.objects.rebuild()
        self.assertEqual(self.tree(), before)

    def test_a_stopped_account_is_refused_with_a_clear_message(self):
        from apps.tenant.accounting.account_mapping import clear_cache
        from apps.tenant.accounting.models import Account
        from apps.tenant.accounting.promotions_account import promotions_account
        Account.objects.filter(code='5260').update(is_active=False)
        clear_cache()
        with self.assertRaisesMessage(ValidationError, 'حساب «مصروف عروض وبونص» مش مربوط'):
            promotions_account()

    def test_back_to_default_on_the_mapping_screen_still_finds_it(self):
        from apps.tenant.accounting import account_mapping as amap
        from apps.tenant.accounting.models import Account, AccountMapping
        from apps.tenant.accounting.promotions_account import promotions_account
        self.assertIn('5260', [r['code'] for r in amap.roles()])           # listed like the others
        login(self.client, self.w.admin)
        page = self.client.get(reverse('accounting:account_mapping'))
        self.assertContains(page, 'مصروف عروض وبونص')
        other = Account.objects.create(code='5261', name='عروض — فرع', account_type='EXPENSE',
                                       parent=Account.objects.get(code='5200'))
        self.client.post(reverse('accounting:account_mapping'), {'code': '5260', 'account': other.pk})
        self.assertEqual(promotions_account(), other)
        self.client.post(reverse('accounting:account_mapping'), {'code': '5260', 'action': 'reset'})
        self.assertFalse(AccountMapping.objects.filter(code='5260').exists())
        self.assertEqual(promotions_account(), Account.objects.get(code='5260'))      # the default, ours

    def test_back_to_default_never_uses_someone_elses_5260(self):
        from apps.tenant.accounting.account_mapping import clear_cache
        from apps.tenant.accounting.models import Account, AccountMapping
        from apps.tenant.accounting.promotions_account import promotions_account
        Account.objects.filter(code='5260').update(name='مصاريف دعاية وإعلان')
        AccountMapping.objects.filter(code='5260').delete()
        clear_cache()
        with self.assertRaisesMessage(ValidationError, 'اربطه من شاشة ربط الحسابات'):
            promotions_account()


class PromotionStopAndLockTests(TestCase):
    """Stopping needs no validation; a used promotion keeps its rule (buy / free product and quantity)."""

    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()

    def setUp(self):
        self.manager = make_user('promo_lock_manager', branch=self.w.branch,
                                 perms=('pricing.view_promotion', 'pricing.manage_promotion'))
        login(self.client, self.manager)

    def test_stopping_works_after_its_product_was_stopped_and_starting_again_is_refused(self):
        from apps.tenant.inventory.models import Product
        p = promo(self.w)
        Product.objects.filter(pk=self.w.product.pk).update(is_active=False)
        self.client.post(reverse('pricing:promotion_toggle', args=[p.pk]))
        p.refresh_from_db()
        self.assertFalse(p.is_active)                                    # stopped without the validation
        r = self.client.post(reverse('pricing:promotion_toggle', args=[p.pk]), follow=True)
        self.assertContains(r, 'مش نشط')
        p.refresh_from_db()
        self.assertFalse(p.is_active)                                    # starting is validated: refused

    def test_a_used_promotion_keeps_its_rule(self):
        from unittest import mock
        p = promo(self.w, date_to=datetime.date(2026, 12, 31))
        gift = make_product(self.w.category, 'هدية مقفولة')
        b2 = make_branch('فرع القفل')
        with mock.patch.object(svc, 'promotion_used', return_value=True):
            for field, value in (('buy_qty', D('5')), ('free_qty', D('3')), ('free_product', gift),
                                 ('buy_product', gift)):
                fresh = Promotion.objects.get(pk=p.pk)
                setattr(fresh, field, value)
                with self.subTest(field), self.assertRaisesMessage(ValidationError, 'اعمل عرض جديد بالشرط الجديد'):
                    svc.save_promotion(fresh, [])
            fresh = Promotion.objects.get(pk=p.pk)                       # what may still change
            fresh.name, fresh.date_to = 'اسم جديد', datetime.date(2027, 1, 15)
            fresh.for_office = True
            svc.save_promotion(fresh, [b2.pk])
            svc.stop_promotion(fresh)
        p.refresh_from_db()
        self.assertEqual((p.name, p.date_to, p.for_office, p.is_active, list(p.branches.all())),
                         ('اسم جديد', datetime.date(2027, 1, 15), True, False, [b2]))
        self.assertEqual((p.buy_qty, p.free_qty), (D('10'), D('1')))

    def test_the_form_of_a_used_promotion_locks_the_rule(self):
        from unittest import mock
        p = promo(self.w)
        url = reverse('pricing:promotion_edit', args=[p.pk])
        with mock.patch.object(svc, 'promotion_used', return_value=True):
            page = self.client.get(url)
            self.assertContains(page, 'الشرط والبونص مقفولين')
            self.assertContains(page, 'name="buy_qty" min="0" step="any" disabled')
            self.client.post(url, {'name': 'اسم من الشاشة', 'buy_product': self.w.product.pk, 'buy_qty': '99',
                                   'free_qty': '9', 'date_from': '2026-12-01', 'for_rep_app': 'on',
                                   'is_active': 'on'})
        p.refresh_from_db()
        self.assertEqual((p.name, p.buy_qty, p.free_qty), ('اسم من الشاشة', D('10'), D('1')))
