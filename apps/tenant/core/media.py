"""
Uploaded files, one folder per company, served only through a checked view.

* ``TenantFileSystemStorage`` (STORAGES['default']) saves every new upload under
  ``MEDIA_ROOT/<schema>/<upload_to>/…`` — the name kept in the database starts with the schema.
* ``serve_media`` replaces django.views.static.serve (development and SERVE_MEDIA): logged in, the file
  belongs to the current company, and the folder's own rule allows the user. Anything else is 404 / 403
  — a path outside the company's folder is always 404 (it might as well not exist).
* ``move_media_to_tenants`` (command) moves the files uploaded before this into their company folder.

Files uploaded before the move (names without the schema) are still served, but only when a row of the
current company points at exactly that name.
"""
import mimetypes
import os
import posixpath

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.core.files.storage import FileSystemStorage
from django.db import connection
from django.http import FileResponse, Http404, HttpResponseForbidden

# (app_label, model, field, upload_to folder)
FILE_FIELDS = (
    ('inventory', 'Product', 'image', 'products'),
    ('core', 'SystemSetting', 'company_logo', 'company'),
    ('accounting', 'Cheque', 'attachment', 'cheques'),
    ('hr', 'EmployeeDocument', 'file', 'employee_docs'),
)


def tenant_folder():
    """The current company's folder under MEDIA_ROOT: its schema ('default' without schemas, e.g. SQLite)."""
    schema = getattr(connection, 'schema_name', None)
    return schema or 'default'


def _in_tenant_folder(name):
    folder = tenant_folder()
    name = (name or '').replace('\\', '/')
    return name if name.startswith(folder + '/') else posixpath.join(folder, name)


class TenantFileSystemStorage(FileSystemStorage):
    """Every save (a FileField or default_storage directly) lands under the current company's folder."""
    def generate_filename(self, filename):
        return _in_tenant_folder(super().generate_filename(filename))

    def save(self, name, content, max_length=None):
        return super().save(_in_tenant_folder(name) if name else name, content, max_length=max_length)


# ---------------------------------------------------------------------------
# who may open what
# ---------------------------------------------------------------------------
def _employee_doc_allowed(user, name):
    from apps.tenant.hr.models import EmployeeDocument
    if user.has_perm('hr.view_employeeprofile'):
        return True
    return EmployeeDocument.objects.filter(file=name, employee__user=user).exists()


def _allowed(user, kind, name):
    from .decorators import is_admin_user
    if is_admin_user(user):
        return True
    if kind == 'employee_docs':
        return _employee_doc_allowed(user, name)
    if kind == 'cheques':
        from apps.tenant.accounting.allocation_services import scope_cheques
        from apps.tenant.accounting.models import Cheque
        return (user.has_perm('accounting.view_cheque')
                and scope_cheques(Cheque.objects.filter(attachment=name), user).exists())
    return kind in ('products', 'company')         # any logged-in user of the company


def _clean(path):
    """The relative POSIX path, or None when it is absolute / climbs out / looks odd."""
    path = (path or '').replace('\\', '/')
    if not path or path.startswith('/') or ':' in path or '\x00' in path:
        return None
    parts = path.split('/')
    if any(p in ('', '.', '..') for p in parts):
        return None
    return '/'.join(parts)


def _legacy_owner(name):
    """A file uploaded before the per-company folders: (folder kind) when a row of this company uses it."""
    from django.apps import apps
    for app_label, model, field, kind in FILE_FIELDS:
        if name.startswith(kind + '/') and apps.get_model(app_label, model)._default_manager.filter(**{field: name}).exists():
            return kind
    return None


def serve_media(request, path):
    from .access import is_public_request, is_tenant_member
    if not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    if is_public_request(request) or not is_tenant_member(request.user):
        raise Http404
    name = _clean(path)
    if name is None:
        raise Http404
    folder = tenant_folder()
    parts = name.split('/')
    if parts[0] == folder and len(parts) >= 3:
        kind = parts[1]
    else:
        kind = _legacy_owner(name)
        if kind is None:
            raise Http404                       # another company's file, or nothing of ours
    root = os.path.realpath(settings.MEDIA_ROOT)
    full = os.path.realpath(os.path.join(root, *parts))
    base = os.path.join(root, folder) if parts[0] == folder else root
    if os.path.commonpath([full, base]) != base or not os.path.isfile(full):
        raise Http404
    if not _allowed(request.user, kind, name):
        return HttpResponseForbidden('عفواً، لا تملك صلاحية فتح الملف ده.')
    kind_type = mimetypes.guess_type(full)[0] or ''
    inline = kind_type.startswith('image/') and kind_type != 'image/svg+xml' or kind_type == 'application/pdf'
    # anything else (html, svg, …) is downloaded, never rendered on the application's own origin
    response = FileResponse(open(full, 'rb'), as_attachment=not inline, filename=os.path.basename(full))
    response['Cache-Control'] = 'private, max-age=3600'
    response['X-Content-Type-Options'] = 'nosniff'
    return response
