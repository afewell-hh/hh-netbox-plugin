"""Real export requests must enforce change permission on the requested plan."""

import yaml
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse
from users.models import ObjectPermission

from netbox_hedgehog.models.topology_planning import TopologyPlan
from .test_export_hhfab_gate import _HHFabGateBase


class ExportObjectPermissionTestCase(_HHFabGateBase):
    """Use real generated inventory and the real NetBox permission backend."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.other_plan = TopologyPlan.objects.create(name='Other export permission plan')

    def setUp(self):
        self.user = get_user_model().objects.create_user(username='export-scope-user')

    def grant(self, actions, plan=None):
        permission = ObjectPermission.objects.create(
            name='Export test permission', actions=actions,
            constraints={'pk': plan.pk} if plan is not None else {},
        )
        permission.object_types.add(ContentType.objects.get_for_model(TopologyPlan))
        permission.users.add(self.user)
        self.client.force_login(self.user)

    def export(self, plan):
        return self.client.get(reverse(
            'plugins:netbox_hedgehog:topologyplan_export', args=[plan.pk],
        ))

    def assert_download(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertIn('text/yaml', response['Content-Type'])
        self.assertIn('attachment;', response['Content-Disposition'])
        docs = [d for d in yaml.safe_load_all(response.content) if d]
        for kind, expected in (('Switch', 1), ('Server', 1), ('Connection', 2)):
            self.assertEqual(sum(d.get('kind') == kind for d in docs), expected)

    def test_matching_constrained_change_permission_downloads_real_inventory(self):
        self.grant(['change'], self.plan)
        self.assert_download(self.export(self.plan))

    def test_foreign_constrained_change_permission_cannot_download_inventory(self):
        self.grant(['change'], self.other_plan)
        response = self.export(self.plan)
        self.assertEqual(response.status_code, 403)
        self.assertNotIn('Content-Disposition', response)

    def test_foreign_plan_is_denied_before_export_preconditions(self):
        self.grant(['change'], self.plan)
        response = self.export(self.other_plan)
        self.assertEqual(response.status_code, 403)
        self.assertNotContains(response, 'Device generation has not been run', status_code=403)

    def test_matching_permission_preserves_incomplete_plan_refusal(self):
        self.grant(['change'], self.other_plan)
        response = self.export(self.other_plan)
        self.assertContains(response, 'Device generation has not been run', status_code=400)

    def test_unrestricted_change_permission_still_downloads(self):
        self.grant(['change'])
        self.assert_download(self.export(self.plan))

    def test_view_only_permission_does_not_authorize_export(self):
        self.grant(['view'], self.plan)
        self.assertEqual(self.export(self.plan).status_code, 403)

    def test_user_without_permission_is_denied(self):
        self.client.force_login(self.user)
        self.assertEqual(self.export(self.plan).status_code, 403)
