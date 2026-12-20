from django.contrib.auth import logout

from apps.tenant.core.models import Branch
from apps.tenant.core.access import (
    is_public_request, is_tenant_member, is_tenant_admin, get_employee,
    is_branch_unassigned, BRANCH_UNASSIGNED_MESSAGE,
    get_open_shift_branch, SHIFT_BRANCH_LOCK_MESSAGE, attach_branch_context,
)

import logging

logger = logging.getLogger(__name__)


def _wants_html_page(request):
    if request.method != 'GET':
        return False
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return False
    path = request.path or ''
    if path.startswith(('/static/', '/media/', '/i18n/', '/api/')) or '/api/' in path:
        return False
    accept = request.headers.get('accept', '')
    return 'text/html' in accept


def _add_unassigned_notice(request):
    """Queue the 'no branch' warning once (no duplicates across redirects)."""
    from django.contrib import messages
    storage = getattr(request, '_messages', None)
    if storage is None:
        return
    try:
        pending = list(getattr(storage, '_queued_messages', [])) + list(getattr(storage, '_loaded_messages', []))
        if any(str(m.message) == BRANCH_UNASSIGNED_MESSAGE for m in pending):
            return
    except Exception:
        logger.warning('branch warning: the queued messages could not be read', exc_info=True)
    messages.warning(request, BRANCH_UNASSIGNED_MESSAGE)


def _apply_session_timeout(request):
    """Session lifetime from SystemSetting.session_timeout_hours (only written when it changes)."""
    session = getattr(request, 'session', None)
    if session is None:
        return
    from apps.tenant.core.settings_helpers import setting
    try:
        hours = int(setting('session_timeout_hours', 12) or 12)
    except (TypeError, ValueError):
        return
    seconds = max(1, hours) * 3600
    if session.get('_session_expiry') != seconds:
        session.set_expiry(seconds)


class ModuleMiddleware:
    """A screen of a module that is switched off (core.modules) does not open: a page → «الميزة دي مش مفعّلة», anything
    else (AJAX, JSON, an API with its own token, a posted form of another program) → 403 JSON. Also opens the
    per-request memory of the modules' state."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from apps.tenant.core import modules
        token = modules.begin_request()
        try:
            return self.get_response(request)
        finally:
            modules.end_request(token)

    def process_view(self, request, view_func, view_args, view_kwargs):
        if is_public_request(request):
            return None
        from apps.tenant.core import modules
        match = request.resolver_match
        closed = _closed_modules(match)
        if not closed:
            return None
        user = getattr(request, 'user', None)
        wants_page = _accepts_page(request)
        if wants_page and not (user is not None and user.is_authenticated):
            return None                                    # the view sends a visitor to the login page
        names = ' / '.join(modules.MODULES[k].name for k in closed)
        if wants_page:
            from django.shortcuts import render
            return render(request, 'core/module_off.html', {'title': 'الميزة دي مش مفعّلة', 'module_names': names},
                          status=403)
        from django.http import JsonResponse
        message = f'«{names}» مش مفعّلة — فعّلها من الإعدادات ← النشاط والمميزات (للأدمن).'
        return JsonResponse({'success': False, 'status': 'error', 'error': message, 'message': message,
                             'module': closed[0]}, status=403)


def _closed_modules(match):
    """The modules (all off) that own the screen — () = it opens."""
    from apps.tenant.core import modules
    if match is None or not match.url_name:
        return ()
    if not modules.url_open(match.view_name):
        return modules.owners('urls', match.view_name)
    if match.namespace == 'advanced_reports':              # a ready report / a source of a switched-off module
        kind, key = {'source': ('source', 'dataset'), 'options': ('source', 'dataset'),
                     'preset': ('preset', 'key')}.get(match.url_name, (None, None))
        if kind:
            report = f'{kind}:{match.kwargs.get(key)}'
            if not modules.is_open('reports', report):
                return modules.owners('reports', report)
    return ()


def _accepts_page(request):
    """A browser's own page or form (not a script's call): it can show an HTML answer."""
    if request.headers.get('x-requested-with') == 'XMLHttpRequest' or '/api/' in (request.path or ''):
        return False
    if (request.content_type or '') == 'application/json':
        return False
    return 'text/html' in request.headers.get('accept', '')


class BranchMiddleware:
    """
    1. Tenant membership guard: auth_user is shared by all tenants, so a session
       for a user who has no Employee profile in the current tenant schema (and
       is not a platform superuser) is logged out.
    2. Branch selection: admins may switch branches (or pick "all"); everybody
       else is pinned to their own employee branch, regardless of GET/session.
    3. Sets ``request.branch_restricted`` (True for every non-admin) and
       ``request.allowed_branch_ids`` (None = all branches for admins, [] for a
       non-admin whose account is not linked to an active branch). Non-admins
       without a branch see no branch-scoped data and get a warning banner.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.branch_restricted = False
        request.allowed_branch_ids = None
        request.branch_unassigned = False
        request.branch_locked_by_shift = False
        if is_public_request(request):
            return self.get_response(request)

        user = getattr(request, 'user', None)
        if user is not None and user.is_authenticated and not is_tenant_member(user):
            logout(request)

        user = getattr(request, 'user', None)
        if user is None or not user.is_authenticated:
            request.branch = None
            return self.get_response(request)

        _apply_session_timeout(request)

        if is_tenant_admin(user):
            self._select_admin_branch(request)
        else:
            # Non-admins: always their own branch. Employees without a branch
            # (central administration) get request.branch = None.
            emp = get_employee(user)
            branch = None
            if emp is not None and emp.branch_id:
                branch = Branch.objects.filter(id=emp.branch_id, is_active=True).first()
            request.branch = branch
            if request.session.get('current_branch_id') != (branch.id if branch else None):
                request.session['current_branch_id'] = branch.id if branch else None
            request.branch_restricted = True
            if branch is not None:
                request.allowed_branch_ids = [branch.id]
            elif is_branch_unassigned(request):
                # No branch: nothing branch-scoped is visible.
                request.allowed_branch_ids = []
                request.branch_unassigned = True
                if _wants_html_page(request):
                    _add_unassigned_notice(request)

        # Forms only receive `user`: give them the same branch rule as views.
        attach_branch_context(request)
        return self.get_response(request)

    def _select_admin_branch(self, request):
        allowed_branches = Branch.objects.filter(is_active=True)
        branch_id = request.GET.get('branch')

        # While the user has an OPEN shift, the branch is locked to the shift's
        # branch — no switching (header, ?branch=, "all") until the shift is closed.
        shift_branch = get_open_shift_branch(request.user)
        if shift_branch is not None:
            request.branch = shift_branch
            request.branch_locked_by_shift = True
            if request.session.get('current_branch_id') != shift_branch.id:
                request.session['current_branch_id'] = shift_branch.id
            if branch_id and branch_id != str(shift_branch.id) and _wants_html_page(request):
                from django.contrib import messages
                messages.warning(request, SHIFT_BRANCH_LOCK_MESSAGE.format(branch=shift_branch.name))
            return

        if branch_id:
            if branch_id == 'all':
                request.session['current_branch_id'] = 'all'
            else:
                try:
                    branch = allowed_branches.get(id=int(branch_id))
                    request.session['current_branch_id'] = branch.id
                except (Branch.DoesNotExist, ValueError, TypeError):
                    pass

        session_branch_id = request.session.get('current_branch_id')

        if session_branch_id == 'all':
            request.branch = None
        elif session_branch_id:
            try:
                request.branch = allowed_branches.get(id=session_branch_id)
            except (Branch.DoesNotExist, ValueError, TypeError):
                self._set_default_branch(request, allowed_branches)
        else:
            self._set_default_branch(request, allowed_branches)

    def _set_default_branch(self, request, allowed_branches):
        branch = None
        emp = get_employee(request.user)
        if emp is not None and emp.branch_id:
            branch = allowed_branches.filter(id=emp.branch_id).first()
        if not branch:
            branch = allowed_branches.first()
        request.branch = branch
        if branch:
            request.session['current_branch_id'] = branch.id
