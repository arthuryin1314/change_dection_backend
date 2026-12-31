"""Measure the real service and worker stages during an isolated A1 run."""

from contextlib import contextmanager, ExitStack
from functools import wraps
from inspect import iscoroutinefunction
from time import perf_counter_ns, thread_time_ns
from unittest.mock import patch

from tests.benchmark.server.events import request_context


@contextmanager
def observe_service_stages(events, worker, *, pool=None):
    from sqlalchemy.ext.asyncio import AsyncSession

    from crud.change import results as change_records
    from crud.image import records as image_records
    from models.inference_jobs import InferenceJob
    from services.image import inputs as image_inputs
    from services.accounts import credentials
    from services.change import mapping_execution, orchestration, submissions
    from services.inference.queue import QueuedInferenceRuntime

    job_contexts = {}
    commit = AsyncSession.commit
    stage = QueuedInferenceRuntime.stage
    resolve_model = QueuedInferenceRuntime.resolve_model
    create_change = submissions.create_change_result
    claim_submission = submissions.claim_submission
    run_change = orchestration.run_change_orchestration
    finish_mapping = mapping_execution._finish
    mark_failed = change_records.mark_failed
    run_job = worker.execution._run
    resolve_content = image_inputs.resolve_stable_content_sha256

    @contextmanager
    def span(name, **fields):
        if request_context.get() is None:
            yield
            return
        events.emit(f'{name}_started', **fields)
        started = perf_counter_ns()
        cpu_started = thread_time_ns() if name == 'credential_verification' else None
        outcome = 'finished'
        try:
            yield
        except BaseException as error:
            outcome = 'failed'
            fields['errorType'] = type(error).__name__
            raise
        finally:
            fields['durationNs'] = perf_counter_ns() - started
            if cpu_started is not None:
                fields['threadCpuNs'] = thread_time_ns() - cpu_started
            if name == 'pool_acquire':
                fields['pool'] = {'size': pool.size(), 'checkedOut': pool.checkedout(), 'overflow': pool.overflow()}
            events.emit(f'{name}_{outcome}', **fields)

    def measured(fn, name):
        if iscoroutinefunction(fn):
            @wraps(fn)
            async def async_call(*args, **kwargs):
                with span(name):
                    return await fn(*args, **kwargs)

            return async_call

        @wraps(fn)
        def call(*args, **kwargs):
            with span(name):
                return fn(*args, **kwargs)

        return call

    async def commit_with_events(db):
        phase = db.info.pop('a1_commit_phase', 'service')
        pending = db.info.pop('a1_queued_jobs', ())
        context = request_context.get()
        job_state = next((row for row in db.dirty if isinstance(row, InferenceJob) and row.id == context['jobId']),
                         None) if context is not None and context['kind'] == 'internal_job' else None
        with span('transaction_commit', transaction=phase):
            await commit(db)
        for fields in pending:
            events.emit('internal_queued', **fields)
        if job_state is not None:
            if job_state.finished_at is not None:
                events.emit('internal_completed', jobStatus=job_state.status,
                            jobFinishedAt=job_state.finished_at.isoformat())
            elif job_state.started_at is not None:
                events.emit('internal_running', jobStatus=job_state.status, jobStartedAt=job_state.started_at.isoformat())
        if phase == 'business_acceptance':
            events.emit('business_accepted', kind='business_task')
        elif phase == 'business_publication':
            events.emit('business_published')
        elif phase == 'business_failure':
            events.emit('business_failed')

    async def create_with_identity(db, user_id, payload, runtime):
        context = request_context.get()
        if context is not None:
            context.update(accountId=user_id, submissionId=str(payload.request_id))
        return await create_change(db, user_id, payload, runtime)

    async def claim_with_identity(db, **kwargs):
        result = await claim_submission(db, **kwargs)
        context = request_context.get()
        if context is not None and not result.request_conflict:
            context.update(businessResultId=result.row.id, submissionId=kwargs['request_id'], accountId=kwargs['user_id'])
            db.info['a1_commit_phase'] = 'business_acceptance' if result.should_start else 'business_reuse'
            events.emit('business_claimed', created=result.should_start)
        return result

    async def resolve_model_with_identity(runtime, *args, **kwargs):
        with span('model_version_resolution'):
            model, version = await resolve_model(runtime, *args, **kwargs)
        events.emit('model_version_resolved', modelId=model.id, modelVersionId=version.id, modelVersion=version.version)
        return model, version

    async def stage_with_identity(runtime, db, *args, **kwargs):
        with span('internal_stage'):
            staged = await stage(runtime, db, *args, **kwargs)
        context = request_context.get()
        if context is not None:
            job = staged.job
            fields = {'kind': 'internal_job', 'jobId': job.id, 'classificationResultId': staged.result.id,
                      'source': staged.disposition, 'modelVersionId': job.version_id}
            events.emit('internal_staged', **fields)
            if staged.disposition == 'CREATED':
                db.info.setdefault('a1_queued_jobs', []).append(fields)
                # Make the association before PostgreSQL exposes the job to a worker.
                job_contexts[job.id] = (context, fields)
        return staged

    async def run_change_with_events(result_id, user_id, owner):
        context = request_context.get()
        if context is None:
            return await run_change(result_id, user_id, owner)
        token = request_context.set(context | {'kind': 'business_task', 'businessResultId': result_id})
        try:
            with span('business_execution'):
                return await run_change(result_id, user_id, owner)
        finally:
            request_context.reset(token)

    async def finish_mapping_with_events(db, row, status, **kwargs):
        if request_context.get() is not None:
            db.info['a1_commit_phase'] = 'business_publication' if status == 'SUCCEEDED' else 'business_failure'
        await finish_mapping(db, row, status, **kwargs)

    async def mark_failure(db, **kwargs):
        marked = await mark_failed(db, **kwargs)
        if marked and request_context.get() is not None:
            db.info['a1_commit_phase'] = 'business_failure'
            events.emit('business_failure_recorded', errorCode=kwargs['error_code'])
        return marked

    async def run_job_with_events(db, job, *args, **kwargs):
        captured = job_contexts.pop(job.id, None)
        if captured is None:
            return await run_job(db, job, *args, **kwargs)
        context, fields = captured
        token = request_context.set(context | fields)
        try:
            with span('internal_execution'):
                return await run_job(db, job, *args, **kwargs)
        finally:
            request_context.reset(token)

    def note_scheduled(original):
        @wraps(original)
        def schedule(*args, **kwargs):
            result = original(*args, **kwargs)
            if request_context.get() is not None:
                events.emit('business_scheduled', kind='business_task')
            return result

        return schedule

    def note_login(original):
        @wraps(original)
        async def login(*args, **kwargs):
            user, token = await original(*args, **kwargs)
            events.emit('login_account_authenticated', accountId=user.id)
            return user, token

        return login

    def note_original_read(path, *, follow_symlinks=True):
        with span('original_read', imageName=path.stem):
            digest, identity = resolve_content(path, follow_symlinks=follow_symlinks)
        events.emit('original_read_bytes', imageName=path.stem, bytes=identity.size, sha256=digest)
        return digest, identity

    with ExitStack() as stack:
        for obj, name, replacement in (
            (AsyncSession, 'commit', commit_with_events),
            (QueuedInferenceRuntime, 'stage', stage_with_identity),
            (QueuedInferenceRuntime, 'resolve_model', resolve_model_with_identity),
            (submissions, 'create_change_result', create_with_identity),
            (submissions, 'claim_submission', claim_with_identity),
            (submissions, 'schedule_change_orchestration', note_scheduled(submissions.schedule_change_orchestration)),
            (orchestration, 'run_change_orchestration', run_change_with_events),
            (mapping_execution, '_finish', finish_mapping_with_events),
            (change_records, 'mark_failed', mark_failure),
            (worker.execution, '_run', run_job_with_events),
            (credentials, 'login', note_login(credentials.login)),
        ):
            stack.enter_context(patch.object(obj, name, replacement))
        for obj, name, label in (
            (credentials.users, 'get_user_by_telNum', 'account_lookup'),
            (credentials.users, 'get_user_by_id', 'account_record_lookup'),
            (credentials, 'verify_password', 'credential_verification'),
            (credentials, 'issue_session_token', 'session_creation'),
            (image_records, 'query_images', 'catalog_query'),
            (submissions, '_prepare_change_inputs', 'source_identity_check'),
            (submissions, 'prepare_classifications', 'classification_reuse_preparation'),
            (submissions, 'lock_inputs', 'source_identity_recheck'),
            (orchestration, 'compute_transition_matrix_m2', 'transition_matrix'),
            (mapping_execution, '_prepare', 'business_artifact_publish'),
            (worker, 'predict_classification', 'internal_predict'),
            (worker, 'publish_classification', 'internal_artifact_publish'),
            (worker.execution, '_mark_inference_started', 'internal_inference_state'),
        ):
            stack.enter_context(patch.object(obj, name, measured(getattr(obj, name), label)))
        if hasattr(credentials, 'verify_login_password'):
            stack.enter_context(patch.object(credentials, 'verify_login_password', measured(
                credentials.verify_login_password, 'credential_verification_dispatch')))
        # The previous threaded login used to_thread. Older synchronous baselines have no dispatch stage.
        elif hasattr(credentials, 'to_thread'):
            stack.enter_context(patch.object(credentials, 'to_thread', measured(
                credentials.to_thread, 'credential_verification_dispatch')))
        if pool is not None:
            stack.enter_context(patch.object(image_inputs, 'resolve_stable_content_sha256', note_original_read))
            # Includes waiting, opening an overflow connection if needed, and pool recovery.
            stack.enter_context(patch.object(pool, '_do_get', measured(pool._do_get, 'pool_acquire')))
            stack.enter_context(patch.object(pool, '_create_connection', measured(pool._create_connection, 'pool_connect')))
        yield
