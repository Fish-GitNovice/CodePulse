import asyncio

from codepulse.llm import StreamEnd
from evals.cache_probe import probe, summarize


def test_cache_probe_distinguishes_unreported_zero_and_hit():
    assert summarize([{'usage_available': True}])['status'] == 'not_reported'
    assert summarize([{'usage_available': True, 'cache_read_available': True, 'cache_read': 0}])['status'] == 'measured_miss'
    assert summarize([{'usage_available': True, 'cache_read_available': True, 'cache_read': 99}])['status'] == 'hit'


def test_probe_preserves_receipts_when_later_request_fails():
    class Provider:
        calls = 0

        async def stream(self, request):
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError('PRIVATE_API_KEY')
            yield StreamEnd(input_tokens=100, output_tokens=2, usage_available=True,
                            cache_read_available=True, cache_write=90, input_includes_cache=True)
    result = asyncio.run(probe(Provider(), repeat=3))
    assert result['requests'] == 2 and result['input_tokens'] == 100
    assert result['cache_write'] == 90 and not result['usage_complete']
    assert result['error'] == 'RuntimeError' and 'PRIVATE_API_KEY' not in str(result)
