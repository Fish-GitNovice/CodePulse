"""Requested seconds must reach the model and be verified before publication."""
import asyncio
from copy import deepcopy
import json
import struct

import httpx
import pytest

from codepulse.media import comfyui_video as video
from codepulse.config import ConfigError, project_config_path
from codepulse.permission import PermissionEngine
from codepulse.tool.generate_video import GenerateVideo
from test_comfyui_video import video_settings, mp4, record  # noqa: F401
from test_comfyui_image import mock_server


def box(kind, payload):
    return struct.pack('>I4s', len(payload)+8, kind) + payload


def timed_mp4(seconds, *, movie_seconds=None, version=0):
    def header(value):
        prefix = bytes([version, 0, 0, 0]) + bytes(16 if version else 8)
        return prefix + struct.pack('>I', 1000) + int(value*1000).to_bytes(8 if version else 4, 'big')
    track = box(b'trak', box(b'mdia', box(b'mdhd', header(seconds))
                            + box(b'hdlr', bytes(8)+b'vide'+bytes(16))))
    return box(b'ftyp', b'isom') + box(b'mdat', b'frame') + box(b'moov',
        box(b'mvhd', header(seconds if movie_seconds is None else movie_seconds)) + track)


def test_five_seconds_updates_model_frames_and_trims_padding(video_settings):
    graph = deepcopy(video_settings['workflow'])
    graph['5']['class_type'] = 'MiniMaxH3ImageToVideo'
    graph['5']['inputs']['length'] = 56
    graph['8']['inputs']['fps'] = 24
    graph['8']['inputs']['audio'] = ['audio', 0]
    graph['audio'] = {'class_type': 'VAEDecodeAudio', 'inputs': {}}
    fps = video.apply_duration(graph, '9', 5)
    assert fps == 24 and graph['5']['inputs']['length'] == 120
    crop = graph[graph['8']['inputs']['images'][0]]
    assert crop == {'class_type': 'ImageFromBatch', 'inputs': {'image': ['3', 0], 'batch_index': 0, 'length': 120}}
    audio = graph[graph['8']['inputs']['audio'][0]]
    assert audio == {'class_type': 'TrimAudioDuration', 'inputs': {'audio': ['audio', 0], 'start_index': 0., 'duration': 5.}}
    assert video_settings['workflow']['5']['inputs']['length'] == 49


def test_numeric_primitive_connections_are_preserved(video_settings):
    graph = deepcopy(video_settings['workflow'])
    graph['5']['inputs']['length'] = ['frames', 0]
    graph['frames'] = {'class_type': 'PrimitiveInt', 'inputs': {'value': 56}}
    graph['8']['inputs']['fps'] = ['rate', 0]
    graph['rate'] = {'class_type': 'PrimitiveFloat', 'inputs': {'value': 24.}}
    # An unrelated graph branch is never considered.
    graph['unused'] = {'class_type': 'OtherVideo', 'inputs': {'length': 999}}
    video.apply_duration(graph, '9', 5)
    assert graph['frames']['inputs']['value'] == 120
    assert graph['5']['inputs']['length'] == ['frames', 0]
    assert graph['8']['inputs']['fps'] == ['rate', 0]
    assert graph['unused']['inputs']['length'] == 999


@pytest.mark.parametrize('mode', ['ambiguous', 'connected', 'bad_fps', 'cycle'])
def test_uncertain_timing_rejected_before_submission(video_settings, mode):
    graph = deepcopy(video_settings['workflow'])
    if mode == 'ambiguous':
        graph['3']['inputs']['length'] = 4
    elif mode == 'connected':
        graph['5']['inputs']['length'] = ['3', 0]
    elif mode == 'bad_fps':
        graph['8']['inputs']['fps'] = 0
    else:
        graph['5']['inputs']['length'] = ['frames', 0]
        graph['frames'] = {'class_type': 'PrimitiveInt', 'inputs': {'value': ['frames', 0]}}
    with pytest.raises(ConfigError):
        video.apply_duration(graph, '9', 5)


def expression_graph(video_settings, expression, operand=5, fps=12):
    """MiniMax 那种把秒数换成 17k+5 帧的表达式节点。"""
    graph = deepcopy(video_settings['workflow'])
    graph['5']['class_type'] = 'MiniMaxH3ImageToVideo'
    graph['5']['inputs']['length'] = ['frames', 1]
    graph['frames'] = {'class_type': 'ComfyMathExpression',
                       'inputs': {'expression': expression, 'values.a': operand}}
    graph['8']['inputs']['fps'] = fps
    return graph


def test_expression_driven_frames_follow_requested_seconds(video_settings):
    graph = expression_graph(video_settings,
                             'max(5, round(a * 12)) + (5 - (max(5, round(a * 12)) % 17)) % 17')
    video.apply_duration(graph, '9', 8)
    # 秒数写进表达式操作数，由远端节点自己补到 17k+5 帧。
    assert graph['frames']['inputs']['values.a'] == 8
    crop = graph[graph['8']['inputs']['images'][0]]
    assert crop['inputs']['length'] == 96


def test_expression_that_cannot_reach_the_duration_is_rejected(video_settings):
    graph = expression_graph(video_settings, '5 * 12')  # 只认 5 秒，改写操作数也没用
    with pytest.raises(ConfigError, match='凑不满'):
        video.apply_duration(graph, '9', 8)
    assert graph['frames']['inputs']['values.a'] == 5


@pytest.mark.parametrize('expression', ["__import__('os').system('x')", "open('x').read()", "a[0]", ''])
def test_expression_nodes_are_never_executed(video_settings, expression):
    graph = expression_graph(video_settings, expression)
    with pytest.raises(ConfigError):
        video.apply_duration(graph, '9', 8)
    assert graph['frames']['inputs']['values.a'] == 5


@pytest.mark.parametrize('prompt,expected', [('海浪，5秒，无人物', 5), ('A 5 second video', 5), ('5s ocean', 5), ('Ocean', None)])
def test_duration_in_tool_prompt_is_not_silently_ignored(prompt, expected):
    assert video.requested_duration(prompt) == expected


@pytest.mark.parametrize('value', [0, -1, 61, True, 5.5, '5'])
def test_invalid_duration_is_rejected(value):
    with pytest.raises(ConfigError):
        video.requested_duration('sky', value)


@pytest.mark.parametrize('version', [0, 1])
def test_mp4_duration_uses_video_not_longer_audio(version, mp4):
    assert video.video_duration(mp4, '.mp4') == pytest.approx(1., abs=.05)
    assert video.video_duration(timed_mp4(2.334, movie_seconds=5, version=version), '.mp4') == 2.334
    assert video.video_duration(b'broken', '.mp4') is None


def test_webm_duration_reads_timecode_scale():
    info = b'\x2a\xd7\xb1\x83' + (1_000_000).to_bytes(3, 'big')
    info += b'\x44\x89\x88' + struct.pack('>d', 5000.)
    info = b'\x15\x49\xa9\x66' + bytes([0x80+len(info)]) + info
    data = b'\x18\x53\x80\x67' + bytes([0x80+len(info)]) + info
    assert video.video_duration(data, '.webm') == 5.


@pytest.mark.parametrize('actual', [2.334, 5.])
def test_tool_only_publishes_matching_duration(tmp_path, monkeypatch, video_settings, actual):
    video.save_video_config(project_config_path(tmp_path), video_settings)
    calls = []
    def handler(request):
        if request.method == 'POST':
            graph = json.loads(request.content)['prompt']
            calls.append(graph)
            assert graph['5']['inputs']['length'] == 60
            assert graph['8']['inputs']['fps'] == 12.
            assert graph[graph['8']['inputs']['images'][0]]['inputs']['length'] == 60
            return httpx.Response(200, json={'prompt_id': 'job-123'})
        if request.url.path.startswith('/history'):
            return httpx.Response(200, json={'job-123': record(video_settings)})
        return httpx.Response(200, content=timed_mp4(actual))
    mock_server(monkeypatch, handler)
    result = asyncio.run(GenerateVideo(tmp_path).execute({'prompt': '海浪', 'path': 'wave.mp4', 'duration_seconds': 5}))
    assert len(calls) == 1
    if actual == 5:
        assert not result.is_error, result.content
        assert json.loads(result.content)['duration_seconds'] == 5.
        assert (tmp_path/'wave.mp4').exists()
        # 与生图一致：成片本身就是产物，证据里要能对上它报出的时长。
        assert result.verification['status'] == 'passed'
        assert result.verification['checks'][0]['evidence']['duration_seconds'] == 5.
    else:
        assert result.is_error and '2.334' in result.content and '5' in result.content
        assert not (tmp_path/'wave.mp4').exists()
        assert result.verification is None


@pytest.mark.parametrize('mode,effect', [
    ('default', 'ask'), ('acceptEdits', 'allow'),
    ('bypassPermissions', 'allow'), ('plan', 'deny'),
])
@pytest.mark.parametrize('seconds', [1, 5, 60])
def test_duration_preserves_video_permission_policy(tmp_path, mode, effect, seconds):
    engine = PermissionEngine(tmp_path, mode, user_dir=tmp_path/'home')
    result = engine.check('generate_video', {
        'prompt': 'Moving sky', 'path': 'sky.mp4', 'duration_seconds': seconds,
    })
    assert result.effect == effect
    assert result.code != 'invalid_arguments'


@pytest.mark.parametrize('mode', ['default', 'acceptEdits', 'bypassPermissions', 'plan'])
@pytest.mark.parametrize('seconds', [0, -1, 61, True, 5.5, '5', None])
def test_permission_rejects_invalid_video_duration(tmp_path, mode, seconds):
    engine = PermissionEngine(tmp_path, mode, user_dir=tmp_path/'home')
    result = engine.check('generate_video', {
        'prompt': 'Moving sky', 'path': 'sky.mp4', 'duration_seconds': seconds,
    })
    assert result.effect == 'deny' and result.code == 'invalid_arguments'


def test_duration_does_not_allow_unrelated_tool_arguments(tmp_path):
    engine = PermissionEngine(tmp_path, 'bypassPermissions', user_dir=tmp_path/'home')
    for tool, extra in [('generate_video', {'duration': 5}), ('generate_image', {'duration_seconds': 5})]:
        result = engine.check(tool, {'prompt': 'sky', 'path': 'output.mp4', **extra})
        assert result.effect == 'deny' and result.code == 'invalid_arguments'


@pytest.mark.parametrize('mode', ['acceptEdits', 'bypassPermissions'])
def test_agent_passes_explicit_duration_through_permission_and_generation(tmp_path, monkeypatch, video_settings, mode):
    from codepulse.agent import Agent
    from codepulse.conversation import Conversation
    from codepulse.llm import StreamEnd, TextDelta, ToolCallComplete
    from codepulse.tool import new_default_registry

    video.save_video_config(project_config_path(tmp_path), video_settings)
    submissions = []
    data = timed_mp4(5)

    def handler(request):
        if request.method == 'POST':
            graph = json.loads(request.content)['prompt']
            submissions.append(graph)
            assert graph['5']['inputs']['length'] == 60
            assert graph['8']['inputs']['fps'] == 12.
            assert graph[graph['8']['inputs']['images'][0]]['inputs']['length'] == 60
            return httpx.Response(200, json={'prompt_id': 'job-123'})
        if request.url.path.startswith('/history'):
            return httpx.Response(200, json={'job-123': record(video_settings)})
        return httpx.Response(200, content=data)

    mock_server(monkeypatch, handler)

    class Provider:
        name = model = 'text-only-chat'

        def __init__(self):
            self.requests = []

        async def stream(self, request):
            self.requests.append(request)
            if len(self.requests) == 1:
                yield ToolCallComplete('movie', 'generate_video', {
                    'prompt': 'Moving sky', 'path': 'sky.mp4', 'duration_seconds': 5,
                })
                yield StreamEnd(stop_reason='tool_calls')
            else:
                # 成功结果直接是 generate_video 自己的负载（无 JSON 包装）
                payload = json.loads(request.messages[-1].tool_results[0].content)
                assert payload['duration_seconds'] == 5.
                yield TextDelta('Video saved')
                yield StreamEnd()

    provider = Provider()
    conversation = Conversation()
    conversation.add_user('Generate a five second sky video')
    agent = Agent(provider, new_default_registry(tmp_path), cwd=tmp_path,
                  permission_engine=PermissionEngine(tmp_path, mode, user_dir=tmp_path/'home'))

    async def run():
        return [event async for event in agent.run(conversation)]

    events = asyncio.run(run())
    assert not any(event.err for event in events)
    assert len(submissions) == 1 and len(provider.requests) == 2
    assert (tmp_path/'sky.mp4').read_bytes() == data
