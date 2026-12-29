"""
Device Generation Job for NetBox background execution.

Issue: https://github.com/afewell-hh/hh-netbox-plugin/issues/132

This module must remain light at import time. RQ deserializes queued jobs by
importing the job module before executing ``run()``, so importing the full DIET
service/model stack here can fail if Django app loading is not complete yet.
"""

from netbox.jobs import JobRunner

# Keep patchable module-level names for tests, but populate them lazily in run().
DeviceGenerator = None
GenerationStatusChoices = None


class DeviceGenerationJob(JobRunner):
    """
    Background job for generating NetBox devices from a TopologyPlan.

    Executes DeviceGenerator.generate_all() in the netbox-worker process
    via django-rq. Progress and logs are visible in NetBox Jobs UI.

    The job updates GenerationState status throughout execution:
    - IN_PROGRESS when starting
    - GENERATED on success
    - FAILED on error
    """

    class Meta:
        name = "Generate Topology Devices"
        description = "Generate devices, interfaces, and cables from topology plan"

    def run(self, plan_id, *args, **kwargs):
        """
        Execute device generation for the specified TopologyPlan.

        Args:
            plan_id: Primary key of the TopologyPlan to generate devices for

        Progress is logged via self.logger (visible in NetBox Jobs UI).
        """
        global DeviceGenerator, GenerationStatusChoices

        if DeviceGenerator is None:
            from netbox_hedgehog.services.device_generator import DeviceGenerator as _DeviceGenerator
            DeviceGenerator = _DeviceGenerator

        if GenerationStatusChoices is None:
            from netbox_hedgehog.choices import GenerationStatusChoices as _GenerationStatusChoices
            GenerationStatusChoices = _GenerationStatusChoices

        from netbox_hedgehog.models.topology_planning import GenerationState, TopologyPlan

        # Get the TopologyPlan instance from plan_id
        plan = TopologyPlan.objects.get(pk=plan_id)

        self.logger.info(f"Starting device generation for plan: {plan.name} (ID: {plan.pk})")

        from django.core.exceptions import ValidationError
        from netbox_hedgehog.services.rack_history import has_private_history
        from netbox_hedgehog.services.rack_policy import require_pooled_generation

        try:
            require_pooled_generation(plan)
        except ValidationError as exc:
            reason = ' '.join(exc.messages)
            # The ordinary worker has no attempt identity for a protected plan.
            if has_private_history([plan.pk]):
                raise ValueError(f'rack_local_stale: {reason}') from exc
            # A connection can change after an ordinary job was admitted.
            # Fail only our queued attempt, never take ownership from a newer job.
            GenerationState.objects.filter(
                plan=plan, job_id=self.job.pk, status=GenerationStatusChoices.QUEUED,
            ).update(status=GenerationStatusChoices.FAILED)
            code = getattr(exc, 'code', None)
            if code == 'rack_local_unsupported':
                code = 'rack_local_stale'
            raise ValueError(f'{code or "calculation_failed"}: {reason}') from exc

        # Get or create GenerationState and update to IN_PROGRESS
        state, created = GenerationState.objects.get_or_create(
            plan=plan,
            defaults={
                'status': GenerationStatusChoices.IN_PROGRESS,
                'device_count': 0,
                'interface_count': 0,
                'cable_count': 0,
                'snapshot': {},
                'job': self.job,
            }
        )
        if not created:
            state.status = GenerationStatusChoices.IN_PROGRESS
            state.job = self.job
            state.save()

        self.logger.info("Status updated to IN_PROGRESS")

        # Execute device generation
        try:
            generator = DeviceGenerator(plan=plan, logger=self.logger)
            self.logger.info("Calling DeviceGenerator.generate_all()...")
            result = generator.generate_all()

            # DeviceGenerator._upsert_generation_state() deletes and recreates the
            # GenerationState with the correct status (GENERATED or FAILED for Stage 2
            # bay-placement / compatibility errors).  Re-fetch and re-link the job
            # without overwriting the status the generator already set (#345).
            plan.refresh_from_db()
            if has_private_history([plan.pk]):
                raise ValueError('rack_local_stale: generation ownership changed')
            state = plan.generation_state
            state.job = self.job  # Re-link job to new state object
            state.save()

            self.logger.info("Phase 6/6: Updating generation state")

            if state.status == GenerationStatusChoices.FAILED:
                report = state.mismatch_report or {}
                self.logger.warning(
                    f"Generation finished with FAILED status "
                    f"({result.device_count} devices, "
                    f"{result.interface_count} interfaces, {result.cable_count} cables). "
                    f"Check mismatch_report for details: {list(report.keys())}"
                )
            else:
                self.logger.info(
                    f"✓ Generation complete: {result.device_count} devices, "
                    f"{result.interface_count} interfaces, {result.cable_count} cables"
                )

        except Exception as exc:
            import traceback as tb
            full_traceback = tb.format_exc()
            # Failure: Update state to FAILED
            # Re-fetch state in case it was recreated during partial execution
            plan.refresh_from_db()
            if not has_private_history([plan.pk]) and hasattr(plan, 'generation_state'):
                state = plan.generation_state
                state.status = GenerationStatusChoices.FAILED
                state.job = self.job  # Re-link job to state
                state.save()

            self.logger.error(f"Generation failed: {exc}")
            self.logger.error(f"Full traceback:\n{full_traceback}")
            # Re-raise exception so NetBox marks job as failed
            raise
