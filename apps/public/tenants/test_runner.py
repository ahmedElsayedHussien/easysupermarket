"""
Tenant-aware Django test runner for PostgreSQL + django-tenants.

Creates and activates a default test tenant (`schema_name='test'`) with domains
`testserver`, `localhost`, and `127.0.0.1` so both ORM tests and Django test
`Client()` requests route inside the tenant schema.
"""
from django.db import connection
from django.db.models.signals import post_migrate
from django.test.runner import DiscoverRunner, ParallelTestSuite, _init_worker

_restoring_tenant = False


def ensure_test_tenant(schema_name='test', domains=('testserver', 'localhost', '127.0.0.1'), verbosity=0):
    """Ensure the PostgreSQL test tenant and its primary domain exist and are active."""
    global _restoring_tenant
    if not hasattr(connection, 'set_tenant') or _restoring_tenant:
        return None

    from apps.public.tenants.models import Domain, Tenant

    _restoring_tenant = True
    try:
        connection.set_schema_to_public()
        tenant = Tenant.objects.filter(schema_name=schema_name).first()
        if tenant is None:
            tenant = Tenant(
                schema_name=schema_name,
                name='Test Supermarket',
                owner_name='Test Owner',
                owner_email='owner@test.local',
            )
            tenant.auto_create_schema = True
            tenant.save(verbosity=verbosity)

        for idx, domain_name in enumerate(domains):
            Domain.objects.get_or_create(
                domain=domain_name,
                defaults={'tenant': tenant, 'is_primary': idx == 0},
            )

        connection.set_tenant(tenant)
        return tenant
    finally:
        _restoring_tenant = False


# the second company of the isolation tests (core.tests.test_tenant_isolation): its own schema and domain
COMPANY_B = {'schema': 'test_b', 'domain': 'company-b.localhost'}


def ensure_company_b(verbosity=0):
    """The second company: its schema is created (all the migrations) once per database and kept by --keepdb. The
    active company does not change."""
    from apps.public.tenants.models import Domain, Tenant
    global _restoring_tenant
    active, was = connection.tenant, _restoring_tenant
    _restoring_tenant = True                   # the new schema's own post_migrate must not switch the company
    connection.set_schema_to_public()
    try:
        tenant = Tenant.objects.filter(schema_name=COMPANY_B['schema']).first()
        if tenant is None:
            tenant = Tenant(schema_name=COMPANY_B['schema'], name='Test Company B', owner_name='Owner B',
                            owner_email='owner-b@test.local')
            tenant.save(verbosity=verbosity)
        Domain.objects.get_or_create(domain=COMPANY_B['domain'], defaults={'tenant': tenant, 'is_primary': True})
        return tenant
    finally:
        _restoring_tenant = was
        connection.set_tenant(active)


def _post_migrate_restore_test_tenant(sender, **kwargs):
    """Re-seed the test tenants after TransactionTestCase flushes public schema tables."""
    from django_tenants.utils import schema_exists

    if _restoring_tenant or not schema_exists('test'):
        return
    ensure_test_tenant(verbosity=0)
    if schema_exists(COMPANY_B['schema']):
        ensure_company_b()


def _invoice_source_guard(sender, instance, **kwargs):
    """Tests only: an Invoice the APPLICATION creates must say where it was made (Invoice.source). A new path that
    forgets it fails the test that runs it, naming the file and line. Invoices a test or a factory creates itself
    are not checked."""
    import inspect
    from pathlib import Path
    from django.conf import settings
    if not instance._state.adding or instance.source != instance.SOURCE_UNKNOWN:
        return
    apps_dir = (Path(settings.BASE_DIR) / 'apps').resolve()
    for frame in inspect.stack()[1:]:
        path = Path(frame.filename).resolve()
        if apps_dir not in path.parents:
            continue
        rel = path.relative_to(settings.BASE_DIR).as_posix()
        if '/tests/' in rel or path.name.startswith('test') or path.name in ('factories.py', 'test_runner.py'):
            return                                   # made by a test / a factory: not an application path
        if path.name == 'models.py' and frame.function == 'save':
            continue                                 # Invoice.save itself: look at who called it
        raise AssertionError(f'فاتورة اتعملت من غير مصدر (Invoice.source = UNKNOWN) في {rel}:{frame.lineno} — '
                             'كل مسار بيعمل فاتورة لازم يحدد مصدرها.')


# --- أسباب الحركات: a test that is not about the reason sends the default one --------------------------------------
# A screen that asks for a reason (a return, a cancellation, a stock adjustment line, a large discount) gets the
# default reason (core.tests.factories.TEST_REASON_CODES) when the request does not carry the key at all. A test
# about the reason sends the key itself (an empty value: refused, like a user who chose none).
_DEFAULT_REASONS = {'on': True}


class default_reasons_off:
    """``with default_reasons_off():`` — the requests go exactly as the test (the browser) sends them."""

    def __enter__(self):
        _DEFAULT_REASONS['on'] = False
        return self

    def __exit__(self, *exc):
        _DEFAULT_REASONS['on'] = True
        return False


def _reason_id(kind):
    from apps.tenant.core.tests.factories import test_reason
    return str(test_reason(kind).pk)


def _fill_json(body, fill):
    import json
    if isinstance(body, (bytes, str)):
        try:
            data = json.loads(body or '{}')
        except ValueError:
            return body
        if not isinstance(data, dict):
            return body
        fill(data)
        return json.dumps(data)
    if isinstance(body, dict):
        body = dict(body)
        fill(body)
    return body


def _lines_need(key, kind):
    def fill(lines):
        for line in lines or []:
            if isinstance(line, dict) and key not in line:
                line[key] = _reason_id(kind)
    return fill


def _with_default_reasons(path, data, content_type):
    """The request's data with the default reasons it lacks (see above)."""
    from urllib.parse import urlsplit
    from django.urls import Resolver404, resolve
    try:
        name = resolve(urlsplit(path).path).view_name
    except Resolver404:
        return data
    is_json = 'json' in (content_type or '')

    def form(**fields):
        nonlocal data
        if hasattr(data, 'copy') and hasattr(data, 'setlist'):           # a QueryDict / MultiValueDict
            data = data.copy()
            for k, v in fields.items():
                if k not in data:
                    data.setlist(k, v if isinstance(v, list) else [v])
        else:
            data = dict(data or {})
            for k, v in fields.items():
                data.setdefault(k, v)

    if name == 'invoicing:process_invoice_return':
        data = _fill_json(data, lambda d: d.setdefault('reason_id', _reason_id('RETURN')))
    elif name == 'invoicing:cancel_invoice':
        if is_json:
            data = _fill_json(data, lambda d: d.setdefault('reason_id', _reason_id('CANCEL')))
        else:
            form(reason_id=_reason_id('CANCEL'))
    elif name == 'invoicing:sales_return_no_invoice':
        form(reason_id=_reason_id('RETURN'))
    elif name == 'invoicing:rep_app_invoice':
        if (data or {}).get('action') == 'cancel':
            form(reason_id=_reason_id('CANCEL'))
    elif name == 'invoicing:quotation_convert':
        form(discount_reason_id=_reason_id('DISCOUNT'))
    elif name == 'inventory:adjustment_create':
        products = data.getlist('product_id[]') if hasattr(data, 'getlist') else (data or {}).get('product_id[]') or []
        products = products if isinstance(products, (list, tuple)) else [products]
        form(**{'reason_id[]': [_reason_id('STOCK_ADJ')] * len(products)})
    elif name == 'invoicing:complete_sale':
        data = _fill_json(data, lambda d: _lines_need('discount_reason_id', 'DISCOUNT')(d.get('cart')))
    elif name == 'invoicing:rep_app_sell':
        def fill(d):
            if d.get('mode') == 'return':
                d.setdefault('reason_id', _reason_id('RETURN'))
            _lines_need('reason_id', 'DISCOUNT')(d.get('cart'))
        data = _fill_json(data, fill)
    elif name in ('invoicing:office_sale_create', 'invoicing:office_sale_edit'):
        payload = (data or {}).get('payload') if hasattr(data, 'get') else None
        if isinstance(payload, str):
            filled = _fill_json(payload, lambda d: _lines_need('discount_reason_id', 'DISCOUNT')(d.get('lines')))
            data = dict(data.items()) if not isinstance(data, dict) else dict(data)
            data['payload'] = filled
    return data


def _install_default_reasons():
    from django.test import Client
    if getattr(Client.post, '_with_default_reasons', False):
        return
    original = Client.post

    def post(self, path, data=None, content_type=None, *args, **kwargs):
        if content_type is None and 'json' in str(kwargs.get('CONTENT_TYPE', '')):
            content_type = kwargs['CONTENT_TYPE']
        if _DEFAULT_REASONS['on']:
            data = _with_default_reasons(path, data, content_type)
        if content_type is None:
            return original(self, path, data, *args, **kwargs)
        return original(self, path, data, content_type, *args, **kwargs)
    post._with_default_reasons = True
    Client.post = post


def _connect_test_signals():
    _install_default_reasons()
    from django.db.models.signals import pre_save
    from apps.tenant.invoicing.models import Invoice
    pre_save.connect(_invoice_source_guard, sender=Invoice, dispatch_uid='easysupermarket_invoice_source_guard')
    post_migrate.connect(_post_migrate_restore_test_tenant, dispatch_uid='easysupermarket_restore_test_tenant')


def _tenant_init_worker(*args, **kwargs):
    """A parallel worker (``manage.py test --parallel``): Django's own set-up (its copy of the test database),
    then the same as the main process — the test tenant's schema active and the test-only guards connected."""
    _init_worker(*args, **kwargs)
    ensure_test_tenant(verbosity=0)
    _connect_test_signals()


class TenantParallelTestSuite(ParallelTestSuite):
    init_worker = _tenant_init_worker


class TenantAwareTestRunner(DiscoverRunner):
    """DiscoverRunner that provisions and maintains a test tenant on PostgreSQL."""

    parallel_test_suite = TenantParallelTestSuite

    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        _install_default_reasons()
        from django.db.models.signals import pre_save
        from apps.tenant.invoicing.models import Invoice
        pre_save.connect(_invoice_source_guard, sender=Invoice, dispatch_uid='easysupermarket_invoice_source_guard')

    def teardown_test_environment(self, **kwargs):
        from django.db.models.signals import pre_save
        from apps.tenant.invoicing.models import Invoice
        pre_save.disconnect(sender=Invoice, dispatch_uid='easysupermarket_invoice_source_guard')
        super().teardown_test_environment(**kwargs)

    def _drop_worker_copies(self):
        """--keepdb keeps the main test database (its migrations applied) but would also keep the workers' copies
        from an earlier run — without the migrations since. They are dropped, so each run copies the current one."""
        if self.parallel <= 1 or connection.vendor != 'postgresql':
            return
        base = connection.settings_dict.get('TEST', {}).get('NAME') or 'test_' + connection.settings_dict['NAME']
        with connection._nodb_cursor() as cursor:
            for n in range(1, self.parallel + 1):
                cursor.execute('DROP DATABASE IF EXISTS %s' % connection.ops.quote_name(f'{base}_{n}'))

    def setup_databases(self, **kwargs):
        self._drop_worker_copies()
        old_config = super().setup_databases(**kwargs)
        ensure_test_tenant(verbosity=max(0, self.verbosity - 1))
        if connection.vendor == 'postgresql':
            ensure_company_b()                 # in the kept database: the next run's workers copy it ready
        post_migrate.connect(
            _post_migrate_restore_test_tenant,
            dispatch_uid='easysupermarket_restore_test_tenant',
        )
        return old_config

    def teardown_databases(self, old_config, **kwargs):
        post_migrate.disconnect(dispatch_uid='easysupermarket_restore_test_tenant')
        connection.set_schema_to_public()
        return super().teardown_databases(old_config, **kwargs)
