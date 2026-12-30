"""Document pagination, stale-cache protection, failure paths and real delivery samples."""
import asyncio
from concurrent.futures import CancelledError, ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
from threading import Event, Timer

import pytest
from docx import Document
from docx.enum.table import WD_ROW_HEIGHT_RULE
from docx.shared import Pt

from codepulse.documents import document_layout as layout
from codepulse.documents.document_images import document_image
from codepulse.documents.document_validation import validate_file
from codepulse.permission.engine import PermissionEngine
from codepulse.tool import new_default_registry


def word(path, text='Homework content with a sufficiently long line.'):
    document = Document()
    document.add_paragraph(text)
    document.save(path)
    return path


@pytest.fixture
def converter(tmp_path, monkeypatch):
    monkeypatch.setattr(layout, '_cache_root', lambda: tmp_path / 'cache')
    monkeypatch.setattr(layout, 'renderer_executable', lambda: Path(sys.executable))
    calls = []

    def convert(executable, source, output, cancelled=None, **kwargs):
        from reportlab.pdfgen import canvas
        calls.append(source.read_bytes())
        pdf = output / 'source.pdf'
        writer = canvas.Canvas(str(pdf))
        writer.drawString(30, 750, Document(source).paragraphs[0].text)
        writer.save()
        return pdf

    monkeypatch.setattr(layout, '_convert', convert)
    return calls


def test_parallel_consumers_convert_once_and_source_edits_invalidate_cache(tmp_path, converter):
    path = word(tmp_path / 'work.docx')
    original = path.read_bytes()

    def read(_):
        image, label = document_image(path)
        assert 'Word' in label and '第 1/1 页' in label
        image.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(read, range(4)))
    assert len(converter) == 1 and path.read_bytes() == original
    word(path, 'Changed homework content with another long line.')
    read(0)
    assert len(converter) == 2
    assert len(list((tmp_path / 'cache').glob('*.pdf'))) == 2


def test_corrupt_cache_is_rebuilt_instead_of_served(tmp_path, converter):
    path = word(tmp_path / 'work.docx')
    with layout.rendered_document(path) as cached:
        cache_path = cached
    cache_path.write_bytes(b'broken cached PDF')
    image, _ = document_image(path)
    image.close()
    assert len(converter) == 2 and cache_path.read_bytes().startswith(b'%PDF')


def test_missing_engine_is_explicit_and_does_not_fall_back_to_embedded_images(tmp_path, monkeypatch):
    path = word(tmp_path / 'work.docx')

    def unavailable():
        raise layout.RendererUnavailable('没有安装排版引擎')

    monkeypatch.setattr(layout, 'renderer_executable', unavailable)
    report = validate_file(path)
    assert report['status'] == 'structure_valid'
    assert report['layout']['status'] == 'unavailable'
    result = asyncio.run(new_default_registry(tmp_path).execute('read_document_image', {'path': path.name}))
    assert result.is_error and result.image is None and '排版引擎' in result.content


def test_page_bounds_and_mode_keep_permission_checks(tmp_path, converter):
    path = word(tmp_path / 'work.docx')
    engine = PermissionEngine(tmp_path, user_dir=tmp_path / 'user')
    assert engine.check('read_document_image', {'path': path.name, 'mode': 'page'}).effect == 'allow'
    assert engine.check('read_document_image', {'path': path.name, 'mode': 'wrong'}).effect == 'deny'
    assert engine.check('read_document_image', {'path': str(tmp_path.parent / 'outside.docx'), 'mode': 'page'}).effect == 'ask'
    registry = new_default_registry(tmp_path)
    for args in ({'index': 2}, {'mode': 'wrong'}, {'mode': 1}):
        result = asyncio.run(registry.execute('read_document_image', {'path': path.name, **args}))
        assert result.is_error and result.image is None


def test_layout_flags_missing_text_and_fixed_row_height(tmp_path, converter):
    path = word(tmp_path / 'work.docx')
    document = Document(path)
    table = document.add_table(rows=1, cols=1)
    table.cell(0, 0).text = 'This long table content does not appear in the fake rendered PDF.'
    table.rows[0].height = Pt(6)
    table.rows[0].height_rule = WD_ROW_HEIGHT_RULE.EXACTLY
    document.save(path)
    report = validate_file(path)
    kinds = {finding['kind'] for finding in report['layout']['findings']}
    assert {'possible_missing_text', 'fixed_height_rows'} <= kinds
    assert report['layout']['pages_checked'] == [1]
    assert '未进行' in report['layout']['visual_review']


def test_large_document_is_explicitly_partial(tmp_path, converter, monkeypatch):
    path = word(tmp_path / 'work.docx')
    monkeypatch.setattr(layout, 'CHECK_PAGES', 0)
    report = layout.inspect_layout(path)
    assert report['status'] == 'partial' and report['pages_checked'] == []
    assert any('预算' in warning for warning in report['warnings'])


def test_external_resource_is_not_fetched_by_renderer(tmp_path, converter):
    from zipfile import ZipFile
    from io import BytesIO
    path = word(tmp_path / 'work.docx')
    buffer = BytesIO()
    with ZipFile(path) as source, ZipFile(buffer, 'w') as target:
        for name in source.namelist():
            data = source.read(name)
            if name == 'word/_rels/document.xml.rels':
                data = data.replace(b'</Relationships>', b'<Relationship Id="external" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" TargetMode="External" Target="file:///C:/private.png"/></Relationships>')
            target.writestr(name, data)
    path.write_bytes(buffer.getvalue())
    report = validate_file(path)
    assert report['layout']['status'] == 'unverified' and not converter
    assert any('外部资源' in warning for warning in report['warnings'])


@pytest.mark.parametrize('cancel', [False, True])
def test_conversion_timeout_or_cancellation_stops_real_child(tmp_path, monkeypatch, cancel):
    monkeypatch.setattr(layout, '_isolate_renderer', lambda command, *_: command)
    real_popen = subprocess.Popen
    processes = []

    def sleeper(*args, **kwargs):
        process = real_popen([sys.executable, '-c', 'import time; time.sleep(30)'], **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(layout.subprocess, 'Popen', sleeper)
    # _stop uses subprocess.run on Windows, which must retain the real Popen.
    real_stop = layout._stop

    def stop(process):
        monkeypatch.setattr(layout.subprocess, 'Popen', real_popen)
        real_stop(process)

    monkeypatch.setattr(layout, '_stop', stop)
    monkeypatch.setattr(layout, 'CONVERT_SECONDS', 3 if cancel else .15)
    cancelled = Event()
    timer = Timer(.15, cancelled.set)
    if cancel:
        timer.start()
    try:
        with pytest.raises(CancelledError if cancel else ValueError):
            layout._convert(Path(sys.executable), tmp_path / 'source.docx', tmp_path, cancelled)
        assert len(processes) == 1 and processes[0].poll() is not None
    finally:
        timer.cancel()
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()


def test_cancelled_validation_propagates_without_claiming_invalid_file(tmp_path, converter):
    cancelled = Event()
    cancelled.set()
    with pytest.raises(CancelledError):
        validate_file(word(tmp_path / 'work.docx'), cancelled)
    assert not converter


def test_real_renderer_and_homework_delivery(tmp_path):
    try:
        layout.renderer_executable()
    except layout.RendererUnavailable:
        pytest.skip('Install the private renderer to run the real pagination acceptance check')
    from scripts.check_homework_delivery import check_delivery
    report = check_delivery(tmp_path)
    assert report['word']['layout']['pages'] >= 3
    assert len(report['page_images']) == report['word']['layout']['pages']
    assert report['originals_unchanged'] and report['numeric_answers_checked']


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows private MSI installer')
def test_renderer_setup_respects_runtime_home_and_rejects_bad_download(tmp_path, monkeypatch):
    from scripts import setup_document_renderer as setup

    home = tmp_path / 'private'
    monkeypatch.setenv('CODEPULSE_HOME', str(home))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path / 'default')
    broken = tmp_path / 'incomplete.msi'
    broken.write_bytes(b'incomplete download')
    monkeypatch.setattr(sys, 'argv', ['setup_document_renderer.py', '--msi', str(broken)])
    monkeypatch.setattr(setup.subprocess, 'run', lambda *a, **kw: pytest.fail('unverified MSI executed'))
    with pytest.raises(ValueError, match='SHA-256 mismatch'):
        setup.main()
    assert (home / 'runtimes').is_dir()
    assert not (home / 'runtimes/document-renderer.json').exists()
    assert not (tmp_path / 'default').exists()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows private MSI installer')
@pytest.mark.parametrize('record', ['{', '{}', '{"executable":"relative.com"}', '{"executable":null}'])
def test_renderer_setup_repairs_invalid_manifest_without_reusing_old_install(tmp_path, monkeypatch, record):
    from scripts import setup_document_renderer as setup

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('CODEPULSE_HOME', str(tmp_path))
    monkeypatch.delenv('CODEPULSE_SOFFICE', raising=False)
    (tmp_path / 'relative.com').touch()
    root = tmp_path / 'runtimes'
    old = root / f'libreoffice-{setup.VERSION}' / 'program' / 'soffice.com'
    old.parent.mkdir(parents=True)
    old.write_bytes(b'previous')
    manifest = root / 'document-renderer.json'
    manifest.write_text(record, encoding='utf-8')
    package = tmp_path / 'test.msi'
    package.write_bytes(b'test package')
    monkeypatch.setattr(sys, 'argv', ['setup_document_renderer.py', '--msi', str(package)])
    calls = []

    def extract(command, **kwargs):
        calls.append(command)
        target = next(arg.removeprefix('TARGETDIR=') for arg in command if arg.startswith('TARGETDIR='))
        binary = Path(target) / 'program' / 'soffice.com'
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b'new')
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(setup.subprocess, 'run', extract)
    with pytest.raises(ValueError, match='SHA-256 mismatch'):
        setup.main()
    assert not calls and manifest.read_text(encoding='utf-8') == record
    monkeypatch.setattr(setup, 'SHA256', setup.sha256(package.read_bytes()).hexdigest())
    setup.main()
    selected = layout.renderer_executable()
    assert selected == Path(json.loads(manifest.read_text(encoding='utf-8'))['executable'])
    assert selected.read_bytes() == b'new' and old.read_bytes() == b'previous'
    setup.main()
    assert len(calls) == 1


def test_renderer_profile_is_shared_outside_the_conversion_temp_dir(tmp_path, monkeypatch):
    """排版引擎配置整机共用一份：临时目录里不再铺上百个文件，收尾也就不会
    触发安全删除守卫的批量拦截（评测里 docx 题两次都是这么断的）。"""
    cache = tmp_path / 'cache'
    cache.mkdir()
    monkeypatch.setattr(layout, '_cache_root', lambda: cache)
    commands = []

    class Done:
        pid = 0
        returncode = 0

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    def fake_popen(command, **kwargs):
        commands.append(command)
        (Path(kwargs['cwd']) / 'source.pdf').write_bytes(b'%PDF-1.4 fake')
        return Done()

    monkeypatch.setattr(layout.subprocess, 'Popen', fake_popen)
    monkeypatch.setattr(layout, '_isolate_renderer', lambda command, *_: command)
    source = word(tmp_path / 'work.docx')

    for index in range(2):
        output = cache / f'render-{index}'
        output.mkdir()
        layout._convert(Path(sys.executable), source, output)

    profile = cache / 'profile'
    assert (profile / 'user' / 'registrymodifications.xcu').is_file()
    # 两次转换共用同一份配置，且临时目录里没有 profile 副本
    assert all(any(profile.as_uri() in part for part in command) for command in commands)
    assert not any((cache / f'render-{index}' / 'profile').exists() for index in range(2))
    assert sorted(item.name for item in (cache / 'render-0').iterdir()) == ['conversion.log', 'source.pdf']
