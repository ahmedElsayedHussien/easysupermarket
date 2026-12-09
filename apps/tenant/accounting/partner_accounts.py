"""Partner accounts in the right place of the chart: a customer's receivable account under the receivables account
(1130 — or the one mapped to it), a supplier's payable account under the payables account (2110). One elsewhere
(say under 1210) lands in the wrong line of the balance sheet.

    misplaced()          [{'partner', 'role', 'account', 'parent', 'target', 'movable', 'why'}]
    fix(apply=False)     the moves (in the tree only — every entry stays as it is); applied with apply=True
"""


def _roots():
    from apps.tenant.services.journal_service import _get_system_account
    return {'receivable': _get_system_account('1130'), 'payable': _get_system_account('2110')}


def _under(account, root):
    return (account.tree_id == root.tree_id and account.lft >= root.lft and account.rght <= root.rght)


def misplaced():
    from apps.tenant.partners.models import Partner
    roots = _roots()
    out = []
    partners = Partner.objects.select_related('receivable_account__parent', 'payable_account__parent')
    for p in partners:
        for role, field, label in (('receivable', 'receivable_account', 'عميل'), ('payable', 'payable_account', 'مورد')):
            acc, root = getattr(p, field), roots[role]
            if acc is None or root is None or acc.pk == root.pk or _under(acc, root):
                continue
            movable = acc.account_type == root.account_type and not acc.children.exists()
            why = '' if movable else ('نوعه مختلف عن حساب الذمم' if acc.account_type != root.account_type
                                      else 'تحته حسابات تانية')
            out.append({'partner': p, 'role': label, 'account': acc, 'parent': acc.parent, 'target': root,
                        'movable': movable, 'why': why})
    return out


def fix(apply=False):
    """[(line of text)] — what is (or would be) moved; an account that cannot move is reported, never touched."""
    from django.core.exceptions import ValidationError
    from django.db import transaction
    lines = []
    for m in misplaced():
        acc, target = m['account'], m['target']
        where = f'{acc.code} {acc.name} ({m["role"]}: {m["partner"].name}) — تحت {m["parent"].code if m["parent"] else "—"}'
        if not m['movable']:
            lines.append(f'✖ {where}: ما يتنقلش ({m["why"]}) — راجعه يدوي.')
            continue
        if not apply:
            lines.append(f'→ {where} ← هيتنقل تحت {target.code} {target.name}')
            continue
        try:
            with transaction.atomic():                       # one account at a time: a refusal moves nothing else
                acc.parent = target
                acc.save()
            lines.append(f'✔ {where} ← اتنقل تحت {target.code} {target.name}')
        except ValidationError as e:
            lines.append(f'✖ {where}: ما اتنقلش — {" ".join(e.messages)}')
    return lines
