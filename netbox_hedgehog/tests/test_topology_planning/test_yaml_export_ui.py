"""Real generated-inventory YAML downloads and permission checks (DIET-143/139)."""

import yaml
from django.urls import reverse
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType

from users.models import ObjectPermission

from netbox_hedgehog.models.topology_planning import TopologyPlan
from .test_export_hhfab_gate import _HHFabGateBase

User = get_user_model()


class YAMLExportUITestCase(_HHFabGateBase):
    """Exercise the shipped export route using unmocked generated inventory."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.superuser = User.objects.create_user(
            username='yaml-export-ui-admin',
            is_staff=True,
            is_superuser=True,
        )

    def _export(self):
        return self.client.get(reverse(
            'plugins:netbox_hedgehog:topologyplan_export', kwargs={'pk': self.plan.pk},
        ))

    def _assert_download(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'text/yaml; charset=utf-8')
        self.assertIn('attachment;', response['Content-Disposition'])
        self.assertIn('.yaml', response['Content-Disposition'])

    def test_yaml_export_view_loads_successfully(self):
        """A superuser can download YAML from real generated inventory."""
        self.client.force_login(self.superuser)
        self._assert_download(self._export())

    def test_yaml_export_requires_permission(self):
        """A user without plan change permission receives no download."""
        user = User.objects.create_user(username='yaml-export-ui-unprivileged')
        self.client.force_login(user)
        response = self._export()
        self.assertEqual(response.status_code, 403)
        self.assertNotIn('Content-Disposition', response)

    def test_yaml_export_succeeds_with_object_permission(self):
        """Plan-constrained change ObjectPermission authorizes its download."""
        user = User.objects.create_user(username='yaml-export-ui-editor')
        permission = ObjectPermission.objects.create(
            name='Change this export plan',
            actions=['change'],
            constraints={'pk': self.plan.pk},
        )
        permission.users.add(user)
        permission.object_types.add(ContentType.objects.get_for_model(TopologyPlan))
        self.client.force_login(user)
        self._assert_download(self._export())

    def test_yaml_export_contains_valid_yaml(self):
        """The downloaded stream includes the complete minimal generated topology."""
        self.client.force_login(self.superuser)
        response = self._export()
        self._assert_download(response)
        docs = [doc for doc in yaml.safe_load_all(response.content) if doc is not None]
        self.assertTrue(docs)
        self.assertTrue(all(isinstance(doc, dict) for doc in docs))
        for kind, expected in (
            ('Fabric', 0), ('VLANNamespace', 1), ('IPv4Namespace', 1),
            ('Switch', 1), ('Server', 1), ('Connection', 2),
        ):
            with self.subTest(kind=kind):
                self.assertEqual(sum(doc.get('kind') == kind for doc in docs), expected)
