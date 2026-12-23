import io
import json
from email.message import Message
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse

import http_requests
import sync_content


def response(body, content_type='application/json'):
    stream = io.BytesIO(body.encode('utf-8'))
    stream.status = 200
    stream.headers = Message()
    stream.headers['Content-Type'] = content_type
    return stream


class HTTPRecoveryTests(unittest.TestCase):
    def fetch_with(self, responses):
        return patch.object(sync_content, 'direct_open', side_effect=responses)

    @patch.object(sync_content.time, 'sleep')
    def test_html_then_truncated_json_then_valid_response_recovers(self, sleep):
        with self.fetch_with([
            response('<html>Temporary upstream error</html>', 'text/html'),
            response('{"results":'),
            response('{"results": [], "meta": {"count": 0}}')
        ]) as request:
            result = sync_content.fetch('https://api.openalex.org/works', as_json=True)
        self.assertEqual(result['results'], [])
        self.assertEqual(request.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2])

    @patch.object(sync_content.time, 'sleep')
    def test_persistent_html_fails_with_safe_diagnostics(self, sleep):
        with self.fetch_with([response('<html>Unavailable</html>', 'text/html') for _ in range(4)]), \
             self.assertRaises(sync_content.SourceFetchError) as caught:
            sync_content.fetch('https://api.openalex.org/works?api_key=secret-value', as_json=True)
        self.assertEqual(caught.exception.details, {
            'reason': 'invalid-json-or-encoding', 'host': 'api.openalex.org',
            'attempts': 4, 'httpStatus': 200, 'contentType': 'text/html'
        })
        self.assertNotIn('secret-value', str(caught.exception))
        self.assertNotIn('<html>', str(caught.exception))
        self.assertEqual(sleep.call_count, 3)

    @patch.object(sync_content.time, 'sleep')
    def test_timed_out_or_wrong_shape_is_not_accepted_as_an_empty_result(self, sleep):
        for body in ('{"results": [], "meta": {"timed_out": true}}', '{"error": "unavailable"}',
                     '{"results": [], "meta": null}'):
            with self.subTest(body=body), self.fetch_with([response(body) for _ in range(4)]), \
                 self.assertRaises(sync_content.SourceFetchError) as caught:
                sync_content.fetch('https://api.openalex.org/works', as_json=True)
            self.assertEqual(caught.exception.details['reason'], 'invalid-api-response')

    @patch.object(sync_content.time, 'sleep')
    def test_http_429_respects_retry_after(self, sleep):
        headers = Message()
        headers['Retry-After'] = '5'
        error = HTTPError('https://api.openalex.org/works', 429, 'rate limit', headers, None)
        with self.fetch_with([error, response('{"results": []}')]):
            self.assertEqual(sync_content.fetch('https://api.openalex.org/works', True)['results'], [])
        sleep.assert_called_once_with(5)

    @patch.object(sync_content.time, 'sleep')
    def test_authentication_failure_is_not_retried(self, sleep):
        error = HTTPError('https://api.openalex.org/works?api_key=secret-value', 403, 'Forbidden', Message(), None)
        with self.fetch_with([error]) as request, self.assertRaises(sync_content.SourceFetchError) as caught:
            sync_content.fetch('https://api.openalex.org/works?api_key=secret-value', True)
        self.assertEqual(caught.exception.details['httpStatus'], 403)
        self.assertNotIn('secret-value', str(caught.exception))
        self.assertEqual(request.call_count, 1)
        sleep.assert_not_called()

    @patch.object(sync_content.time, 'sleep')
    def test_network_error_recovers_and_does_not_expose_request_url(self, sleep):
        error = URLError('unreachable https://api.openalex.org/works?api_key=secret-value')
        with self.fetch_with([error, response('{"results": []}')]):
            self.assertEqual(sync_content.fetch('https://api.openalex.org/works', True)['results'], [])
        with self.fetch_with([error] * 4), self.assertRaises(sync_content.SourceFetchError) as caught:
            sync_content.fetch('https://api.openalex.org/works', True)
        self.assertNotIn('secret-value', str(caught.exception))

    def test_direct_requests_ignore_environment_and_system_proxy_discovery(self):
        with patch.dict('os.environ', {'HTTPS_PROXY': 'http://proxy.invalid:9999'}), \
             patch.object(http_requests, 'build_opener') as opener:
            http_requests.direct_open('https://api.openalex.org/works', timeout=25)
        self.assertEqual(opener.call_args.args[0].proxies, {})
        opener.return_value.open.assert_called_once_with('https://api.openalex.org/works', timeout=25)

    def test_keyless_numbered_pagination_does_not_require_a_cursor(self):
        calls = []

        def getter(url, **kwargs):
            params = parse_qs(urlparse(url).query)
            calls.append(params)
            return {'results': [{'id': str(i)} for i in range(100)] if params['page'] == ['1'] else [{'id': 'last'}],
                    'meta': {'count': 101}}

        with patch.dict('os.environ', {}, clear=True):
            self.assertEqual(len(sync_content.fetch_works('author.id:A1', getter)), 101)
        self.assertEqual([c['page'] for c in calls], [['1'], ['2']])
        self.assertTrue(all('api_key' not in c and 'cursor' not in c for c in calls))

    @patch.object(sync_content, 'fetch_works', side_effect=sync_content.SourceFetchError(
        'invalid-json-or-encoding', 'api.openalex.org', 4, 200, 'text/html'))
    def test_failed_sources_retain_papers_and_report_the_cause(self, fetch):
        with patch('sys.argv', ['sync_content.py']), patch.object(sync_content, 'write_json') as write:
            self.assertEqual(sync_content.main(), 1)
        old = sync_content.read_json(sync_content.DATA / 'auto-publications.json', [])
        saved_papers = next(c.args[1] for c in write.call_args_list if c.args[0].name == 'auto-publications.json')
        self.assertEqual(saved_papers, old)
        report = write.call_args_list[-1].args[1]
        self.assertEqual(len(report['errors']), 2)
        self.assertEqual(report['errors'][0]['attempts'], 4)
        self.assertEqual(report['counts']['verifiedPapers'], 0)


if __name__ == '__main__':
    unittest.main()
