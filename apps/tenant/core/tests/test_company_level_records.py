"""Guard: a bank, an e-wallet, an asset or a loan of NO branch is the whole company's. A branch user — with every
permission — sees it and does nothing to it: each action answers COMPANY_LEVEL_MESSAGE and writes nothing. The ones of
his branch stay his. What he creates (these four, and the manual entry) is his branch's, from the server."""
import datetime
from decimal import Decimal as D

from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.tenant.accounting.models import (
    AssetDepreciationLog, BankAccount, BankReconciliation, EWallet, FixedAsset, JournalEntry, Loan, LoanInstallment)
from apps.tenant.core.access import COMPANY_LEVEL_MESSAGE
from apps.tenant.core.tests.factories import (
    account, login, make_branch, make_treasury, make_user, seed_chart_of_accounts, system_settings)


class CompanyLevelRecordsTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        seed_chart_of_accounts()
        system_settings()
        cls.a, cls.b = make_branch('فرع أ'), make_branch('فرع ب')
        cls.user = make_user('branch_all', role='MANAGER', branch=cls.a)
        cls.user.user_permissions.set(Permission.objects.all())
        cls.nobranch = make_user('no_branch', role='MANAGER')
        cls.nobranch.user_permissions.set(Permission.objects.all())
        cls.admin = make_user('boss', is_superuser=True, is_staff=True, employee=False)
        cls.box = make_treasury(cls.a, opening_balance=D('5000'))
        cls.today = timezone.localdate()
        cls.shared, cls.own, cls.other = (cls.records(b) for b in (None, cls.a, cls.b))

    @classmethod
    def records(cls, branch):
        n = branch.name if branch else 'الشركة'
        bank = BankAccount.objects.create(name=f'بنك {n}', branch=branch)
        asset = FixedAsset.objects.create(
            code=f'FA-{n}', name=f'أصل {n}', branch=branch, purchase_date=cls.today - datetime.timedelta(days=400),
            purchase_cost=D('1200'), useful_life_years=D('10'), asset_account=account('1215'),
            accumulated_depreciation_account=account('1220'), depreciation_expense_account=account('5220'))
        loan = Loan.objects.create(
            code=f'LN-{n}', name=f'قرض {n}', lender_name='بنك', branch=branch, principal_amount=D('100'),
            total_amount=D('100'), start_date=cls.today, first_due_date=cls.today, loan_account=account('2110'),
            interest_expense_account=account('5241'))
        return {
            'bank': bank, 'ewallet': EWallet.objects.create(name=f'محفظة {n}', branch=branch), 'asset': asset,
            'loan': loan,
            'installment': LoanInstallment.objects.create(loan=loan, installment_number=1, due_date=cls.today,
                                                          principal_amount=D('100'), total_amount=D('100')),
            'rec': BankReconciliation.objects.create(bank_account=bank, statement_date=cls.today,
                                                     statement_balance=D('0')),
        }

    def said(self, r):
        return [str(m) for m in r.context['messages']]

    def pages(self, rec):
        return [reverse('accounting:bank_update', args=[rec['bank'].pk]),
                reverse('accounting:ewallet_update', args=[rec['ewallet'].pk]),
                reverse('accounting:bank_reconciliation_detail', args=[rec['rec'].pk]),
                reverse('accounting:fixed_asset_detail', args=[rec['asset'].pk]),
                reverse('accounting:loan_detail', args=[rec['loan'].pk])]

    def actions(self, rec):
        u = lambda name, obj=None, /, **data: (reverse(f'accounting:{name}', args=[obj.pk] if obj else []), data)
        day = self.today.isoformat()
        return [
            u('bank_reconciliation_list', bank=rec['bank'].pk, statement_date=day,
              statement_balance='0'),
            u('bank_reconciliation_detail', rec['rec'], action='finish'),
            u('bank_reconciliation_detail', rec['rec'], action='save'),
            u('bank_update', rec['bank'], name='اسم جديد', opening_balance='0'),
            u('bank_delete', rec['bank']),
            u('ewallet_update', rec['ewallet'], name='اسم جديد', opening_balance='0'),
            u('ewallet_delete', rec['ewallet']),
            u('fixed_asset_update', rec['asset'], name='اسم جديد'),
            u('fixed_asset_dispose', rec['asset'], disposal_date=day, disposal_amount='0', destination_type='NONE'),
            u('fixed_asset_revert_depreciation', rec['asset'], reason='غلط'),
            u('fixed_asset_revert_disposal', rec['asset'], reason='غلط'),
            u('loan_installment_pay', rec['installment'], payment_date=day, payment_destination='TREASURY',
              treasury=self.box.pk),
            u('loan_revert_installment', rec['loan'], reason='غلط'),
        ]

    def snapshot(self):
        return {m.__name__: list(m.objects.order_by('pk').values()) for m in (
            BankAccount, EWallet, BankReconciliation, FixedAsset, AssetDepreciationLog, Loan, LoanInstallment,
            JournalEntry)}

    # --- he sees it -------------------------------------------------------
    def test_he_opens_the_companys_and_his_own_and_not_the_others(self):
        login(self.client, self.user)
        for url in self.pages(self.shared):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, url)
        for url in self.pages(self.own):
            self.assertEqual(self.client.get(url).status_code, 200, url)
        for url in self.pages(self.other):
            self.assertEqual(self.client.get(url).status_code, 404, url)

    def test_the_bank_card_is_read_only(self):
        login(self.client, self.user)
        r = self.client.get(reverse('accounting:bank_update', args=[self.shared['bank'].pk]))
        self.assertContains(r, COMPANY_LEVEL_MESSAGE)
        self.assertNotContains(r, '<button type="submit" class="btn btn-neon-cyan">حفظ</button>', html=True)
        self.assertTrue(all(f.disabled for f in r.context['form'].fields.values()))

    def test_the_lists_show_his_and_the_companys(self):
        login(self.client, self.user)
        for name, key, kind in (('bank_list', 'banks', 'bank'), ('ewallet_list', 'ewallets', 'ewallet')):
            rows = list(self.client.get(reverse(f'accounting:{name}')).context[key])
            self.assertIn(self.shared[kind], rows)
            self.assertIn(self.own[kind], rows)
            self.assertNotIn(self.other[kind], rows)

    def test_a_new_reconciliation_is_offered_on_his_own_bank_only(self):
        login(self.client, self.user)
        banks = self.client.get(reverse('accounting:bank_reconciliation_list')).context['banks']
        self.assertEqual(list(banks), [self.own['bank']])

    # --- and does nothing to it -------------------------------------------
    def test_every_action_on_the_companys_is_refused_with_the_reason(self):
        login(self.client, self.user)
        before = self.snapshot()
        for url, data in self.actions(self.shared):
            r = self.client.post(url, data, follow=True)
            self.assertEqual(r.status_code, 200, url)
            self.assertIn(COMPANY_LEVEL_MESSAGE, ' '.join(self.said(r)), url)
            self.assertEqual(self.snapshot(), before, url)
        r = self.client.get(reverse('accounting:fixed_asset_update', args=[self.shared['asset'].pk]), follow=True)
        self.assertIn(COMPANY_LEVEL_MESSAGE, ' '.join(self.said(r)))

    def test_his_own_branchs_and_the_admin_never_hear_it(self):
        for user, rec in ((self.user, self.own), (self.admin, self.shared)):
            login(self.client, user)
            actions = [x for x in self.actions(rec) if 'delete' not in x[0]]

            def run(reverts):
                for url, data in actions:
                    if ('revert' in url) == reverts:
                        r = self.client.post(url, data, follow=True)
                        self.assertNotIn(COMPANY_LEVEL_MESSAGE, r.content.decode(), f'{user} {url}')
                rec['installment'].refresh_from_db()
                rec['asset'].refresh_from_db()
                return rec['installment'].is_paid, rec['asset'].status
            self.assertEqual(run(reverts=False), (True, FixedAsset.AssetStatus.DISPOSED), user)
            self.assertEqual(run(reverts=True), (False, FixedAsset.AssetStatus.ACTIVE), user)

    def depreciate(self):
        return self.client.post(reverse('accounting:fixed_asset_depreciation_run'), {
            'year': self.today.year, 'month': self.today.month, 'run_date': self.today.isoformat(), 'notes': ''},
            follow=True)

    def test_his_depreciation_run_takes_his_branchs_assets_only(self):
        login(self.client, self.user)
        r = self.client.get(reverse('accounting:fixed_asset_depreciation_run'))
        self.assertEqual([i['asset'] for i in r.context['preview_items']], [self.own['asset']])
        self.depreciate()
        log = AssetDepreciationLog.objects.get()
        self.assertEqual((log.asset, log.entry.branch), (self.own['asset'], self.a))
        login(self.client, self.admin)                                   # the admin's run takes the rest
        self.depreciate()
        self.assertEqual(AssetDepreciationLog.objects.count(), 3)

    def test_a_run_with_only_the_companys_assets_is_refused(self):
        FixedAsset.objects.filter(pk=self.own['asset'].pk).update(status=FixedAsset.AssetStatus.DISPOSED)
        login(self.client, self.user)
        self.assertIn(COMPANY_LEVEL_MESSAGE, self.said(self.depreciate()))
        self.assertFalse(AssetDepreciationLog.objects.exists())

    # --- what he creates is his branch's ----------------------------------
    def test_a_bank_and_a_wallet_he_creates_are_his_branchs(self):
        login(self.client, self.user)
        for name, model in (('bank_create', BankAccount), ('ewallet_create', EWallet)):
            for i, forged in enumerate(('', self.b.pk)):
                r = self.client.post(reverse(f'accounting:{name}'), {
                    'name': f'{name} {i}', 'opening_balance': '0', 'branch': forged, 'is_active': 'on'})
                self.assertEqual(r.status_code, 302, r.context and r.context['form'].errors)
                self.assertEqual(model.objects.get(name=f'{name} {i}').branch, self.a)

    def test_the_asset_and_loan_forms_hold_his_branch(self):
        login(self.client, self.user)
        for name in ('fixed_asset_create', 'loan_create'):
            r = self.client.get(reverse(f'accounting:{name}'))
            self.assertNotIn('branch', r.context['form'].fields)
            self.assertEqual(r.context['form'].instance.branch, self.a)
            self.assertContains(r, self.a.name)
        r = self.client.get(reverse('accounting:fixed_asset_update', args=[self.own['asset'].pk]))
        self.assertNotIn('branch', r.context['form'].fields)
        login(self.client, self.admin)
        self.assertIn('branch', self.client.get(reverse('accounting:loan_create')).context['form'].fields)

    def manual_entry(self):
        data = {'date': self.today.isoformat(), 'description': 'قيد فرع مزوّر', 'branch': self.b.pk,
                'branch_id': self.b.pk}
        prefix = self.client.get(reverse('accounting:journal_create')).context['items_formset'].prefix
        data.update({f'{prefix}-TOTAL_FORMS': 2, f'{prefix}-INITIAL_FORMS': 0, f'{prefix}-MIN_NUM_FORMS': 0,
                     f'{prefix}-MAX_NUM_FORMS': 1000})
        for i, (code, dr, cr) in enumerate((('5241', '10', '0'), ('3100', '0', '10'))):
            data.update({f'{prefix}-{i}-account': account(code).pk, f'{prefix}-{i}-debit': dr,
                         f'{prefix}-{i}-credit': cr, f'{prefix}-{i}-description': ''})
        return self.client.post(reverse('accounting:journal_create'), data)

    def test_a_manual_entry_with_another_branch_is_booked_on_his(self):
        login(self.client, self.user)
        page = self.client.get(reverse('accounting:journal_create'))
        self.assertContains(page, f'الفرع: {self.a.name}')
        self.assertNotIn('branch', page.context['form'].fields)
        r = self.manual_entry()
        self.assertEqual(r.status_code, 302, r.context and r.context['form'].errors)
        entry = JournalEntry.objects.get(description='قيد فرع مزوّر')
        self.assertEqual((entry.branch, entry.status), (self.a, JournalEntry.POSTED))

    def test_a_manual_entry_by_a_user_without_a_branch_is_refused(self):
        login(self.client, self.nobranch)
        self.assertEqual(self.manual_entry().status_code, 200)
        self.assertFalse(JournalEntry.objects.filter(description='قيد فرع مزوّر').exists())
