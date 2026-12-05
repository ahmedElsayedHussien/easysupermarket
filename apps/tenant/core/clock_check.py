"""
فحص ساعة الجهاز عند التشغيل.

The application works in Cairo time (settings.TIME_ZONE, tzdata — DST included, +3 in summer since 2023).
Anything that still reads the machine's own clock (the datetime module's own «today», field defaults, the OS scheduler)
goes wrong when the machine is not on Cairo time: a server left on UTC, or a Windows box on «Cairo» with
daylight saving turned off (one hour off all summer). This compares the machine's local clock with the
correct Cairo time and only LOGS a warning — it never stops anything and never touches the database
(AppConfig.ready() runs for every manage.py command, migrations and tests included).
"""
from django.utils import timezone
import datetime
import logging

logger = logging.getLogger('apps.tenant.core.clock')

TOLERANCE = datetime.timedelta(minutes=5)
MESSAGE = 'توقيت الجهاز مش مظبوط على القاهرة'


def clock_offset(machine_now=None, cairo_now=None):
    """machine local time − correct Cairo time (both naive)."""
    from django.utils import timezone
    machine_now = machine_now if machine_now is not None else datetime.datetime.now()
    cairo_now = cairo_now if cairo_now is not None else timezone.localtime().replace(tzinfo=None)
    return machine_now - cairo_now


def check_machine_clock(machine_now=None, cairo_now=None):
    """Log a warning when the machine's clock is more than 5 minutes off Cairo time. Returns the offset, or
    None when it is fine (or could not be checked — never raises)."""
    try:
        offset = clock_offset(machine_now, cairo_now)
    except Exception:                                     # a startup check must never break startup
        logger.debug('machine clock check skipped', exc_info=True)
        return None
    if abs(offset) <= TOLERANCE:
        return None
    minutes = int(offset.total_seconds() // 60)
    logger.warning('%s: ساعة الجهاز %s بـ %d دقيقة عن توقيت القاهرة (TIME_ZONE). اظبط منطقة الجهاز الزمنية '
                   'على القاهرة وفعّل التوقيت الصيفي التلقائي — وإلا «النهارده» في أي حاجة بتقرا ساعة الجهاز '
                   'هتبقى غلط.', MESSAGE, 'متقدمة' if offset > datetime.timedelta(0) else 'متأخرة', abs(minutes))
    return offset
