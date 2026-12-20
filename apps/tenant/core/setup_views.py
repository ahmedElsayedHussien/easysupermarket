"""The activity and the modules of the company (core.modules): the first login's wizard and «النشاط والمميزات» in the
settings. Admins only."""
from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.shortcuts import redirect, render

from . import modules
from .activity_presets import ACTIVITIES, CUSTOM, PRESETS
from .decorators import is_admin_user


def _admin_only(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not is_admin_user(request.user):
            messages.error(request, 'الشاشة دي لمدير النظام بس.')
            return redirect('core:main_screen')
        return view(request, *args, **kwargs)
    return login_required(wrapper)


def _choice(request):
    """(activity, modules) of the posted form; a form without the modules part takes the activity's own list."""
    activity = request.POST.get('activity') or ''
    if 'modules_sent' in request.POST:
        return activity, set(request.POST.getlist('modules'))
    return activity, set(PRESETS[activity].modules) if activity in PRESETS else set()


def _context(activity, keys, **extra):
    return {'activities': ACTIVITIES, 'activity': activity, 'core_modules': modules.CORE,
            'module_rows': [{'module': m, 'on': m.key in keys, 'entitled': modules.entitled(m.key)}
                            for m in modules.OPTIONAL],
            'presets': {a.key: list(a.modules) for a in ACTIVITIES}, **extra}


@_admin_only
def setup_wizard(request):
    """«نشاطك إيه؟» — once, for a new company. Skipping it = «مخصص» with every module on."""
    if modules.company_state().activity:
        return redirect('core:activity_settings')
    activity, keys = '', set()
    if request.method == 'POST':
        activity, keys = (CUSTOM, set(modules.OPTIONAL_KEYS)) if 'skip' in request.POST else _choice(request)
        if activity not in PRESETS:
            messages.error(request, 'اختار نشاطك الأول.')
        else:
            try:
                modules.set_modules(activity, keys, user=request.user, request=request)
                messages.success(request, 'تمام، البرنامج جاهز على نشاطك. تقدر تغيّر المميزات أي وقت من '
                                          'الإعدادات ← النشاط والمميزات.')
                return redirect('core:main_screen')
            except ValidationError as e:
                for message in e.messages:
                    messages.error(request, message)
    return render(request, 'core/setup_wizard.html', _context(activity, keys, title='نشاطك إيه؟'))


@_admin_only
def activity_settings(request):
    """The activity and a switch per module. Nothing is saved before the difference is shown (``step=save``). Switching
    a module off with open work is refused with the list of it; a change of ACTIVITY keeps such a module on."""
    state = modules.company_state()
    activity, keys = state.activity or CUSTOM, state.enabled
    if request.method == 'POST':
        activity, keys = _choice(request)
        new_activity = activity != state.activity
        try:
            if activity not in PRESETS or keys - set(modules.OPTIONAL_KEYS):
                raise ValidationError('نشاط أو وحدة مش معروفة.')
            if request.POST.get('step') == 'save':
                change = modules.set_modules(activity, keys, user=request.user, request=request,
                                             keep_blocked=new_activity)
                for key, reasons in change['blocked'].items():
                    messages.warning(request, f'«{modules.MODULES[key].name}» فضلت مفتوحة: ' + ' — '.join(reasons))
                messages.success(request, 'اتحفظ النشاط والمميزات.')
                return redirect('core:activity_settings')
            change = modules.preview(keys)
            blocked = [{'module': modules.MODULES[k], 'reasons': v} for k, v in change['blocked'].items()]
            return render(request, 'core/activity_preview.html', {
                'title': 'مراجعة التغيير', 'activity': PRESETS[activity], 'old_activity': PRESETS.get(state.activity),
                'new_activity': new_activity, 'opens': change['opens'], 'blocked': blocked,
                'closes': [m for m in change['closes'] if m.key not in change['blocked']],
                'can_save': new_activity or (not blocked and (change['opens'] or change['closes'])),
                'keys': [k for k in modules.OPTIONAL_KEYS if k in keys]})
        except ValidationError as e:
            for message in e.messages:
                messages.error(request, message)
            activity = activity if activity in PRESETS else state.activity or CUSTOM
    return render(request, 'core/activity_settings.html', _context(activity, keys, title='النشاط والمميزات'))
