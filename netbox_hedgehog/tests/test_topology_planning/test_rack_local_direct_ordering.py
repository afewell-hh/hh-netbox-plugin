"""#827: synchronous Generate must finish under the same lock as connection edits."""
from unittest.mock import patch

from django.contrib.messages import ERROR, SUCCESS, get_messages
from django.core.exceptions import ValidationError
from django.test import TestCase

from dcim.models import Cable, DeviceRole, Rack, Site
from extras.models import Tag

from netbox_hedgehog.models.topology_planning import GenerationState
from netbox_hedgehog.services.device_generator import DeviceGenerator

from . import test_rack_local_opt_out as opt
from . import test_rack_local_ordering as ordering
from .test_rack_local_boundaries import _observe_writes
from .test_rack_local_contract import PhysicalChecks
from .test_rack_local_lifecycle import _dispatch, _rows
from .test_rack_local_ordering import _trace
from .test_rack_local_transaction_inventory import assert_physical


def _stored():
    return {**opt._snapshot(), **_rows(Site, Tag, DeviceRole)}


class DirectOrderingTests(PhysicalChecks, TestCase):
    setUp = opt.DirectGenerateOptOutTests.setUp
    _plan = opt.DirectGenerateOptOutTests._plan
    _calculate = opt.DirectGenerateOptOutTests._calculate
    _preview = opt.DirectGenerateOptOutTests._preview
    _read = opt.DirectGenerateOptOutTests._read
    _submit = opt.DirectGenerateOptOutTests._submit
    _ordered = ordering.RequestOrderingTests._ordered
    _queue = ordering.RequestOrderingTests._queue

    def _generate(self, *extra):
        with _trace() as calls:
            response = self.client.post(self.url, self.data)
        self.assertRedirects(response, self.plan.get_absolute_url(), fetch_redirect_response=False)
        self.assertTrue(any(m.level == SUCCESS and 'Generation complete' in str(m)
                            for m in get_messages(response.wsgi_request)))
        state = GenerationState.objects.get(plan=self.plan)
        self.assertEqual((state.status, state.sync_display_state()), ('generated', 'in_sync'))
        self.assertNotIn('rack_policy_drafts', state.snapshot)
        assert_physical(self, self.plan, local=False, outside=self.outside)
        self._ordered(calls, *extra, ('INSERT INTO', Rack), ('INSERT INTO', Cable),
                      ('INSERT INTO', GenerationState))

    def test_first_generation_includes_defaults(self):
        self._generate(('INSERT INTO', Site), ('INSERT INTO', Tag))

    def test_replacement_includes_cleanup(self):
        self._submit()
        self._preview(self.plan)  # Consume the previous success message.
        self._generate(('DELETE FROM', Cable), ('DELETE FROM', GenerationState))

    def _interrupt(self, exception):
        before = _stored()
        saved = []
        save = GenerationState.save

        def interrupt(state, *args, **kwargs):
            save(state, *args, **kwargs)
            saved.append(GenerationState.objects.get(pk=state.pk).cable_count)
            self.assertTrue(Site.objects.filter(slug=DeviceGenerator.DEFAULT_SITE_SLUG).exists())
            self.assertTrue(Tag.objects.filter(slug=DeviceGenerator.DEFAULT_TAG_SLUG).exists())
            raise exception

        with patch.object(GenerationState, 'save', autospec=True, side_effect=interrupt):
            response = self.client.post(self.url, self.data)
        self.assertEqual(saved, [20])
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        self.assertEqual([(m.level, str(m)) for m in get_messages(response.wsgi_request)
                          if m.level in (ERROR, SUCCESS)], [(ERROR, 'Generation failed: after-snapshot-827')])
        after = _stored()
        self.assertEqual([key for key in before if before[key] != after[key]], [])

    def test_validation_failure_removes_new_defaults(self):
        self.assertFalse(Site.objects.filter(slug=DeviceGenerator.DEFAULT_SITE_SLUG).exists())
        self.assertFalse(Tag.objects.filter(slug=DeviceGenerator.DEFAULT_TAG_SLUG).exists())
        self._interrupt(ValidationError('after-snapshot-827'))

    def test_unexpected_failure_preserves_previous_installation(self):
        self._submit()
        self._preview(self.plan)  # Consume the previous success message.
        self._interrupt(RuntimeError('after-snapshot-827'))

    def _busy_without_job(self, status):
        self._queue()
        self.assertEqual(GenerationState.objects.filter(plan=self.plan).update(job=None, status=status), 1)
        before = _stored()
        with self.captureOnCommitCallbacks(execute=False) as callbacks, _observe_writes() as writes:
            response = self.client.post(self.url, self.data)
        self.assertRedirects(response, self.plan.get_absolute_url(), fetch_redirect_response=False)
        errors = [str(m) for m in get_messages(response.wsgi_request) if m.level == ERROR]
        self.assertTrue(any('queued or in progress' in m for m in errors), errors)
        self.assertEqual(writes, [])
        self.assertEqual(_dispatch(callbacks), [])
        self.assertEqual(_stored(), before)

    def test_queued_without_job(self):
        self._busy_without_job('queued')

    def test_running_without_job(self):
        self._busy_without_job('in_progress')
