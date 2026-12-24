"""Browser coverage for generation, rejection and plan-scoped regeneration.

The historical preview test IDs now exercise the expectation modal. The live
server submits real jobs to a private RQ queue serviced against Django's test DB.
"""

import os
import signal
import unittest
from unittest.mock import patch
from uuid import uuid4

import django_rq
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.management import call_command
from django.db import connection
from django.urls import reverse
from django_rq.settings import QUEUES
from rq import SimpleWorker

from core.models import Job
from dcim.models import Cable, Device, Interface
from netbox_hedgehog.models.topology_planning import GenerationState, TopologyPlan

from .helpers import create_base_test_data, cleanup_base_test_data, get_test_server_nic

# Conditional import - allows module to load even when Playwright isn't installed
try:
    from playwright.sync_api import sync_playwright, expect
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False
    sync_playwright = None
    expect = None

User = get_user_model()

# Check for opt-in environment variable to enable E2E tests
RUN_E2E_TESTS = os.environ.get('RUN_E2E_TESTS', 'false').lower() == 'true'


@unittest.skipUnless(
    RUN_E2E_TESTS and PLAYWRIGHT_AVAILABLE,
    "E2E tests disabled. Set RUN_E2E_TESTS=true and install Playwright to enable."
)
class GenerateDevicesE2ETestCase(StaticLiveServerTestCase):
    """
    E2E tests for Generate Devices workflow using Playwright.

    These tests launch a real browser and verify the complete generation workflow.
    """

    @classmethod
    def setUpClass(cls):
        """Set up Playwright browser"""
        super().setUpClass()

        cls.playwright = sync_playwright().start()
        headless = os.environ.get('PLAYWRIGHT_HEADLESS', 'true').lower() == 'true'
        # --disable-dev-shm-usage: the container's default /dev/shm (64MB)
        # is too small for Chromium's shared memory use; without this flag
        # the browser process crashes on launch with no catchable exception.
        cls.browser = cls.playwright.chromium.launch(
            headless=headless,
            args=["--disable-dev-shm-usage"],
        )
        cls.context = cls.browser.new_context()

    @classmethod
    def tearDownClass(cls):
        """Clean up Playwright resources"""
        cls.context.close()
        cls.browser.close()
        cls.playwright.stop()
        super().tearDownClass()

    def _fixture_teardown(self):
        """Django derives allow_cascade from available_apps, which this
        suite does not restrict, so it defaults to False and a plain
        TRUNCATE fails on a tag-through table with a foreign key:
        "cannot truncate a table referenced in a foreign key constraint".
        Same class of issue already fixed for HardProcessLossTestCase in
        test_interchange/test_atomicity.py, there for
        netbox_hedgehog_vpc_tags -> netbox_hedgehog_vpc; here for
        netbox_hedgehog_connection_tags -> netbox_hedgehog_connection.
        """
        for db_name in self._databases_names(include_mirrors=False):
            call_command(
                "flush", verbosity=0, interactive=False, database=db_name,
                reset_sequences=False, allow_cascade=True,
                inhibit_post_migrate=False,
            )

    def setUp(self):
        """Set up test user, test data, and browser page"""
        # StaticLiveServerTestCase shares the process (and DB settings) with
        # this thread. Route NetBox's queue lookup before any browser action.
        with connection.cursor() as cursor:
            cursor.execute('SELECT current_database()')
            database = cursor.fetchone()[0]
        self.assertEqual(database, connection.settings_dict['NAME'])
        self.assertTrue(database.startswith('test_'), database)
        queue_name = f'diet812-{uuid4().hex}'
        self.enterContext(patch.dict(QUEUES, {queue_name: dict(QUEUES['default'], ASYNC=True)}))
        self.queue = django_rq.get_queue(queue_name)
        self.assertEqual(self.queue.job_ids, [])
        self.addCleanup(self.queue.delete)

        def private_queue(model):
            # Executed in the live request thread before Job.enqueue saves.
            with connection.cursor() as cursor:
                cursor.execute('SELECT current_database()')
                self.assertEqual(cursor.fetchone(), (database,))
            return queue_name

        self.enterContext(patch('core.models.jobs.get_queue_for_model', private_queue))

        # Create superuser for testing
        self.user = User.objects.create_user(
            username='e2e_generate_test_user',
            password='testpassword123',
            is_staff=True,
            is_superuser=True
        )

        # Create base test data (DeviceTypes, Extensions, etc.)
        self.test_data = create_base_test_data()
        self.addCleanup(cleanup_base_test_data)

        # Create new page for each test
        self.page = self.context.new_page()

        # Login to NetBox
        self._login()

    def tearDown(self):
        """Clean up after each test"""
        if hasattr(self, 'page'):
            self.page.close()
        if hasattr(self, 'user'):
            self.user.delete()

    def _login(self):
        """Login to NetBox via the browser"""
        login_url = f"{self.live_server_url}/login/"
        self.page.goto(login_url)
        self.page.fill('input[name="username"]', 'e2e_generate_test_user')
        self.page.fill('input[name="password"]', 'testpassword123')
        self.page.click('button[type="submit"]')
        self.page.wait_for_load_state('networkidle')

    def _create_test_plan_with_servers(self, prefix='test'):
        """Create a topology plan with server classes for testing"""
        from netbox_hedgehog.models.topology_planning import (
            PlanServerClass, PlanServerConnection, PlanSwitchClass,
            SwitchPortZone,
        )

        # Create plan
        plan = TopologyPlan.objects.create(
            name=f'E2E Generate Test Plan {prefix}',
            customer_name='E2E Test Customer'
        )

        self.addCleanup(plan.delete)

        # Create server class
        server_class = PlanServerClass.objects.create(
            plan=plan,
            server_class_id=f'e2e-{prefix}-servers',
            description='E2E Test Servers',
            category='gpu',
            quantity=3,  # 3 servers
            gpus_per_server=8,
            server_device_type=self.test_data['server_type']
        )

        # Create switch class (for connections)
        switch_class = PlanSwitchClass.objects.create(
            plan=plan,
            switch_class_id=f'e2e-{prefix}-frontend-leaf',
            fabric='frontend',
            hedgehog_role='server-leaf',
            calculated_quantity=2,
            device_type_extension=self.test_data['switch_ext']
        )

        # Create server zone
        zone = SwitchPortZone.objects.create(
            switch_class=switch_class,
            zone_name='server-downlinks',
            zone_type='server',
            port_spec='1-48',
            breakout_option=self.test_data['breakout'],
        )

        # Create server connection (to frontend switches)
        PlanServerConnection.objects.create(
            server_class=server_class,
            connection_id='frontend',
            connection_name='Frontend Network',
            ports_per_connection=2,
            hedgehog_conn_type='unbundled',
            distribution='alternating',
            target_zone=zone,
            speed=200,
            port_type='data',
            nic=get_test_server_nic(server_class),
            port_index=0,
        )

        return plan

    def _open_plan(self, plan):
        response = self.page.goto(self.live_server_url + plan.get_absolute_url())
        self.assertEqual(response.status, 200)
        button = self.page.locator('#generate-btn')
        expect(button).to_be_visible()
        expect(button).to_be_enabled()
        return button

    def _expect_estimates(self, devices=5, interfaces=12, cables=6):
        modal = self.page.locator('#expectationGuidanceModal')
        expect(modal).to_be_visible()
        expect(modal.locator('#expected-devices')).to_have_text(str(devices))
        expect(modal.locator('#expected-interfaces')).to_have_text(str(interfaces))
        expect(modal.locator('#expected-cables')).to_have_text(str(cables))
        expect(modal.locator('#proceedGenerationBtn')).to_be_enabled()

    def _expect_destructive_warning(self):
        warning = self.page.locator('#destructiveConfirmModal')
        expect(warning).to_be_visible()
        expect(warning).to_contain_text('Confirm Destructive Regeneration')
        expect(warning).to_contain_text('delete and recreate all devices, interfaces, and cables for this plan')
        expect(self.page.locator('#expectationGuidanceModal')).to_be_hidden()
        return warning

    def _submit(self, plan):
        url = self.live_server_url + reverse(
            'plugins:netbox_hedgehog:topologyplan_generate_update', args=[plan.pk]
        )
        with self.page.expect_response(
            lambda response: response.request.method == 'POST' and response.url == url
        ) as response:
            self.page.locator('#proceedGenerationBtn').click()
        self.assertEqual(response.value.status, 302)
        return response.value.headers['location']

    def _generate(self, plan, *, regenerate=False):
        button = self._open_plan(plan)
        button.click()
        if regenerate:
            self._expect_destructive_warning().locator('#confirmDestructiveBtn').click()
        self._expect_estimates()
        location = self._submit(plan)

        state = GenerationState.objects.get(plan=plan)
        self.assertEqual(state.status, 'queued')
        job = state.job
        self.assertEqual(job.name, f'Generate devices for plan: {plan.name}')
        self.assertEqual(job.user_id, self.user.pk)
        self.assertEqual(job.status, 'pending')
        self.assertEqual(location, job.get_absolute_url())
        expect(self.page).to_have_url(self.live_server_url + location)
        self.assertEqual(self.queue.job_ids, [str(job.job_id)])

        # The Compose worker uses the service DB. Consume only our queued UUID
        # in this process, on the same test DB the live request used.
        worker = SimpleWorker([self.queue], connection=self.queue.connection)
        handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGALRM)}
        try:
            self.assertTrue(worker.work(burst=True, max_jobs=1, logging_level='WARNING'))
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
        self.assertEqual(self.queue.job_ids, [])
        job.refresh_from_db()
        self.assertEqual(job.status, 'completed', job.error)
        self.assertTrue(job.started and job.completed)
        self.assertFalse(job.error)
        # The generator replaces the queued state, so always read it afresh.
        completed = GenerationState.objects.get(plan=plan)
        self.assertEqual(completed.job_id, job.pk)
        self.assertEqual(completed.status, 'generated', completed.mismatch_report)
        self.assertEqual((completed.device_count, completed.cable_count), (5, 6))
        self.page.reload()
        status = self.page.locator('tr').filter(has=self.page.get_by_text('Status', exact=True))
        expect(status.locator('td .badge')).to_have_text('Completed')
        return job.pk

    def _inventory(self, plan):
        """Check each declared 200G link and return stable identities for comparison."""
        scope = {'custom_field_data__hedgehog_plan_id': str(plan.pk)}
        devices = Device.objects.filter(**scope)
        cables = Cable.objects.filter(**scope)
        server = plan.server_classes.get().server_class_id
        leaf = plan.switch_classes.get().switch_class_id
        names = {f'{server}-{n:03d}' for n in (1, 2, 3)} | {f'{leaf}-01', f'{leaf}-02'}
        by_id = dict(devices.values_list('pk', 'name'))
        self.assertCountEqual(by_id.values(), names)
        self.assertEqual(devices.filter(tags__slug='hedgehog-generated').count(), 5)
        self.assertEqual(cables.filter(tags__slug='hedgehog-generated').count(), 6)

        links = {}
        endpoints = {}
        for cable in cables:
            (a,), (b,) = cable.a_terminations, cable.b_terminations
            links[cable.pk] = (by_id[a.device_id], a.name, by_id[b.device_id], b.name)
            endpoints[cable.pk] = (a.pk, b.pk)
        self.assertCountEqual(links.values(), [
            (f'{server}-{n:03d}', f'nic-test-p{port}', f'{leaf}-{port+1:02d}', f'E1/1/{n}')
            for n in (1, 2, 3) for port in (0, 1)
        ])
        return by_id, links, endpoints

    def test_generate_button_visible_on_plan_detail(self):
        plan = self._create_test_plan_with_servers()
        expect(self._open_plan(plan)).to_have_text('Generate Devices')

    def test_generate_preview_page_loads_with_counts(self):
        plan = self._create_test_plan_with_servers()
        button = self._open_plan(plan)
        for obj, column, count in [
            (plan.server_classes.get(), 2, '3'), (plan.switch_classes.get(), 6, '2'),
        ]:
            link = self.page.locator(f'td:first-child a[href="{obj.get_absolute_url()}"]')
            row = self.page.locator('tr').filter(has=link)
            expect(row.locator('td').nth(column)).to_have_text(count)
        button.click()
        self._expect_estimates()
        self.assertFalse(GenerationState.objects.filter(plan=plan).exists())
        self.assertEqual(self.queue.job_ids, [])

    def test_generate_preview_shows_warnings_for_empty_plan(self):
        plan = TopologyPlan.objects.create(name='E2E Empty Test Plan', customer_name='E2E Empty')
        self.addCleanup(plan.delete)
        button = self._open_plan(plan)
        expect(self.page.get_by_text('No server classes defined yet.', exact=True)).to_be_visible()
        expect(self.page.get_by_text('No switch classes defined yet.', exact=True)).to_be_visible()
        button.click()
        self._expect_estimates(0, 0, 0)
        self.assertEqual(self._submit(plan), plan.get_absolute_url())
        expect(self.page).to_have_url(self.live_server_url + plan.get_absolute_url())
        expect(self.page.get_by_text(
            'Cannot generate devices: plan requires at least one server class.', exact=True
        )).to_be_visible()
        self.assertFalse(GenerationState.objects.filter(plan=plan).exists())
        self.assertFalse(Job.objects.filter(user=self.user).exists())
        self.assertEqual(self.queue.job_ids, [])
        for model in (Device, Interface, Cable):
            self.assertFalse(model.objects.exists(), model.__name__)

    def test_generate_confirm_creates_devices(self):
        plan = self._create_test_plan_with_servers()
        self._generate(plan)
        self._inventory(plan)

    def test_regeneration_shows_warning(self):
        plan = self._create_test_plan_with_servers()
        job_id = self._generate(plan)
        before = self._inventory(plan)
        self._open_plan(plan).click()
        warning = self._expect_destructive_warning()
        warning.get_by_role('button', name='Cancel').click()
        expect(warning).to_be_hidden()
        expect(self.page.locator('#expectationGuidanceModal')).to_be_hidden()
        self.assertEqual(self.queue.job_ids, [])
        self.assertEqual(GenerationState.objects.get(plan=plan).job_id, job_id)
        self.assertEqual(self._inventory(plan), before)

    def test_plan_scoped_regeneration_isolation(self):
        plan_a = self._create_test_plan_with_servers('a')
        plan_b = self._create_test_plan_with_servers('b')
        first = self._generate(plan_a)
        a_devices, a_links, _ = self._inventory(plan_a)
        other = self._generate(plan_b)
        before = self._inventory(plan_b)
        self.assertEqual(self._inventory(plan_a)[:2], (a_devices, a_links))

        replacement = self._generate(plan_a, regenerate=True)
        self.assertNotIn(replacement, (first, other))
        new_devices, new_links, _ = self._inventory(plan_a)
        self.assertTrue(a_devices.keys().isdisjoint(new_devices))
        self.assertTrue(a_links.keys().isdisjoint(new_links))
        self.assertEqual(GenerationState.objects.get(plan=plan_b).job_id, other)
        self.assertEqual(self._inventory(plan_b), before)

    def test_permission_denied_without_change_permission(self):
        """
        Test that users without change_topologyplan permission cannot generate.

        Verifies PermissionRequiredMixin enforcement in generate view.

        Creates a user without permissions and verifies:
        - Generate URL returns 403 or redirects to login
        - Appropriate error message is shown
        """
        # Create user without permissions
        limited_user = User.objects.create_user(
            username='limited_generate_user',
            password='testpass',
            is_staff=True,
            is_superuser=False
        )

        # Create test plan
        plan = self._create_test_plan_with_servers()

        try:
            # A new page in self.context would share setUp's already-
            # authenticated session cookies, so NetBox would redirect this
            # "login" straight back past the login form -- confirmed live,
            # that's exactly why the username field never appeared. A
            # fresh browser context has its own cookie jar.
            limited_context = self.browser.new_context()
            self.addCleanup(limited_context.close)
            limited_page = limited_context.new_page()
            login_url = f"{self.live_server_url}/login/"
            limited_page.goto(login_url)
            limited_page.fill('input[name="username"]', 'limited_generate_user')
            limited_page.fill('input[name="password"]', 'testpass')
            limited_page.click('button[type="submit"]')
            limited_page.wait_for_load_state('networkidle')

            # Try to access generate URL directly
            generate_url = f"{self.live_server_url}/plugins/hedgehog/topology-plans/{plan.pk}/generate/"
            response = limited_page.goto(generate_url)
            self.assertEqual(response.status, 403)
            limited_page.wait_for_load_state('networkidle')

            # NetBox should show permission denied
            page_title = limited_page.title()
            page_content = limited_page.content().lower()

            has_permission_denied = (
                'access denied' in page_title.lower() or
                'permission denied' in page_content or
                'forbidden' in page_content or
                '403' in page_content or
                'not permitted' in page_content
            )

            self.assertTrue(has_permission_denied,
                           "User without permission should see access denied message")

        finally:
            limited_user.delete()
