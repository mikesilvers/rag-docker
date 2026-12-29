"""Reviewer additions for #283: paths in the PR's diff that test_tracing.py leaves open."""
import threading
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch, AsyncMock

import test_tracing as base
from test_tracing import SECRET, ot, ingest, wc, ollama, tuning, trace, settings
from services import batch_write
from weaviate.exceptions import (WeaviateBaseError, WeaviateClosedClientError,
                                 WeaviateConnectionError, WeaviateGRPCUnavailableError,
                                 WeaviateStartUpError, WeaviateTimeoutError)


class ReviewTracingTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = base.TracingTests.asyncSetUp
    asyncTearDown = base.TracingTests.asyncTearDown
    spans = base.TracingTests.spans
    wire = base.TracingTests.wire
    until = base.TracingTests.until
    lineage = base.TracingTests.lineage

    async def test_weaviate_errors_use_narrow_connection_and_timeout_types(self):
        cases = ((WeaviateConnectionError(SECRET), 'connection'),
                 (WeaviateTimeoutError(SECRET), 'timeout'),
                 (WeaviateGRPCUnavailableError(), 'connection'),
                 (WeaviateStartUpError(SECRET), 'connection'),
                 (WeaviateClosedClientError(), 'connection'),
                 (WeaviateBaseError(SECRET), 'internal'))
        for exc, expected in cases:
            with self.subTest(error=type(exc).__name__):
                def fail(error=exc):
                    raise error
                with ot.bind((self.runtime, None)), self.assertRaises(type(exc)):
                    ot.call('weaviate.query', fail)
                self.assertEqual(self.spans('weaviate.query')[-1].attributes['error.type'], expected)

        def fail_with_connection_cause():
            try:
                raise WeaviateConnectionError(SECRET)
            except WeaviateConnectionError as cause:
                raise RuntimeError(SECRET) from cause
        with ot.bind((self.runtime, None)), self.assertRaises(RuntimeError):
            ot.call('weaviate.query', fail_with_connection_cause)
        self.assertEqual(self.spans('weaviate.query')[-1].attributes['error.type'], 'connection')
        self.wire()

    async def test_http_4xx_keeps_unset_span_status_and_5xx_marks_error(self):
        from fastapi.responses import Response

        @self.app.get('/review-response/{status}')
        async def response(status: int):
            return Response(status_code=status)

        for status, expected_status in ((400, trace.StatusCode.UNSET),
                                        (500, trace.StatusCode.ERROR)):
            with self.subTest(status=status):
                result = await self.client.get(f'/review-response/{status}')
                self.assertEqual(result.status_code, status)
                span = self.spans('rag.request')[-1]
                self.assertEqual(span.attributes['http.status_class'], f'{status // 100}xx')
                self.assertEqual(span.attributes['rag.outcome'], 'error')
                self.assertEqual(span.status.status_code, expected_status)
        self.wire()

    async def test_rollback_delete_and_readback_have_dependency_spans(self):
        record = {'id': '00000000-0000-0000-0000-000000000001',
                  'properties': {'content': SECRET}, 'vector': [1.0]}
        collection = NS(data=NS(delete_many=lambda **kwargs: NS(failed=0)),
                        query=NS(fetch_objects=lambda **kwargs: NS(objects=[])))
        with batch_write.ExpectedRecords() as expected:
            expected.capture([record])
            with ot.bind((self.runtime, None)), ot.span('rag.ingest'):
                expected.rollback(collection)
        delete, readback = self.spans('weaviate.delete')[-1], self.spans('weaviate.query')[-1]
        self.assertEqual(delete.kind, trace.SpanKind.CLIENT)
        self.assertEqual(readback.kind, trace.SpanKind.CLIENT)
        self.assertNotEqual(delete.context.span_id, readback.context.span_id)
        self.wire()

    async def test_verify_readback_has_dependency_spans(self):
        record = {'id': '00000000-0000-0000-0000-000000000001',
                  'properties': {'content': SECRET}, 'vector': [1.0]}
        stored = NS(uuid=record['id'], properties=record['properties'],
                    vector={'default': record['vector']})
        collection = NS(iterator=lambda **kwargs: iter([stored]),
                         query=NS(fetch_objects=lambda **kwargs: NS(objects=[stored])))
        for exact, name in ((True, 'weaviate.iterate'), (False, 'weaviate.query')):
            with self.subTest(exact=exact), batch_write.ExpectedRecords() as expected:
                expected.capture([record])
                with ot.bind((self.runtime, None)), ot.span('rag.ingest') as parent:
                    self.assertEqual(expected.verify(collection, exact=exact), 1)
                dependency = self.spans(name)[-1]
                self.assertEqual(dependency.kind, trace.SpanKind.CLIENT)
                self.assertEqual(dependency.parent.span_id, parent.get_span_context().span_id)
        self.wire()

    async def test_tuning_listed_name_scan_has_iterator_span(self):
        obj = NS(properties={'source_file': 'notes.txt'})
        unneeded = NS(properties={'source_file': 'other.txt'})
        collection = NS(iterator=lambda **kwargs: iter([obj, unneeded]))
        client = NS(collections=NS(get=lambda name: collection))
        with patch.object(wc, 'get_client', return_value=client), \
                patch.object(tuning, '_listed_names', return_value={'notes.txt'}), \
                ot.bind((self.runtime, None)), ot.span('rag.tuning') as parent:
            self.assertTrue(tuning._has_stored_listed_name('Synthetic', {}))
        span = self.spans('weaviate.iterate')[-1]
        self.assertEqual(span.parent.span_id, parent.get_span_context().span_id)
        self.assertEqual(span.attributes['rag.outcome'], 'ok')
        self.wire()

    async def test_ollama_health_missing_models_is_error_without_exception(self):
        # Reviewer: a model is present only under its exact name:tag (#673),
        # and the build model is checked too (#671).
        answer, build, embed = settings.answer_model, settings.build_model, settings.embed_model
        for models, expected in (([], 'error'), ([answer], 'error'), ([answer, build, embed], 'ok')):
            with self.subTest(models=models):
                class Client:
                    async def __aenter__(self): return self
                    async def __aexit__(self, *args): pass
                    async def get(self, *args, **kwargs):
                        return NS(raise_for_status=lambda: None,
                                  json=lambda: {'models': [{'name': m} for m in models]})
                with patch.object(ollama.httpx, 'AsyncClient', return_value=Client()), ot.bind((self.runtime, None)):
                    health = await ollama.check_health()
                ok = expected == 'ok'
                self.assertEqual(all(health[k]['status'] == 'ok' for k in ('llm', 'build_llm', 'embed')), ok)
                result = self.spans('ollama.health')[-1]
                self.assertEqual(result.attributes['rag.outcome'], expected)
                self.assertNotIn('error.type', result.attributes)
                self.assertEqual(result.status.status_code,
                                 trace.StatusCode.UNSET if ok else trace.StatusCode.ERROR)
        self.wire()

    async def test_tuning_write_records_batch_errors_close_span_with_error(self):
        class Batch:
            number_errors = 2
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def add_object(self, **kwargs): pass
        col = NS(batch=NS(dynamic=Batch))
        records = [{'id': '00000000-0000-0000-0000-000000000001',
                    'properties': {'content': SECRET}, 'vector': [1.0]}]
        with patch.object(wc, 'get_client', return_value=NS(collections=NS(get=lambda name: col))), \
                patch.object(tuning, '_verify_records') as verify, \
                ot.bind((self.runtime, None)), ot.span('rag.rebuild') as parent:
            with self.assertRaises(RuntimeError):
                tuning._write_records('Synthetic', records)
        verify.assert_not_called()
        result = self.spans('weaviate.batch')[-1]
        self.assertEqual(result.kind, trace.SpanKind.CLIENT)
        self.assertEqual(result.parent.span_id, parent.get_span_context().span_id)
        self.assertEqual(result.attributes['rag.outcome'], 'error')
        self.assertEqual(result.attributes['error.type'], 'internal')
        self.wire()

    async def test_concurrent_ingest_jobs_keep_their_own_request_lineage(self):
        entered, release = [], threading.Event()
        lock = threading.Lock()
        def parse(path):
            with lock:
                entered.append(trace.get_current_span().get_span_context().trace_id)
            if not release.wait(3):
                raise TimeoutError('test synchronization')
            return SECRET, []
        try:
            with patch.object(wc, 'collection_exists', AsyncMock(return_value=True)), \
                    patch.object(ingest, '_parse_file', ot.traced('rag.parse')(parse)), \
                    patch.object(ingest, 'do_chunk', return_value=[SECRET]), \
                    patch.object(ingest, '_has_chunks', return_value=False), \
                    patch.object(wc, '_insert_chunks_sync'), patch.object(ingest.sources, 'store'):
                a = await self.client.post('/ingest/upload', data={'collection': 'TraceIsoA'}, files={'files': ('a.txt', b'data')})
                b = await self.client.post('/ingest/upload', data={'collection': 'TraceIsoB'}, files={'files': ('b.txt', b'data')})
                self.assertEqual((a.status_code, b.status_code), (202, 202), a.text + b.text)
                await self.until(lambda: len(entered) == 2)
                self.assertEqual(len(set(entered)), 2)
                self.assertFalse(self.spans('rag.ingest'))
                release.set()
                await self.until(lambda: len(self.spans('rag.ingest')) == 2)
        finally:
            release.set()
        self.lineage('rag.ingest')
        requests = {s.context.span_id: s for s in self.spans('rag.request')}
        traces = {s.context.trace_id for s in self.spans('rag.ingest')}
        self.assertEqual(len(traces), 2)
        self.assertEqual(traces, set(entered))
        request_ends = {i: s.end_time for i, s in requests.items()}
        self.assertTrue(all(s.end_time > request_ends[s.parent.span_id] for s in self.spans('rag.ingest')))
        for job in (a.json()['job_id'], b.json()['job_id']):
            self.assertEqual(ingest.get_job(job)['status'], 'completed')


if __name__ == '__main__':
    unittest.main()
