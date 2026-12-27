"""#827 private proof review 8118578166. No constrained-only DCIM grant
can authorize an entire replacement on the strength of has_perm(name).
"""
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.test import TestCase

from dcim.models import Device, DeviceRole, Interface, Rack, Site

from netbox_hedgehog.services import rack_transaction
from netbox_hedgehog.services.rack_calculation import Refused

from .test_rack_local_boundaries import _observe_writes
from .test_rack_local_safety import DCIM
from .test_rack_local_transaction import ScenarioInputs, _isolated_edit, _snapshot, _unchanged


class ProofPermissionTests(ScenarioInputs, TestCase):
    def test_restrict_each_dcim_grant_after_admission(self):
        self.prepare()
        with rack_transaction.proof(plan_id=self.plan.pk, actor_id=self.user.pk) as session:
            for right in DCIM:
                with self.subTest(right=right), _isolated_edit():
                    ticket = session.admit()
                    grant = self.grants[right]
                    grant.constraints = {'pk': -1}
                    grant.save()
                    actor = get_user_model().objects.get(pk=self.user.pk)
                    # This is the exact false positive on the old path.
                    self.assertTrue(actor.has_perm(right))
                    before = _snapshot()
                    for operation in (session.admit, lambda: session.replace(ticket)):
                        with _observe_writes() as attempted, self.assertRaises(PermissionDenied):
                            operation()
                        self.assertEqual(attempted, [])
                        _unchanged(self, before)

    def test_restricted_operator_cannot_begin_pooled_witness(self):
        self.prepare(pooled=True)
        other = Site.objects.create(name='Other site', slug='other-site')
        grant = self.grants['dcim.delete_rack']
        grant.constraints = {'site_id': other.pk}
        grant.save()
        site = Site.objects.create(name='Elsewhere', slug='elsewhere')
        rack = Rack.objects.create(name='external', site=site)
        actor = get_user_model().objects.get(pk=self.user.pk)
        self.assertTrue(actor.has_perm('dcim.delete_rack'))
        self.assertFalse(actor.has_perm('dcim.delete_rack', rack))
        with rack_transaction.proof(plan_id=self.plan.pk, actor_id=self.user.pk) as session:
            with self.assertRaises(PermissionDenied), session.witness_pooled():
                self.fail('Ordinary witness opened with a restricted-only grant')

    def test_untagged_historical_rack_is_never_adopted(self):
        self.prepare()
        site = Site.objects.create(name='Previous', slug='previous')
        rack = Rack.objects.create(name='former', site=site, custom_field_data={'hedgehog_plan_id': str(self.plan.pk)})
        self.assertFalse(rack.tags.exists())
        self.assert_unwitnessed()

    def test_plan_marked_port_on_an_unrelated_device_is_not_empty(self):
        self.prepare()
        site = Site.objects.create(name='Previous', slug='previous')
        role = DeviceRole.objects.create(name='External', slug='external')
        host = Device.objects.create(name='by-others', site=site, role=role,
                                     device_type=self.server.server_device_type, status='active')
        Interface.objects.create(device=host, name='former', type='1000base-t',
                                 custom_field_data={'hedgehog_plan_id': str(self.plan.pk)})
        self.assert_unwitnessed()

    def assert_unwitnessed(self):
        before = _snapshot()
        with rack_transaction.proof(plan_id=self.plan.pk, actor_id=self.user.pk) as session:
            with _observe_writes() as writes, self.assertRaises(Refused) as caught:
                session.admit()
            self.assertEqual([row['code'] for row in caught.exception.errors], ['rack_local_ownership'])
            self.assertEqual(writes, [])
            _unchanged(self, before)
