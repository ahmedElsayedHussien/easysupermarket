"""The document date a stock movement belongs to: the posting of a document (an invoice, a transfer, a stock
adjustment) runs inside ``stock_document_date(doc.date)`` and every movement it creates — whichever engine
function makes it — is stamped with that date; a movement with no dated document gets today's local date."""
from contextlib import contextmanager
from contextvars import ContextVar

_DOCUMENT_DATE = ContextVar('stock_document_date', default=None)


@contextmanager
def stock_document_date(date):
    token = _DOCUMENT_DATE.set(date)
    try:
        yield
    finally:
        _DOCUMENT_DATE.reset(token)


def current_document_date():
    from django.utils import timezone
    return _DOCUMENT_DATE.get() or timezone.localdate()
