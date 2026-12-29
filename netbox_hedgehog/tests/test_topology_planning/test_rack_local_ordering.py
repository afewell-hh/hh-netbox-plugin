"""#827: request ordering and rollback. Live PostgreSQL waits are checked separately."""
from contextlib import contextmanager
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.contrib.messages import ERROR, SUCCESS, get_messages
from django.db import connection
from django.test import TestCase
from django.urls import reverse

from core.models import Job
from users.models import ObjectPermission

from netbox_hedgehog.models.topology_planning import (
    GenerationState, PlanServerConnection, PlanSwitchClass, RackAttempt, TopologyPlan,
)
from netbox_hedgehog.services.rack_policy import PENDING
from netbox_hedgehog.utils.topology_calculations import update_plan_calculations

from . import test_rack_local_drafts as drafts
from . import test_rack_local_lifecycle as lifecycle
from .rack_local_fixture import build_legacy_plan
from .test_rack_local_authoring import LOCAL, PREFIX, _HiddenInputs, _management, _second_draft
from .test_rack_local_lifecycle import _dispatch, _url
from .test_rack_local_safety import _stored


@contextmanager
def _trace():
    """Record executed SQL and savepoints, excluding unrelated middleware queries."""
    calls = []

    def observe(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if ('netbox_hedgehog_' in sql or Job._meta.db_table in sql
                or sql.startswith(('INSERT INTO "dcim_', 'DELETE FROM "dcim_', 'INSERT INTO "extras_tag"'))):
            calls.append((sql, params, tuple(connection.savepoint_ids)))
        return result

    with connection.execute_wrapper(observe):
        yield calls


class RequestOrderingTests(TestCase):
    _choose = drafts.RackDraftTests._choose

    def setUp(self):
        lifecycle.RackLocalLifecycleTests.setUp(self)
        self.plan = build_legacy_plan('R2')
        self.server = self.plan.server_classes.get()
        self.row = self.server.connections.get(connection_id='management')
        self.leaf = self.plan.switch_classes.get(switch_class_id='l')

    def _ordered(self, calls, *writes):
        # The TestCase transaction must not substitute for a request's own
        # transaction. Check the same extra savepoint surrounds every write.
        plan = TopologyPlan._meta.db_table
        locks = [(i, scope) for i, (sql, params, scope) in enumerate(calls)
                 if f'FROM "{plan}"' in sql and 'FOR UPDATE' in sql and self.plan.pk in params]
        self.assertTrue(locks, 'No plan row locked')
        index, scope = locks[0]
        self.assertGreater(len(scope), len(connection.savepoint_ids))
        reads = [i for i, (sql, _, _) in enumerate(calls) if sql.startswith('SELECT ') and (
            any(f'FROM "{model._meta.db_table}"' in sql for model in (GenerationState, RackAttempt))
            or (f'FROM "{PlanServerConnection._meta.db_table}"' in sql and 'rack_policy' in sql)
        )]
        self.assertTrue(reads)
        self.assertLess(index, min(reads), 'Eligibility read before plan lock')
        for operation, model in writes:
            prefix = f'{operation} "{model._meta.db_table}"'
            matches = [(i, held) for i, (sql, _, held) in enumerate(calls) if sql.startswith(prefix)]
            self.assertTrue(matches, prefix)
            for position, held in matches:
                self.assertLess(index, position)
                self.assertEqual(held[:len(scope)], scope)

    def test_pooled_and_local_calculate(self):
        for policy, count in [('', 2), (LOCAL, 3)]:
            with self.subTest(policy=policy):
                if policy:
                    self._choose(self.plan, policy)
                with _trace() as calls:
                    response = self.client.post(_url(self.plan, 'recalculate'))
                self.assertRedirects(response, self.plan.get_absolute_url(), fetch_redirect_response=False)
                self.assertTrue(any(m.level == SUCCESS and 'Recalculated 4' in str(m)
                                    for m in get_messages(response.wsgi_request)))
                self.leaf.refresh_from_db()
                self.assertEqual(self.leaf.calculated_quantity, count)
                self._ordered(calls, ('UPDATE', PlanSwitchClass))

    def test_service_locks_before_choosing_the_calculation(self):
        with _trace() as calls:
            result = update_plan_calculations(self.plan)
        self.assertEqual(result['errors'], [])
        self.assertEqual(result['summary']['l']['calculated'], 2)
        self._ordered(calls, ('UPDATE', PlanSwitchClass))

    def test_edit(self):
        path = reverse(PREFIX + 'edit', args=[self.row.pk])
        data = _HiddenInputs(self.client.get(path)).values
        with _trace() as calls:
            response = self.client.post(path, {**data, **_management(self.server), 'rack_policy': LOCAL})
        self.assertEqual(response.status_code, 302)
        self.row.refresh_from_db()
        self.assertEqual(self.row.rack_policy, LOCAL)
        self._ordered(calls, ('UPDATE', PlanServerConnection))

    def test_delete_then_add(self):
        path = reverse(PREFIX + 'delete', args=[self.row.pk])
        with _trace() as deleted:
            response = self.client.post(path, {'confirm': True})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(PlanServerConnection.objects.filter(pk=self.row.pk).exists())
        path = reverse(PREFIX + 'add') + f'?server_class={self.server.pk}'
        data = _HiddenInputs(self.client.get(path)).values
        with _trace() as added:
            response = self.client.post(path, {**data, **_management(self.server), 'rack_policy': LOCAL})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.server.connections.get(connection_id='management').rack_policy, LOCAL)
        self._ordered(deleted, ('DELETE FROM', PlanServerConnection))
        self._ordered(added, ('INSERT INTO', PlanServerConnection))

    def test_queue_and_link_share_the_admission_lock(self):
        with _trace() as calls:
            self._queue()
        self._ordered(calls, ('UPDATE', PlanSwitchClass), ('INSERT INTO', GenerationState),
                      ('INSERT INTO', Job), ('UPDATE', GenerationState))

    def _generated(self):
        update_plan_calculations(self.plan)
        response = self.client.post(_url(self.plan, 'generate'))
        self.assertEqual(response.status_code, 302)
        prior = GenerationState.objects.get(plan=self.plan)
        self.assertEqual((prior.status, prior.device_count, prior.cable_count), ('generated', 14, 20))
        self.assertTrue(prior.snapshot)

    def test_policy_wins_before_admission(self):
        self._generated()
        self._choose(self.plan, LOCAL)
        before = _stored()
        with self.captureOnCommitCallbacks(execute=False) as callbacks, _trace() as calls:
            response = self.client.post(_url(self.plan, 'generate_update'))
        self.assertRedirects(response, self.plan.get_absolute_url(), fetch_redirect_response=False)
        self.assertIn(PENDING, [str(m) for m in get_messages(response.wsgi_request) if m.level == ERROR])
        self.assertEqual(_dispatch(callbacks), [])
        self.assertEqual(_stored(), before)
        self.assertFalse(any(sql.startswith(('INSERT ', 'UPDATE ', 'DELETE ')) for sql, _, _ in calls))
        self._ordered(calls)

    def test_link_failure_rolls_back_state_job_and_dispatch(self):
        self._generated()
        before = _stored()
        linked = []
        save = GenerationState.save

        def interrupt(state, *args, **kwargs):
            result = save(state, *args, **kwargs)
            if state.job_id:
                linked.append(GenerationState.objects.get(pk=state.pk).job.pk)
                raise RuntimeError('after-link-827')
            return result

        with self.captureOnCommitCallbacks(execute=False) as callbacks, \
                patch.object(GenerationState, 'save', autospec=True, side_effect=interrupt):
            with self.assertRaisesRegex(RuntimeError, 'after-link-827'):
                self.client.post(_url(self.plan, 'generate_update'))
        self.assertEqual(len(linked), 1)
        self.assertFalse(Job.objects.filter(pk=linked[0]).exists())
        self.assertEqual(_dispatch(callbacks), [])
        self.assertEqual(_stored(), before)

    def _queue(self):
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            response = self.client.post(_url(self.plan, 'generate_update'))
        state = GenerationState.objects.get(plan=self.plan)
        self.assertEqual(state.status, 'queued')
        self.assertRedirects(response, state.job.get_absolute_url(), fetch_redirect_response=False)
        dispatch, = _dispatch(callbacks)
        self.assertEqual(dispatch.keywords['job'].pk, state.job_id)

    def _busy_requests(self):
        return [
            (reverse(PREFIX + 'edit', args=[self.row.pk]), _management(self.server), 'Cannot modify plan'),
            (reverse(PREFIX + 'delete', args=[self.row.pk]), {'confirm': True}, 'Cannot modify plan'),
            (reverse(PREFIX + 'add') + '?_quickadd=1', {'quickadd-server_class': self.server.pk},
             'Cannot modify plan'),
            (_url(self.plan, 'recalculate'), {}, 'Cannot calculate design'),
            (_url(self.plan, 'generate_update'), {}, 'already queued'),
            (_url(self.plan, 'generate'), {}, 'queued or in progress'),
        ]

    def test_denied_before_lock_or_busy_redirect(self):
        self._queue()
        other = _second_draft(self.plan)
        user = get_user_model().objects.create_user(username='other-planner-827')
        permission = ObjectPermission.objects.create(
            name='other plan only', actions=['change'], constraints={'pk': other.plan_id},
        )
        permission.object_types.add(ContentType.objects.get_for_model(TopologyPlan))
        permission.users.add(user)
        self.client.force_login(user)
        self.assertTrue(user.has_perm('netbox_hedgehog.change_topologyplan', other.plan))
        self.assertFalse(user.has_perm('netbox_hedgehog.change_topologyplan', self.plan))
        before = _stored()
        for url, data, _ in self._busy_requests():
            with self.subTest(url=url), _trace() as calls:
                response = self.client.post(url, data)
                locks = [sql for sql, _, _ in calls if 'FOR UPDATE' in sql]
                self.assertEqual((response.status_code, len(locks)), (403, 0))
        self.assertEqual(_stored(), before)

    def test_admission_wins_and_each_waiter_observes_busy(self):
        self._queue()
        before = _stored()
        for url, data, cause in self._busy_requests():
            with self.subTest(url=url), self.captureOnCommitCallbacks(execute=False) as callbacks:
                with _trace() as calls:
                    response = self.client.post(url, data)
                self.assertRedirects(response, self.plan.get_absolute_url(), fetch_redirect_response=False)
                errors = [str(m) for m in get_messages(response.wsgi_request) if m.level == ERROR]
                self.assertTrue(any(cause in message for message in errors), errors)
                self._ordered(calls)
            self.assertEqual(_dispatch(callbacks), [])
            self.assertEqual(_stored(), before)

    def test_edit_cannot_move_connection_to_another_plan(self):
        other = _second_draft(self.plan)
        path = reverse(PREFIX + 'edit', args=[self.row.pk])
        data = _HiddenInputs(self.client.get(path)).values
        before = _stored()
        response = self.client.post(path, {**data, **_management(other), 'rack_policy': ''})
        self.assertEqual(response.status_code, 200)
        self.assertTrue({'nic', 'target_zone'}.issubset(response.context['form'].errors))
        self.assertEqual(_stored(), before)
