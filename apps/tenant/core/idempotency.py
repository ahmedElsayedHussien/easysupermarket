"""Shared idempotency-key helpers for financial transaction endpoints."""
import uuid

from django.db import IntegrityError


def parse_idempotency_key(raw):
    """Parse a raw UUID string (or UUID) into a uuid.UUID, returning None when blank/invalid."""
    if not raw:
        return None
    if isinstance(raw, uuid.UUID):
        return raw
    try:
        return uuid.UUID(str(raw).strip())
    except (ValueError, TypeError, AttributeError):
        return None


def find_by_idempotency_key(model, idem_key, select_related=(), **owner):
    """Look up an existing record by parsed UUID key, or return None. ``owner`` (e.g. created_by=user)
    limits the match to the same user's records: a key never returns someone else's document."""
    if idem_key is None:
        return None
    qs = model.objects.select_related(*select_related) if select_related else model.objects.all()
    return qs.filter(idempotency_key=idem_key, **owner).first()


def new_form_key(request):
    """The key a form page carries in its hidden ``idempotency_key`` input: the one just posted when the
    page is shown again after an error (a re-submit stays the same operation), else a fresh one."""
    posted = parse_idempotency_key(request.POST.get('idempotency_key')) if request.method == 'POST' else None
    return posted or uuid.uuid4()


def run_idempotent(model, raw_key, create_fn, select_related=()):
    """Execute ``create_fn(idem_key)`` once per UUID key, returning ``(obj, deduplicated)``."""
    idem_key = parse_idempotency_key(raw_key)
    existing = find_by_idempotency_key(model, idem_key, select_related=select_related)
    if existing is not None:
        return existing, True
    try:
        return create_fn(idem_key), False
    except IntegrityError:
        if idem_key is not None:
            existing = find_by_idempotency_key(model, idem_key, select_related=select_related)
            if existing is not None:
                return existing, True
        raise


def _error_messages(request):
    """How many ERROR-level messages this request has added so far (read without consuming them)."""
    from django.contrib import messages
    queued = getattr(getattr(request, '_messages', None), '_queued_messages', None) or []
    return sum(1 for m in queued if m.level >= messages.ERROR)


def idempotent_post(view):
    """A form POST runs ONCE per key: the page carries a hidden ``idempotency_key`` (new_form_key). The first
    POST with a key records it (IdempotencyRecord) inside the same transaction as the operation; a second POST
    with the same key by the same user — a double click, a refresh, a resend — is redirected to the first
    result instead of running again. No key (an old form): runs as before. An exception rolls everything back,
    the record too, so the same key can be tried again.

    A guarded view MUST redirect after success (post / redirect / get): the redirect target is the result a
    duplicate is sent to. A 200 response is taken as «the form shown again with errors» — the record is dropped
    and the same key may run again — so a view that renders a receipt directly must redirect to the receipt page
    instead. A redirect is not enough to mean success: when the view added an ERROR message (the usual
    «catch ValidationError -> messages.error -> redirect»), the record is dropped too, so the user can correct
    the form and post the same key again. Old records are deleted by manage.py purge_idempotency_records
    (auto_backup runs it)."""
    from functools import wraps

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if request.method != 'POST':
            return view(request, *args, **kwargs)
        key = parse_idempotency_key(request.POST.get('idempotency_key'))
        if key is None:
            return view(request, *args, **kwargs)
        from django.contrib import messages
        from django.db import transaction
        from django.shortcuts import redirect
        from apps.tenant.core.models import IdempotencyRecord
        user = request.user if getattr(request.user, 'is_authenticated', False) else None

        def already(rec):
            messages.info(request, 'العملية دي اتنفّذت قبل كده — مش هتتكرر.')
            return redirect(rec.response_url or request.path)

        done = IdempotencyRecord.objects.filter(key=key).first()
        if done is not None:
            if done.user_id != (user.pk if user else None):        # a key is never someone else's result
                messages.error(request, 'مفتاح العملية مش صالح — افتح الشاشة من جديد.')
                return redirect(request.path)
            return already(done)
        try:
            with transaction.atomic():
                # the record first: a concurrent POST with the same key waits on it, then finds it
                rec = IdempotencyRecord.objects.create(key=key, user=user, path=request.path[:255])
                errors_before = _error_messages(request)
                response = view(request, *args, **kwargs)
                failed = _error_messages(request) > errors_before
                if 300 <= response.status_code < 400 and response.get('Location') and not failed:
                    rec.response_url = response['Location'][:500]
                    rec.save(update_fields=['response_url'])
                else:
                    # the page was shown again, or an error was reported — nothing done: the same key may be
                    # posted again (corrected)
                    rec.delete()
                return response
        except IntegrityError:
            done = IdempotencyRecord.objects.filter(key=key, user=user).first()
            if done is not None:
                return already(done)
            raise
    return wrapper
