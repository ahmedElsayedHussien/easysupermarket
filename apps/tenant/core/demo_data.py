"""Demo data for one company — through the application's own services and screens (never raw ORM for a document):
the master data (company, branches, money boxes, users, taxes, catalogue, prices, partners, promotion, reasons,
e-invoicing in simulation, opening balances) and, on request, three months of movements. Used by
`manage.py reset_demo` and by its test.

    setup_demo_data(with_transactions=False, keep_users=None, log=print, activity='supermarket')
        -> {'counts', 'users'}    (core.activity_presets: the company gets its modules, and data of those modules only)
    run_checks() -> [{'name', 'ok', 'detail'}]

A flow that lives in a screen only (purchase, POS shift / sale / close, returns, stock adjustment / stock-take,
payroll, e-invoice approval) goes through that screen (Screens: django.test.Client on the company's domain, as a
logged-in user) — the same request the browser sends. A past day: the clock (django.utils.timezone.now) is set to it
while its operations run (on_day). Random choices: random.Random(42) — the same data every time."""
import datetime
import json
import random
from contextlib import contextmanager
from decimal import Decimal as D
from unittest import mock

from django.db import connection
from django.urls import reverse
from django.utils import timezone

from .activity_presets import DEFAULT_DEMO, PRESETS
from .modules import module_enabled as on

PASSWORD = 'Demo@12345'
SEED = 42
COMPANY_TAX_ID = '123456789'


# --- the clock and the screens ------------------------------------------------------------------------------------
@contextmanager
def on_day(day, hour=11):
    """Everything inside runs «on» ``day`` (the document dates, created_at, a shift's times)."""
    moment = timezone.make_aware(datetime.datetime.combine(day, datetime.time(hour, 0)))
    with mock.patch('django.utils.timezone.now', return_value=moment):
        yield


class Screens:
    """The application's screens, called as the browser does (a logged-in user on the company's domain)."""

    def __init__(self):
        from django.test import Client
        from django.test.utils import override_settings
        from apps.public.tenants.models import Domain
        domain = (Domain.objects.filter(tenant__schema_name=connection.schema_name, is_primary=True)
                  .values_list('domain', flat=True).first()) or 'localhost'
        self._hosts = override_settings(ALLOWED_HOSTS=['*'])
        self._hosts.enable()
        self.client = Client(HTTP_HOST=domain)
        self.user = None

    def close(self):
        self._hosts.disable()

    def as_user(self, user):
        self.user = user
        return self

    def _login(self):
        # every request: a session made on the simulated day (one from an earlier day looks expired by then)
        self.client.force_login(self.user, backend='django.contrib.auth.backends.ModelBackend')

    def post(self, name, args=None, data=None, as_json=False):
        from django.contrib.messages import ERROR, api
        url = reverse(name, args=args or [])
        errors, original = [], api.add_message

        def record(request, level, message, *a, **kw):          # the operation's own error messages
            if level == ERROR:
                errors.append(str(message))
            return original(request, level, message, *a, **kw)
        self._login()
        with mock.patch('django.contrib.messages.api.add_message', side_effect=record):
            if as_json:
                r = self.client.post(url, json.dumps(data or {}), content_type='application/json')
            else:
                r = self.client.post(url, data or {})
        if errors and not as_json:
            raise DemoError(f'{name}: {" ".join(errors)}')
        if r.status_code >= 400:
            raise DemoError(f'{name}: HTTP {r.status_code}')
        if as_json:
            body = r.json()
            if body.get('success') is False or body.get('status') == 'error':
                raise DemoError(f'{name}: {body.get("error") or body.get("message")}')
            return body
        return r


class DemoError(Exception):
    pass


# --- the master data ------------------------------------------------------------------------------------------------
class Demo:
    def __init__(self, log=print, keep_users=None, activity=DEFAULT_DEMO):
        self.log = log
        self.activity = activity
        self.keep_users = keep_users or {}
        self.rnd = random.Random(SEED)
        self.today = timezone.localdate()
        self.start = (self.today.replace(day=1) - datetime.timedelta(days=62)).replace(day=1)   # 3 months back
        self.counts = {}
        self.users = {}

    def count(self, label, n=1):
        self.counts[label] = self.counts.get(label, 0) + n

    def modules(self):
        """The company's activity and its modules — first: everything after asks core.modules what to make."""
        from .modules import set_modules
        preset = PRESETS[self.activity]
        set_modules(preset.key, set(preset.modules))
        self.count('وحدات مفتوحة', len(preset.modules))

    # the chart, the reasons, the taxes ----------------------------------------------------------------------
    def foundations(self):
        from apps.tenant.accounting.models import TaxType
        from apps.tenant.accounting.statement_lines import apply_defaults
        from apps.tenant.accounting.taxes import ensure_default_tax_types
        from apps.tenant.core import reasons
        from apps.tenant.core.management.commands.setup_chart_of_accounts import setup_chart_of_accounts_data
        setup_chart_of_accounts_data()
        apply_defaults()
        reasons.ensure_defaults()
        ensure_default_tax_types()
        TaxType.objects.filter(kind='DEDUCT', eta_subtype__in=('W004', 'W010')).update(is_active=True)
        TaxType.objects.filter(kind='ADD', eta_subtype='V009').update(is_active=True)
        self.taxes = {t.eta_subtype: t for t in TaxType.objects.filter(is_active=True)}
        self.count('ضرايب مفعّلة', len(self.taxes))

    def company(self):
        from apps.tenant.core.models import SystemSetting
        from apps.tenant.einvoicing.models import TaxIntegrationSettings
        s = SystemSetting.get_settings()
        s.store_name, s.tax_number = 'شركة مسار التجريبية', COMPANY_TAX_ID
        s.store_address, s.store_phone = 'شارع التحرير، الدقي، الجيزة', '0233334444'
        s.save()
        if not on('einvoicing'):
            return
        TaxIntegrationSettings.objects.update_or_create(id=1, defaults=dict(
            client_id='demo-client', company_id=COMPANY_TAX_ID, taxpayer_activity_code='4711',
            enable_einvoicing=True, mode=TaxIntegrationSettings.SIMULATION, governate='الجيزة',
            region_city='الدقي', street='شارع التحرير', building_number='10', branch_code='0'))

    def branches(self):
        from apps.tenant.accounting.models import BankAccount, EWallet, POSMachine, Treasury
        from apps.tenant.core.models import Branch
        from apps.tenant.inventory.models import Warehouse
        self.main = Branch.objects.create(name='الفرع الرئيسي', code='MAIN', address='الدقي')
        # one branch without the branches' module: «المعادي» is then the main branch itself
        two = on('multi_branch')
        self.maadi = Branch.objects.create(name='فرع المعادي', code='MAADI', address='المعادي') if two else self.main
        self.wh_main = Warehouse.objects.create(branch=self.main, name='مخزن الفرع الرئيسي', code='WH-MAIN')
        self.wh_maadi = Warehouse.objects.create(branch=self.maadi, code='WH-MAADI',
                                                 name='مخزن المعادي' if two else 'مخزن المحل')
        if on('damaged'):
            self.dmg_main = Warehouse.objects.create(branch=self.main, name='توالف الفرع الرئيسي', code='DMG-MAIN',
                                                     is_damaged=True)
            Branch.objects.filter(pk=self.main.pk).update(damaged_warehouse=self.dmg_main)
        day = self.start
        self.box_main = Treasury.objects.create(name='خزنة الفرع الرئيسي', branch=self.main,
                                                opening_balance=D('20000'), opening_balance_date=day)
        self.box_maadi = Treasury.objects.create(name='خزنة المعادي' if two else 'خزنة الكاشير', branch=self.maadi,
                                                 opening_balance=D('10000'), opening_balance_date=day)
        self.bank = BankAccount.objects.create(name='البنك الأهلي — حساب جاري', opening_balance=D('50000'),
                                               opening_balance_date=day)
        self.wallet = EWallet.objects.create(name='فودافون كاش الشركة', opening_balance=D('0'))
        self.machine = POSMachine.objects.create(name='ماكينة فيزا الرئيسي', machine_type='BANK_VISA', branch=self.main)
        for b, box in ((self.main, self.box_main), (self.maadi, self.box_maadi)):
            Branch.objects.filter(pk=b.pk).update(default_pos_treasury=box)
        self.count('فروع', Branch.objects.count())
        self.count('مخازن', Warehouse.objects.count())
        self.count('خزن وبنوك ومحافظ', 4)

    def people(self):
        """The demo users: made when missing; an existing one gets its role, branch and van again (never an old
        link to a branch that is gone). The company's other users are linked again with the role they had."""
        from django.contrib.auth.models import Permission, User
        from apps.tenant.core.forms import save_user_permissions
        from apps.tenant.core.models import Employee
        from apps.tenant.core.permission_catalog import role_defaults_ids
        from apps.tenant.core.usernames import namespace_username
        from apps.tenant.invoicing import van_services as van
        from apps.tenant.invoicing.models import SalesRep
        defaults = role_defaults_ids()
        plan = [('admin', 'ADMIN', self.main, 'مدير', 'النظام', ()),
                ('accountant', 'ACCOUNTANT', self.main, 'محاسب', 'الشركة', ()),
                ('cashier1', 'CASHIER', self.main, 'كاشير', 'الرئيسي', ()),
                ('cashier2', 'CASHIER', self.maadi, 'كاشير', 'المعادي', ()),
                ('rep1', 'SALES_REP', self.main, 'مندوب', 'المبيعات', ('invoicing.use_rep_app',)),
                ('manager', 'MANAGER', self.main, 'مدير', 'الفرع', ('core.view_cost_figures',))]
        plan = [row for row in plan if row[1] != 'SALES_REP' or on('sales_reps')]
        for name, role, branch, first, last, extra in plan:
            username = namespace_username(name)
            user, _ = User.objects.get_or_create(username=username)
            user.first_name, user.last_name, user.is_active = first, last, True
            user.is_superuser = user.is_staff = False
            user.set_password(PASSWORD)
            user.save()
            Employee.objects.update_or_create(user=user, defaults={'role': role, 'branch': branch,
                                                                    'base_salary': D('6000')})
            perms = Permission.objects.filter(id__in=defaults.get(role, []))
            save_user_permissions(user, role, perms)
            for code in extra:
                app, codename = code.split('.')
                user.user_permissions.add(Permission.objects.get(content_type__app_label=app, codename=codename))
            self.users[name] = user
        if on('sales_reps'):
            rep_user = self.users['rep1']
            self.rep = SalesRep.objects.create(employee=rep_user.employee_profile, source_warehouse=self.wh_main)
            van.ensure_rep_setup(self.rep, create_van=True, create_treasury=True)
            self.rep.refresh_from_db()
        demo = {namespace_username(n) for n, *_ in plan}
        for username, role in self.keep_users.items():
            if username in demo:
                continue
            user = User.objects.filter(username=username).first()
            if user is not None:
                Employee.objects.get_or_create(user=user, defaults={'role': role, 'branch': self.main})
        self.count('مستخدمين', len(plan))

    def catalogue(self):
        from apps.tenant.inventory.models import Brand, Category, Product, ProductUoM, UnitOfMeasure
        piece, _ = UnitOfMeasure.objects.get_or_create(name='قطعة', defaults={'eta_code': 'EA'})
        carton, _ = UnitOfMeasure.objects.get_or_create(name='كرتونة', defaults={'eta_code': 'CT'})
        drinks = Category.objects.create(name='مشروبات')
        soft = Category.objects.create(name='مياه غازية', parent=drinks)
        cans = Category.objects.create(name='كانز', parent=soft)
        food = Category.objects.create(name='أغذية')
        dairy = Category.objects.create(name='ألبان', parent=food)
        cleaning = Category.objects.create(name='منظفات')
        devices = Category.objects.create(name='أجهزة كهربائية')
        brands = [Brand.named(n) for n in ('الضحى', 'جهينة', 'سامسونج')]
        rows = [  # name, category, brand, price, cost, taxable, carton
            ('كولا كانز 330 مل', cans, None, '12', '8', True, 24), ('سبرايت كانز 330 مل', cans, None, '12', '8', True, 24),
            ('مياه غازية 1 لتر', soft, None, '20', '14', True, 12), ('عصير مانجو 1 لتر', drinks, brands[1], '35', '26', True, 12),
            ('مياه معدنية 1.5 لتر', drinks, None, '8', '5', False, 12),
            ('لبن كامل الدسم 1 لتر', dairy, brands[1], '40', '31', False, 12),
            ('زبادي 105 جم', dairy, brands[1], '9', '6', False, 24), ('جبنة بيضاء 500 جم', dairy, brands[0], '55', '42', True, 12),
            ('أرز مصري 1 كجم', food, brands[0], '38', '30', False, 12), ('مكرونة 400 جم', food, brands[0], '15', '11', False, 24),
            ('زيت عباد الشمس 1 لتر', food, brands[0], '85', '68', True, 12), ('سكر 1 كجم', food, None, '36', '30', False, 12),
            ('شاي 250 جم', food, None, '60', '45', True, 24), ('بن مطحون 200 جم', food, None, '120', '90', True, 12),
            ('مسحوق غسيل 2.5 كجم', cleaning, None, '210', '160', True, 6), ('سائل أطباق 1 لتر', cleaning, None, '45', '32', True, 12),
            ('مطهر 1 لتر', cleaning, None, '55', '40', True, 12), ('مناديل 10 علب', cleaning, None, '95', '72', True, 6),
            ('صابون 4 قطع', cleaning, None, '50', '36', True, 12), ('مكواة بخار', devices, brands[2], '1450', '1150', True, None),
            ('غلاية كهرباء', devices, brands[2], '950', '740', True, None), ('خلاط', devices, brands[2], '1850', '1450', True, None),
            ('شاحن موبايل', devices, brands[2], '350', '250', True, None),
        ]
        self.products = []
        for i, (name, cat, brand, price, cost, taxable, per_carton) in enumerate(rows, start=1):
            p = Product.objects.create(name=name, category=cat, brand=brand, sale_price=D(price), is_taxable=taxable,
                                       barcode=f'62210000{i:05d}', egs_code=f'EG-{COMPANY_TAX_ID}-P{i:03d}',
                                       egs_status='APPROVED', has_expiry=i in (6, 7))
            ProductUoM.objects.create(product=p, uom=piece, is_base=True, conversion_factor=D('1'))
            if per_carton:
                ProductUoM.objects.create(product=p, uom=carton, is_base=False, conversion_factor=D(per_carton),
                                          barcode=f'62219000{i:05d}')
            p.demo_cost = D(cost)
            self.products.append(p)
        self.phone = Product.objects.create(name='موبايل جالاكسي A15', category=devices, brand=brands[2],
                                            sale_price=D('7500'), is_taxable=True, product_type='SERIALIZED',
                                            has_serial=True, barcode='6221000099001',
                                            egs_code=f'EG-{COMPANY_TAX_ID}-PHONE', egs_status='APPROVED')
        ProductUoM.objects.create(product=self.phone, uom=piece, is_base=True, conversion_factor=D('1'))
        from apps.tenant.accounting.models import Account
        self.transport = Product.objects.create(name='خدمة نقل', category=devices, sale_price=D('150'),
                                                is_taxable=False, product_type='SERVICE', barcode='6221000099002',
                                                egs_code=f'EG-{COMPANY_TAX_ID}-TRANS', egs_status='APPROVED',
                                                expense_account=Account.objects.filter(code='5350').first())
        ProductUoM.objects.create(product=self.transport, uom=piece, is_base=True, conversion_factor=D('1'))
        for cat in Category.objects.all():
            cat.egs_code, cat.egs_status = f'EG-{COMPANY_TAX_ID}-C{cat.pk}', 'APPROVED'
            cat.save(update_fields=['egs_code', 'egs_status'])
        self.count('فئات', Category.objects.count())
        self.count('ماركات', len(brands))
        self.count('أصناف', len(self.products) + 2)

    def prices(self):
        from apps.tenant.pricing.models import CustomerSector, PriceList, PriceListItem
        self.wholesale_sector = CustomerSector.objects.create(name='جملة')
        if not on('pricelists'):
            return
        # stopped: a general list in force would override the cards' and the branches' prices
        base = PriceList.objects.create(name='الأسعار الأساسية', code='BASE', list_type=PriceList.GENERAL,
                                        is_active=False)
        wholesale = PriceList.objects.create(name='قايمة الجملة', code='WHOLESALE', list_type=PriceList.SECTOR,
                                             sector=self.wholesale_sector)
        for p in self.products:
            PriceListItem.objects.create(price_list=base, product=p, pricing_method=PriceListItem.FIXED,
                                         custom_price=p.sale_price)
            PriceListItem.objects.create(price_list=wholesale, product=p, pricing_method=PriceListItem.DISCOUNT,
                                         discount_percentage=D('10'))
        self.count('قوايم أسعار', 2)

    def partners(self):
        from apps.tenant.invoicing import route_services
        from apps.tenant.partners.models import Partner
        wht = {k: v for k, v in self.taxes.items() if k.startswith('W')}
        mk = Partner.objects.create
        self.company_customer = mk(name='شركة النور للتجارة', partner_type='CUSTOMER', is_taxable=True,
                                   tax_id='223344556', address='مدينة نصر', eta_governate='القاهرة',
                                   eta_region_city='مدينة نصر', eta_building_number='5', credit_limit=D('50000'),
                                   default_deduct_tax=wht.get('W002'))
        self.wholesale_customer = mk(name='سوبر ماركت الأمل (جملة)', partner_type='CUSTOMER', is_taxable=True,
                                     tax_id='334455667', sector=self.wholesale_sector, credit_limit=D('30000'),
                                     address='المعادي', eta_governate='القاهرة', eta_region_city='المعادي',
                                     eta_building_number='12')
        self.person = mk(name='أحمد محمود', partner_type='CUSTOMER', is_taxable=False, phone='01000000001')
        self.small_credit = mk(name='بقالة السعادة', partner_type='CUSTOMER', is_taxable=False,
                               credit_limit=D('2000'), payment_terms_days=15)
        self.cash = Partner.cash_customer()
        self.goods_supplier = mk(name='شركة التوزيع المتحدة', partner_type='SUPPLIER', is_taxable=True,
                                 tax_id='445566778')
        self.services_supplier = mk(name='شركة الشحن السريع', partner_type='SUPPLIER', is_taxable=True,
                                    tax_id='556677889', default_deduct_tax=wht.get('W004'))
        self.small_supplier = mk(name='مورد الألبان المحلي', partner_type='SUPPLIER', is_taxable=False)
        route = [self.person, self.small_credit, self.wholesale_customer]
        if on('sales_reps'):
            route_services.transfer_customers(route, self.rep)
            for day, partner in enumerate(route):
                partner.refresh_from_db()
                route_services.add_stop(self.rep, partner, day)
        self.count('عملاء', 5)
        self.count('موردين', 3)

    def promotion(self):
        if not on('promotions'):
            return
        from apps.tenant.pricing import promotions as promos
        from apps.tenant.pricing.models import Promotion
        p = self.products[0]
        promos.save_promotion(Promotion(name='اشتري 10 خد 1 — كولا', buy_product=p, buy_qty=D('10'), free_product=p,
                                        free_qty=D('1'), for_rep_app=True, for_office=True, date_from=self.start), [])
        self.count('عروض', 1)

    def opening(self):
        """The opening stock in both warehouses (the opening stock service), with expiry on two products."""
        from apps.tenant.services.opening_stock_service import update_or_create_product_opening_stock
        admin = self.users['admin']
        for i, p in enumerate(self.products):
            for wh, qty in ((self.wh_main, 120 + 10 * (i % 5)), (self.wh_maadi, 60 + 5 * (i % 4))):
                res = update_or_create_product_opening_stock(p, wh, D(qty), p.demo_cost, user=admin,
                                                             reason='رصيد افتتاحي — بيانات تجريبية')
                if p.has_expiry and res.get('batch') is not None:
                    res['batch'].expiry_date = self.today + datetime.timedelta(days=45)
                    res['batch'].save(update_fields=['expiry_date'])
        self.count('أرصدة افتتاحية أصناف', 2 * len(self.products))

    # --- the movements ----------------------------------------------------------------------------------------------
    def days(self, n):
        span = (self.today - self.start).days
        picks = sorted(self.rnd.sample(range(1, span), min(n, span - 1)))
        return [self.start + datetime.timedelta(days=d) for d in picks]

    def transactions(self):
        screens = Screens()
        try:
            Movements(self, screens).run()
        finally:
            screens.close()

    def summary(self):
        return {'counts': self.counts, 'users': sorted(self.users)}


class Movements:
    """Three months of the company's work, day by day, through its services and screens."""

    def __init__(self, demo, screens):
        self.d, self.s = demo, screens
        self.rnd = demo.rnd
        self.sales = []
        self.purchases = []

    def run(self):
        d = self.d
        days = d.days(12)
        with on_day(days[0]):
            self.serial_purchase()
            self.purchase(d.goods_supplier, d.wh_main, d.main, lines=d.products[:8], qty=40)
            self.purchase(d.services_supplier, d.wh_main, d.main, lines=[], qty=0, service=True)
            if on('sales_reps'):
                self.load_van()
        for n, day in enumerate(days[1:], start=1):
            with on_day(day):
                self.office_sale(day, discount=n % 4 == 0)
                if on('pos'):
                    self.pos_shift(d.users['cashier1'], d.main, d.wh_main, d.box_main)
                    if n % 2:
                        self.pos_shift(d.users['cashier2'], d.maadi, d.wh_maadi, d.box_maadi)
                if on('sales_reps'):
                    self.rep_day()
                if n % 3 == 0:
                    self.purchase(d.small_supplier, d.wh_maadi, d.maadi, lines=d.products[5:8], qty=20)
                if n == 3:
                    self.vouchers(day)
                    if on('cheques'):
                        self.cheques(day)
                if n == 4:
                    self.returns()
                    self.cancel_one()
                if n == 5:
                    self.expenses(day)
                    self.transfer(day)
                if n == 6:
                    self.stock_count(day)
                    self.damaged(day)
                if n == 7:
                    if on('maintenance'):
                        self.maintenance()
                    if on('rentals'):
                        self.rental(day)
        with on_day(days[-1]):
            if on('hr_payroll'):
                self.payroll()
            if on('einvoicing'):
                self.einvoices()

    # purchases ---------------------------------------------------------------------------------------------------
    def purchase(self, supplier, warehouse, branch, lines, qty, service=False):
        d = self.d
        data = {'invoice_type': 'PURCHASE', 'supplier_id': supplier.pk, 'warehouse_id': warehouse.pk,
                'branch_id': branch.pk, 'payment_type': 'CREDIT', 'discount_percentage': '0',
                'product_id[]': [], 'quantity[]': [], 'price[]': [], 'uom_id[]': [], 'expiry_date[]': []}
        for p in lines:
            data['product_id[]'].append(p.pk)
            data['quantity[]'].append(str(qty))
            data['price[]'].append(str(p.demo_cost))
            data['uom_id[]'].append('')
            data['expiry_date[]'].append((timezone.localdate() + datetime.timedelta(days=60)).isoformat()
                                         if p.has_expiry else '')
        if service:                    # goods from the goods supplier carried by the services supplier: its bill
            data['product_id[]'] += [d.transport.pk]
            data['quantity[]'] += ['1']
            data['price[]'] += ['500']
            data['uom_id[]'] += ['']
            data['expiry_date[]'] += ['']
        self.s.as_user(d.users['admin']).post('invoicing:purchase_invoice', data=data)
        d.count('فواتير شراء')

    def serial_purchase(self):
        d = self.d
        data = {'invoice_type': 'PURCHASE', 'supplier_id': d.goods_supplier.pk, 'warehouse_id': d.wh_main.pk,
                'branch_id': d.main.pk, 'payment_type': 'CREDIT', 'discount_percentage': '0',
                'product_id[]': [d.phone.pk], 'quantity[]': ['3'], 'price[]': ['6200'], 'uom_id[]': [''],
                'expiry_date[]': [''],
                'imei_1_line_0[]': ['356000000000001', '356000000000002', '356000000000003'],
                'imei_2_line_0[]': ['', '', ''], 'serial_line_0[]': ['SN-A15-1', 'SN-A15-2', 'SN-A15-3']}
        self.s.as_user(d.users['admin']).post('invoicing:purchase_invoice', data=data)
        d.count('فواتير شراء')

    # sales -------------------------------------------------------------------------------------------------------
    def office_sale(self, day, discount=False):
        from apps.tenant.core import reasons
        from apps.tenant.invoicing.office_sale import post_office_sale, save_office_sale
        d = self.d
        customer = self.rnd.choice([d.company_customer, d.wholesale_customer, d.person])
        picks = self.rnd.sample(d.products[:19], 3)
        lines = [{'product_id': p.pk, 'qty': str(self.rnd.randint(2, 8))} for p in picks]
        if discount:
            lines[0].update(discount_pct='12', discount_reason_id=reasons.system('DIS_VIP').pk)
        data = {'partner_id': customer.pk, 'warehouse_id': d.wh_main.pk, 'date': day, 'payment': 'CREDIT',
                'lines': lines}
        if self.rnd.random() < 0.15 and customer.pk != d.person.pk:
            data['lines'] = [{'product_id': d.products[0].pk, 'qty': '10'}]            # earns the promotion
        inv = post_office_sale(save_office_sale(data, d.users['admin']), d.users['admin'])
        self.sales.append(inv)
        d.count('فواتير بيع مكتب')

    def pos_shift(self, cashier, branch, warehouse, box):
        from apps.tenant.invoicing import shift_services
        from apps.tenant.invoicing.models import POSSession
        d = self.d
        s = self.s.as_user(cashier)
        s.post('invoicing:pos_open_shift', data={'treasury_id': box.pk})
        session = POSSession.objects.filter(user=cashier, status=POSSession.OPEN).latest('pk')
        for _ in range(self.rnd.randint(2, 4)):
            picks = self.rnd.sample(d.products[:19], 2)
            cart = []
            for p in picks:
                item = {'product_id': p.pk, 'quantity': self.rnd.randint(1, 4), 'unit_price': str(p.sale_price),
                        'discount_percent': 0, 'tax_rate': 14 if p.is_taxable else 0}
                cart.append(item)
            s.post('invoicing:complete_sale', data={
                'cart': cart, 'payment_type': 'CASH', 'warehouse_id': warehouse.pk, 'branch_id': branch.pk,
                'treasury_id': box.pk, 'invoice_type': 'SALE', 'discount_percentage': 0}, as_json=True)
            d.count('فواتير نقطة بيع')
        expected = shift_services.shift_cash_summary(session)['expected_balance']
        s.post('invoicing:pos_close_shift', data={'session_id': session.pk, 'actual_balance': str(expected)})
        d.count('ورديات')

    def load_van(self):
        from apps.tenant.invoicing import van_services as van
        d = self.d
        rows = [{'product_id': p.pk, 'qty': '30'} for p in self.van_products()]
        order = van.create_loading_request(d.rep, rows, d.users['rep1'])
        van.approve_loading(order, {line.pk: line.requested_qty for line in order.lines.all()}, d.users['admin'])
        van.issue_loading(order, d.users['admin'])
        d.count('تحميل عربية المندوب')

    def van_products(self):
        return [p for p in self.d.products[:10] if not p.has_expiry][:6]

    def rep_day(self):
        from apps.tenant.invoicing import van_services as van
        d = self.d
        customer = self.rnd.choice([d.person, d.small_credit, d.wholesale_customer])
        rows = [{'product_id': p.pk, 'qty': str(self.rnd.randint(1, 3))} for p in self.rnd.sample(self.van_products(), 2)]
        sale = van.rep_sale(d.rep, d.users['rep1'], rows, partner=customer, payment='CREDIT')
        d.count('فواتير المندوب')
        van.rep_collect(d.rep, d.users['rep1'], customer, min(sale.total_amount, D('50')))
        d.count('تحصيلات المندوب')
        cash = van.cash_balance(d.rep)
        if cash > 0:
            van.post_handover(d.rep, cash, user=d.users['admin'], treasury=d.box_main)
            d.count('توريدات المندوب')
        from apps.tenant.invoicing import rep_day
        day = rep_day.end_day(d.rep, user=d.users['rep1'])
        rep_day.close_rep_day(day, {}, rep_day.version(d.rep), d.users['admin'])            # the van counted as the books
        d.count('أيام مندوب مقفولة')

    # returns, cancellations --------------------------------------------------------------------------------------
    def returns(self):
        from apps.tenant.core import reasons
        d = self.d
        sale = self.sales[0]
        line = sale.lines.filter(is_bonus=False).first()
        self.s.as_user(d.users['admin']).post('invoicing:process_invoice_return', args=[sale.pk], as_json=True, data={
            'items': [{'line_id': line.pk, 'quantity': '1'}], 'payment_type': 'CREDIT',
            'reason_id': reasons.system('RET_DEFECT').pk})
        d.count('مرتجعات بيع')
        from apps.tenant.invoicing.models import Invoice
        purchase = Invoice.objects.filter(invoice_type='PURCHASE', status='POSTED', partner=d.goods_supplier,
                                          lines__serial_item__isnull=True).order_by('pk').first()
        pline = purchase.lines.first()
        self.s.post('invoicing:process_invoice_return', args=[purchase.pk], as_json=True, data={
            'items': [{'line_id': pline.pk, 'quantity': '2'}], 'payment_type': 'CREDIT'})
        d.count('مرتجعات شراء')

    def cancel_one(self):
        from apps.tenant.core import reasons
        from apps.tenant.services.invoice_service import cancel_invoice
        d = self.d
        sale = self.sales[-1]
        cancel_invoice(sale.pk, user=d.users['admin'], reason=reasons.system('CAN_ENTRY_ERROR'))
        d.count('فواتير ملغية')

    # money ---------------------------------------------------------------------------------------------------------
    def vouchers(self, day):
        from apps.tenant.accounting.models import Voucher
        d = self.d
        receipt = Voucher.objects.create(voucher_type=Voucher.RECEIPT, amount=D('1000'), partner=d.company_customer,
                                         account=d.company_customer.receivable_account, payment_method=Voucher.CASH,
                                         treasury=d.box_main, branch=d.main, date=day, description='تحصيل دفعة')
        receipt.confirm_voucher()
        payment = Voucher.objects.create(voucher_type=Voucher.PAYMENT, amount=D('2000'), partner=d.goods_supplier,
                                         account=d.goods_supplier.payable_account,
                                         payment_method=Voucher.BANK_TRANSFER, bank_account=d.bank, branch=d.main,
                                         date=day, description='سداد دفعة للمورد')
        payment.confirm_voucher()
        d.count('سندات', 2)

    def cheques(self, day):
        from apps.tenant.accounting.models import Cheque, ChequeType
        d = self.d
        admin = d.users['admin']
        collected = Cheque.objects.create(cheque_type=ChequeType.RECEIVABLE, cheque_number='100201', amount=D('1500'),
                                          received_date=day, due_date=day, partner=d.company_customer,
                                          drawer_bank_name='بنك مصر')
        collected.action_receive(user=admin)
        Cheque.objects.get(pk=collected.pk).action_confirm_collection(destination=d.bank, clearance_date=day,
                                                                      user=admin)
        waiting = Cheque.objects.create(cheque_type=ChequeType.RECEIVABLE, cheque_number='100202', amount=D('800'),
                                        received_date=day, due_date=d.today + datetime.timedelta(days=20),
                                        partner=d.wholesale_customer, drawer_bank_name='البنك الأهلي')
        waiting.action_receive(user=admin)
        d.count('شيكات', 2)

    def expenses(self, day):
        from apps.tenant.accounting.models import Account, Expense
        d = self.d
        for code, amount, branch, box in (('5241', '1200', d.main, d.box_main), ('5230', '6000', d.maadi, d.box_maadi)):
            e = Expense.objects.create(branch=branch, expense_account=Account.objects.get(code=code),
                                       payment_account=box.account, amount=D(amount), date=day,
                                       description='مصروف تجريبي')
            e.confirm_expense(d.users['admin'])
            d.count('مصروفات')

    # stock ---------------------------------------------------------------------------------------------------------
    def transfer(self, day):
        from apps.tenant.inventory.transfer_services import post_transfer
        d = self.d
        p = d.products[2]
        post_transfer(d.wh_main, d.wh_maadi, [{'product': p, 'uom': None, 'factor': D('1'), 'qty': D('10'),
                                               'base_qty': D('10')}], user=d.users['admin'], date=day,
                      notes='تحويل تجريبي')
        d.count('تحويلات مخزنية')

    def stock_count(self, day):
        """A stock-take of two products in the main warehouse (the working branch's): one short, one over."""
        d = self.d
        a, b = d.products[11], d.products[12]
        data = {'warehouse': d.wh_main.pk, 'date': day.isoformat(), 'reason': 'جرد دوري', 'action': 'save_and_confirm',
                'product_id[]': [a.pk, b.pk],
                'physical_qty[]': [str(a.get_stock(d.wh_main) - 2), str(b.get_stock(d.wh_main) + 1)],
                'unit_cost[]': ['', '']}
        self.s.as_user(d.users['admin']).post('inventory:stocktake', data=data)
        d.count('جرد')

    def damaged(self, day):
        from apps.tenant.core import reasons
        from apps.tenant.inventory.models import StockAdjustment
        d = self.d
        s = self.s.as_user(d.users['admin'])
        s.post('inventory:adjustment_create', data={
            'warehouse': d.wh_main.pk, 'reason': 'تالف في المخزن', 'date': day.isoformat(), 'adjustment_type': 'OUT',
            'product_id[]': [d.products[5].pk], 'uom_id[]': [''], 'quantity[]': ['3'], 'unit_cost[]': [''],
            'reason_id[]': [reasons.system('ADJ_DAMAGED').pk]})
        adj = StockAdjustment.objects.filter(adjustment_type='OUT', status='DRAFT').latest('pk')
        s.post('inventory:adjustment_confirm', args=[adj.pk])
        d.count('تسويات تالف')

    # maintenance, rentals, payroll, e-invoices -------------------------------------------------------------------
    def maintenance(self):
        from apps.tenant.maintenance.models import MaintenanceTicket, TicketPart
        d = self.d
        ticket = MaintenanceTicket.objects.create(branch=d.main, customer=d.person, device_model='غلاية كهرباء',
                                                  issue_description='مش بتسخن', labor_cost=D('150'),
                                                  estimated_cost=D('400'))
        TicketPart.objects.create(ticket=ticket, product=d.products[22], warehouse=d.wh_main, quantity=D('1'),
                                  selling_price=D('350'))
        ticket.refresh_from_db()
        ticket.deliver(d.users['admin'], payment_method='CASH', treasury=d.box_main)
        d.count('تذاكر صيانة')

    def rental(self, day):
        from apps.tenant.rentals.models import Equipment, Rental
        d = self.d
        equipment = Equipment.objects.create(name='مولد كهرباء صغير', code='EQ-1', daily_rate=D('300'),
                                             purchase_cost=D('15000'))
        rental = Rental.objects.create(equipment=equipment, customer=d.company_customer, days_rented=3,
                                       start_date=day, payment_method='CREDIT', created_by=d.users['admin'])
        rental.post_rental(d.users['admin'])
        d.count('عقود إيجار')

    def payroll(self):
        from apps.tenant.hr.models import Payroll
        from apps.tenant.hr.payroll_payments import pay_salaries
        d = self.d
        last = d.today.replace(day=1) - datetime.timedelta(days=1)        # last month (its last day is past)
        s = self.s.as_user(d.users['admin'])
        s.post('hr:payroll_process', data={'month': last.month, 'year': last.year})
        payrolls = list(Payroll.objects.filter(month=last.month, year=last.year))
        for p in payrolls:
            s.post('hr:payroll_confirm', args=[p.pk])
        payrolls = Payroll.objects.filter(month=last.month, year=last.year, journal_entry__isnull=False)
        if payrolls.exists():
            pay_salaries(payrolls, last.year, last.month, None, d.bank, user=d.users['admin'])   # salaries from the bank
        d.count('مرتبات', payrolls.count())

    def einvoices(self):
        from apps.tenant.einvoicing.models import EInvoiceLog
        from django.db.models import Q
        from apps.tenant.inventory.models import Product
        d = self.d
        # what the system made on its own since (the rental's «إيجار معدات», maintenance's service): an approved code
        for p in Product.objects.filter(Q(egs_code='') | Q(egs_code__isnull=True)):
            p.egs_code, p.egs_status = f'EG-{COMPANY_TAX_ID}-X{p.pk}', 'APPROVED'
            p.save(update_fields=['egs_code', 'egs_status'])
        s = self.s.as_user(d.users['admin'])
        for log in EInvoiceLog.objects.filter(status='WAITING_APPROVAL').order_by('pk'):
            s.post('einvoicing:approve_invoice', args=[log.pk])
            s.post('einvoicing:confirm_eta_submission', args=[log.pk])
            d.count('فواتير إلكترونية في المحاكاة')


def setup_demo_data(with_transactions=False, keep_users=None, log=print, activity=DEFAULT_DEMO):
    d = Demo(log=log, keep_users=keep_users, activity=activity)
    with on_day(d.start):
        for step in (d.modules, d.foundations, d.company, d.branches, d.people, d.catalogue, d.prices, d.partners,
                     d.promotion, d.opening):
            log(f'… {step.__name__}')
            step()
    if with_transactions:
        log('… الحركة على آخر 3 شهور')
        d.transactions()
    return d.summary()


def run_checks():
    """The five checks after the data: each {'name', 'ok', 'detail'}."""
    from apps.tenant.accounting.models import StockValueAlert
    from apps.tenant.accounting.statement_lines import unclassified_with_postings
    from apps.tenant.accounting.statements import statement_balance
    from apps.tenant.core.reports_views.taxes import tax_reconciliation
    today = timezone.localdate()
    out = []
    balance = statement_balance(today)
    totals = balance['totals']
    out.append({'name': 'الميزانية متوازنة', 'ok': all(balance['balanced']),
                'detail': f'الأصول {totals["total_assets"][0]:,.2f} = الخصوم وحقوق الملكية '
                          f'{totals["total_liabilities_and_equity"][0]:,.2f}'})
    from apps.tenant.inventory.stock_value import pool_gaps
    pools = pool_gaps()                 # 1140 with the sound warehouses, 1141 with the damaged ones — each alone
    out.append({'name': 'قيمة المخزون = حساب 1140 (و1141 للتالف)', 'ok': all(abs(p[3]) < D('0.01') for p in pools),
                'detail': ' — '.join(f'{p[0]}: المخزون {p[1]:,.2f} / الحساب {p[2]:,.2f}' for p in pools)})
    rows = tax_reconciliation(today.replace(month=1, day=1) - datetime.timedelta(days=366), today)
    gaps = [r for r in rows if abs(r.get('difference') or 0) >= D('0.01')]
    out.append({'name': 'تقرير الضرايب مطابق للدفاتر', 'ok': not gaps,
                'detail': 'الفرق صفر' if not gaps else '، '.join(f'{r["account"]}: {r["difference"]}' for r in gaps)})
    stray = unclassified_with_postings()
    out.append({'name': 'كل الحسابات اللي عليها حركة متصنّفة', 'ok': not stray,
                'detail': 'مفيش' if not stray else '، '.join(f'{a.code} {a.name}' for a in stray)})
    alerts = StockValueAlert.objects.filter(reviewed=False).count()
    out.append({'name': 'مفيش تنبيهات فروق قيمة مخزون', 'ok': alerts == 0, 'detail': f'{alerts} تنبيه'})
    return out
