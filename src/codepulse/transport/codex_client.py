"""Codex stdio JSON-RPC client, using locally generated schema field names.

Qt signals keep process I/O and approval callbacks on the GUI thread. Requests
have deadlines, stderr is drained, EOF flushes UTF-8, and all failures are
observable. No approval is silently accepted.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Signal

from ..child_env import config_search_paths, task_environment
from ..stream_markdown import UTF8Stream


def resolve_codex(executable=None):
    candidate = executable or os.environ.get('CODEPULSE_CODEX') or shutil.which('codex.exe') or shutil.which('codex') or shutil.which('codex.cmd')
    if not candidate and os.name == 'nt':
        npm = Path(os.environ.get('APPDATA', ''))/'npm'/'codex.cmd'
        if npm.is_file():
            candidate = str(npm)
        else:
            installed = Path(os.environ.get('LOCALAPPDATA', ''))/'OpenAI'/'Codex'/'bin'
            versions = list(installed.glob('*/codex.exe'))
            if versions:
                candidate = str(max(versions, key=lambda path: path.stat().st_mtime))
    if not candidate:
        raise FileNotFoundError('找不到 Codex；请安装或设置 CODEPULSE_CODEX 为可执行文件的绝对路径')
    path = Path(candidate).expanduser().resolve()
    if path.suffix.lower() in {'.cmd', '.bat', '.ps1'}:
        package = path.parent/'node_modules'/'@openai'/'codex'
        # npm Windows launchers cannot be passed directly to CreateProcess.
        # Prefer the platform executable, otherwise use Node and its JS entry.
        native = [*package.glob('node_modules/@openai/codex-*/vendor/*/bin/codex.exe'),
                  *package.glob('vendor/*/bin/codex.exe'),
                  *package.glob('node_modules/@openai/codex-*/vendor/*/codex/codex.exe')]
        if native:
            return str(native[0]), []
        script = package/'bin'/'codex.js'
        node = shutil.which('node.exe') or shutil.which('node')
        if script.is_file() and node:
            return node, [str(script)]
        raise FileNotFoundError(f'无法解析 npm Codex 启动器：{path}')
    if not path.is_file():
        raise FileNotFoundError(str(path))
    return str(path), []


def decline_result(method):
    """Schema-valid negative answers; old approval RPCs use ReviewDecision."""
    if method in {'item/commandExecution/requestApproval', 'item/fileChange/requestApproval'}:
        return {'decision': 'decline'}
    if method in {'applyPatchApproval', 'execCommandApproval'}:
        return {'decision': {'denied': {'rejection': '用户未批准此操作'}}}
    if method == 'item/permissions/requestApproval':
        return {'permissions': {}, 'scope': 'turn'}
    if method == 'item/tool/requestUserInput':
        return {'answers': {}}
    if method == 'mcpServer/elicitation/request':
        return {'action': 'decline'}
    if method == 'item/tool/call':
        return {'contentItems': [], 'success': False}
    return None


class CodexClient(QObject):
    notificationReceived = Signal(dict)
    requestReceived = Signal(dict)
    responseReceived = Signal(object, object)
    ready = Signal()
    failed = Signal(str)

    def __init__(self, parent=None, *, executable=None, timeout_ms=30000):
        super().__init__(parent)
        self.executable = executable
        self.timeout_ms = timeout_ms
        self.process = QProcess(self)
        self.process.readyReadStandardOutput.connect(self._read)
        self.process.readyReadStandardError.connect(self._read_stderr)
        self.process.errorOccurred.connect(self._process_error)
        self.process.finished.connect(self._finished)
        self.process.started.connect(self._initialize)
        self.decoder = UTF8Stream()
        self.stderr_decoder = UTF8Stream()
        self.buffer = ''
        self.stderr = ''
        self.sequence = 0
        self.pending = {}
        self.approvals = {}
        self.closing = False
        self.initialize_id = None

    def start(self, cwd):
        try:
            program, prefix = resolve_codex(self.executable)
            self.process.setWorkingDirectory(str(cwd))
            # codex 是第三方可执行程序，默认会继承整份宿主环境（含 CodePulse
            # 自己在用的密钥）。只放行配置里 ${VAR} 点名要的那几个：用环境变量
            # 认证 codex 的用户会写在配置里，没写的一律不给。项目级与用户级
            # 两份配置都要扫——key 通常只写在 ~/.codepulse/config.yaml。
            environment = QProcessEnvironment()
            for key, value in task_environment(config_search_paths(cwd)).items():
                environment.insert(key, value)
            self.process.setProcessEnvironment(environment)
            self.process.start(program, prefix+['app-server', '--listen', 'stdio://'])
        except Exception as exc:
            self.failed.emit(str(exc))

    def _initialize(self):
        self.initialize_id = self.request('initialize', {
            'clientInfo': {'name': 'codepulse', 'title': 'CodePulse', 'version': '0.1.0'},
            'capabilities': {'experimentalApi': True}})

    def _write(self, message):
        if self.process.state() != QProcess.ProcessState.Running:
            raise ConnectionError('Codex app-server 未连接')
        wire = (json.dumps(message, ensure_ascii=False)+'\n').encode('utf-8')
        if self.process.write(wire) < 0:
            raise ConnectionError('无法写入 Codex app-server')

    def request(self, method, params):
        self.sequence += 1
        key = self.sequence
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(lambda: self._timeout(key, method))
        self.pending[key] = timer
        try:
            self._write({'id': key, 'method': method, 'params': params})
            timer.start(self.timeout_ms)
        except Exception as exc:
            self.pending.pop(key).deleteLater()
            self.failed.emit(str(exc))
        return key

    def start_thread(self, cwd, **options):
        return self.request('thread/start', {'cwd': str(cwd), **options})

    def start_turn(self, thread_id, text, **options):
        return self.request('turn/start', {'threadId': thread_id,
                            'input': [{'type': 'text', 'text': text}], **options})

    def interrupt(self, thread_id, turn_id):
        return self.request('turn/interrupt', {'threadId': thread_id, 'turnId': turn_id})

    def _timeout(self, key, method):
        timer = self.pending.pop(key, None)
        if timer:
            timer.deleteLater()
            self.failed.emit(f'Codex 请求超时：{method}')

    def _read(self):
        self.buffer += self.decoder.feed(bytes(self.process.readAllStandardOutput()))
        self._lines()

    def _read_stderr(self):
        # Diagnostics never become protocol messages; keep bounded memory.
        self.stderr = (self.stderr+self.stderr_decoder.feed(bytes(self.process.readAllStandardError())))[-4096:]

    def _lines(self, *, eof=False):
        while '\n' in self.buffer:
            line, self.buffer = self.buffer.split('\n', 1)
            self._line(line)
        if eof and self.buffer.strip():
            line, self.buffer = self.buffer, ''
            self._line(line)

    def _line(self, line):
        if not line.strip():
            return
        try:
            message = json.loads(line)
            if not isinstance(message, dict):
                raise ValueError('JSON-RPC message must be an object')
            if 'method' in message:
                if 'id' in message:
                    self._server_request(message)
                else:
                    if message['method'] == 'serverRequest/resolved':
                        self._clear_approval(message['params']['requestId'])
                    self.notificationReceived.emit(message)
            elif 'id' in message:
                timer = self.pending.pop(message['id'], None)
                if timer:
                    timer.stop()
                    timer.deleteLater()
                if message.get('error') is not None:
                    self.failed.emit(message['error']['message'])
                elif message['id'] == self.initialize_id:
                    self._write({'method': 'initialized'})
                    self.ready.emit()
                else:
                    self.responseReceived.emit(message['id'], message.get('result'))
            else:
                raise ValueError('JSON-RPC message is missing method/id')
        except (ValueError, KeyError, TypeError, ConnectionError) as exc:
            self.failed.emit(f'Codex 协议错误：{exc}')

    def _server_request(self, message):
        key = message['id']
        if key in self.approvals:
            return
        fallback = decline_result(message['method'])
        if fallback is None:
            self._write({'id': key, 'error': {'code': -32601, 'message': 'Unsupported client request'}})
            return
        if not self.receivers('2requestReceived(QVariantMap)'):
            self._write({'id': key, 'result': fallback})
            return
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(lambda: self.respond(key, fallback))
        self.approvals[key] = timer
        timer.start(120000)
        self.requestReceived.emit(message)

    def _clear_approval(self, key):
        timer = self.approvals.pop(key, None)
        if timer:
            timer.stop()
            timer.deleteLater()

    def respond(self, request_id, result):
        if request_id not in self.approvals:
            return
        self._clear_approval(request_id)
        try:
            self._write({'id': request_id, 'result': result})
        except ConnectionError as exc:
            self.failed.emit(str(exc))

    def _process_error(self, error):
        if not self.closing:
            self.failed.emit('Codex 连接错误：'+self.process.errorString())

    def _finished(self, exit_code, exit_status):
        self._read()
        self.buffer += self.decoder.finish()
        self._read_stderr()
        self.stderr = (self.stderr+self.stderr_decoder.finish())[-4096:]
        self._lines(eof=True)
        for timer in self.pending.values():
            timer.stop()
            timer.deleteLater()
        self.pending.clear()
        for key in list(self.approvals):
            self._clear_approval(key)
        if not self.closing:
            self.failed.emit(f'Codex 连接已断开（退出码 {exit_code}）'+('\n'+self.stderr.strip() if self.stderr.strip() else ''))

    def close(self):
        self.closing = True
        self.process.closeWriteChannel()
        self.process.terminate()
        QTimer.singleShot(1000, self.process, self.process.kill)
