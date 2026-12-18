"""A ticket's technician is one of its branch's employees: the list offers no other, the server takes no other."""
from django.test import TestCase
from django.urls import reverse

from apps.tenant.core.tests.factories import build_world, login, make_branch, make_user
from apps.tenant.maintenance.models import MaintenanceTicket

PERMS = ('maintenance.add_maintenanceticket', 'maintenance.view_maintenanceticket',
         'maintenance.change_maintenanceticket')


class TechnicianBranchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.w = build_world()
        cls.clerk = make_user('desk', role='MANAGER', branch=cls.w.branch, perms=PERMS)
        cls.ours = make_user('tech_a', role='CASHIER', branch=cls.w.branch)
        cls.theirs = make_user('tech_b', role='CASHIER', branch=make_branch('فرع ب'))

    def open(self, technician):
        login(self.client, self.clerk)
        return self.client.post(reverse('maintenance:ticket_create'), {
            'customer_id': self.w.customer.pk, 'technician_id': technician.pk, 'device_model': 'GUARD-PHONE',
            'issue_description': 'شاشة'})

    def test_the_list_and_the_server(self):
        login(self.client, self.clerk)
        offered = list(self.client.get(reverse('maintenance:ticket_create')).context['technicians'])
        self.assertIn(self.ours, offered)
        self.assertNotIn(self.theirs, offered)
        self.open(self.theirs)
        self.assertFalse(MaintenanceTicket.objects.exists())                 # refused
        self.open(self.ours)
        ticket = MaintenanceTicket.objects.get()
        self.assertEqual(ticket.technician, self.ours)
        r = self.client.post(reverse('maintenance:ticket_edit', args=[ticket.pk]),
                             {'field': 'technician_id', 'value': self.theirs.pk})
        self.assertEqual(r.status_code, 400)
        ticket.refresh_from_db()
        self.assertEqual(ticket.technician, self.ours)
        self.assertNotIn(self.theirs, list(self.client.get(
            reverse('maintenance:ticket_detail', args=[ticket.pk])).context['technicians']))
