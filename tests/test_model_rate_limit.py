import httpx
import pytest

from iad_core.advisory.analysis import AnalysisModel
from iad_core.evidence.images import EvidenceImages
from iad_core.storage.repositories import SampleRepository
from iad_core.workbench.calls import ModelCalls
from iad_core.workbench.model_profile import ModelProfile
from iad_core.workbench.vision import VlmClient


class RateLimitObservation(AnalysisModel):
    description: str


@pytest.mark.parametrize('api', ['openai-responses', 'openai-completions'])
@pytest.mark.parametrize('outcome', ['recovers', 'exhausted', 'cancelled'])
def test_http_rate_limit_retries_frozen_images_and_records_each_attempt(dataset, monkeypatch, api, outcome):
    db, _, config = dataset
    run_id = 'http-rate-limit'
    with db.connection() as connection:
        connection.execute("INSERT INTO job_runs(job_id,task_id,job_type,status,payload_json) VALUES(?,?,'ANALYSIS_WORKFLOW','RUNNING','{}')",
            (run_id, config.task.task_id))
    requests, sleeps = [], []
    monkeypatch.setattr(VlmClient, 'generate_once', VlmClient.generate_once.retry_with(sleep=sleeps.append))

    def respond(request):
        if request.url.path == '/tokenize':
            return httpx.Response(200, json={'count': 100, 'max_model_len': 32768})
        requests.append(request.content)
        if outcome != 'recovers' or len(requests) == 1:
            return httpx.Response(429, headers={'Retry-After': '120'},
                json={'error': {'message': 'Upstream rate limit exceeded, please retry later'}})
        text = '{"description":"已核对原图。"}'
        return httpx.Response(200, json={'object': 'response', 'status': 'completed', 'output': [
            {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': text}]}]}
            if api == 'openai-responses' else {'choices': [{'finish_reason': 'stop', 'message': {'content': text}}]})

    image = EvidenceImages(db.db_path).capture(SampleRepository(db).get(config.dataset.id + ':dent.png'),
        'overview', 'coverage', full_resolution=True)
    client = VlmClient(httpx.Client(transport=httpx.MockTransport(respond)), profile=ModelProfile(
        endpoint='http://model.invalid/v1', api=api, model_id='vision',
        capacity_mode='provider_managed' if api == 'openai-responses' else 'vllm_tokenize'))

    def checkpoint():
        if outcome == 'cancelled' and requests:
            raise InterruptedError('用户取消')

    try:
        with ModelCalls(db).bind(run_id, checkpoint, role='vision'):
            plan = client.plan(RateLimitObservation, '核对原图。', [image], client.resolve_model())
            if outcome == 'recovers':
                assert client.generate(plan).description == '已核对原图。'
            else:
                with pytest.raises(InterruptedError if outcome == 'cancelled' else httpx.HTTPStatusError,
                        match='用户取消' if outcome == 'cancelled' else 'Upstream rate limit exceeded'):
                    client.generate(plan)
        assert len(requests) == {'recovers': 2, 'exhausted': 3, 'cancelled': 1}[outcome]
        assert all(request == requests[0] for request in requests)
        assert sleeps and all(delay >= 120 for delay in sleeps)
        calls = [call for call in ModelCalls(db).list(run_id) if call.operation == 'generate']
        assert len(calls) == len(requests)
        failures = calls[:-1] if outcome == 'recovers' else calls
        assert all(call.http_status == 429 and call.error.type == 'HTTPStatusError' for call in failures)
        if outcome == 'recovers':
            assert calls[-1].error is None and calls[-1].http_status == 200
    finally:
        client.close()


@pytest.mark.parametrize('status', [400, 401, 403, 404, 422])
def test_permanent_http_errors_are_not_retried(monkeypatch, status):
    requests, sleeps = [], []
    monkeypatch.setattr(VlmClient, 'generate_once', VlmClient.generate_once.retry_with(sleep=sleeps.append))

    def respond(request):
        requests.append(request)
        return httpx.Response(status, json={'error': {'message': 'Invalid request'}})

    client = VlmClient(httpx.Client(transport=httpx.MockTransport(respond)), profile=ModelProfile(
        endpoint='http://model.invalid/v1', api='openai-responses', model_id='vision', capacity_mode='provider_managed'))
    try:
        plan = client.plan(RateLimitObservation, '核对原图。', [], client.resolve_model())
        with pytest.raises(httpx.HTTPStatusError, match='Invalid request'):
            client.generate(plan)
        assert len(requests) == 1 and not sleeps
    finally:
        client.close()


@pytest.mark.parametrize(('header', 'delay'), [
    ('120', 120),
    ('Wed, 25 Nov 2026 00:02:00 GMT', 120),
    ('Wed, 25 Nov 2026 00:02:00', 120),
    ('Wed, 25 Nov 2026 00:00:00 GMT', 10),
    ('invalid', 10),
    ('-1', 10),
    ('', 10),
])
def test_rate_limit_wait_respects_retry_after_or_uses_backoff(monkeypatch, header, delay):
    from datetime import datetime, timezone
    from tenacity import RetryCallState
    from iad_core.workbench.model_retry import ModelRetryWait

    monkeypatch.setattr('iad_core.workbench.model_retry.time.time',
        lambda: datetime(2026, 11, 25, tzinfo=timezone.utc).timestamp())
    request = httpx.Request('POST', 'http://model.invalid/v1/responses')
    response = httpx.Response(429, headers={'Retry-After': header}, request=request)
    state = RetryCallState(retry_object=None, fn=None, args=(), kwargs={})
    state.attempt_number = 2
    error = httpx.HTTPStatusError('rate limit', request=request, response=response)
    state.set_exception((httpx.HTTPStatusError, error, None))
    assert ModelRetryWait(multiplier=5, max=60, jitter=0)(state) == delay


def test_model_retry_backoff_preserves_network_retry_delays():
    from tenacity import RetryCallState
    from iad_core.workbench.model_retry import ModelRetryWait

    state = RetryCallState(retry_object=None, fn=None, args=(), kwargs={})
    error = httpx.ReadTimeout('timed out')
    state.set_exception((httpx.ReadTimeout, error, None))
    wait = ModelRetryWait(multiplier=5, max=60, jitter=5)
    assert wait(state) == 1
    state.attempt_number = 2
    assert wait(state) == 2


def test_model_retry_wait_observes_cancellation_without_waiting_for_retry_after(dataset, monkeypatch):
    db, _, _ = dataset
    checks = []
    sleeps = []
    monkeypatch.setattr('iad_core.workbench.calls.time.sleep', sleeps.append)

    def checkpoint():
        checks.append(True)
        if len(checks) == 3:
            raise InterruptedError('用户取消')

    with ModelCalls(db).bind('rate-limit-cancel', checkpoint, role='vision'):
        with pytest.raises(InterruptedError, match='用户取消'):
            ModelCalls.wait(3600)
    assert len(sleeps) == 2 and max(sleeps) <= 0.25
