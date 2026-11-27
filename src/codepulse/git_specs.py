"""Shared Git tool contracts; no subprocesses or GUI imports at startup."""
from __future__ import annotations

from typing import Any
import re

GIT_READ_TOOLS = frozenset({'git_status', 'git_diff', 'git_log', 'git_branches', 'git_remotes'})
GIT_TOOL_NAMES = (
    'git_status', 'git_diff', 'git_log', 'git_stage', 'git_unstage', 'git_commit',
    'git_branches', 'git_branch', 'git_switch', 'git_remotes', 'git_remote',
    'git_fetch', 'git_pull', 'git_push', 'git_init', 'git_clone',
)
GIT_TITLES = dict(zip(GIT_TOOL_NAMES, (
    '查看 Git 状态', '查看 Git 差异', '查看提交历史', '暂存文件', '取消暂存', '提交暂存更改',
    '列出 Git 分支', '管理 Git 分支', '切换 Git 分支', '查看 Git 远端', '管理 Git 远端',
    '获取远端更新', '快进拉取', '推送 Git 分支', '初始化 Git 仓库', '克隆 Git 仓库',
)))

_PATH = {'type': 'string', 'description': '仓库目录，默认当前工作目录；clone 时为新仓库目标目录'}
_FILES = {'type': 'array', 'items': {'type': 'string', 'minLength': 1}, 'minItems': 1, 'maxItems': 200,
          'description': '仓库根目录下的明确相对路径，按字面匹配；目录包含其子文件，不展开通配符'}
_TEXT = {'type': 'string', 'minLength': 1}
_REF = {**_TEXT, 'description': '分支名或提交引用，不能以减号开头'}
_BOOL = {'type': 'boolean'}
_FIELDS: dict[str, dict[str, Any]] = {
    'git_status': {},
    'git_diff': {'paths': _FILES, 'staged': _BOOL, 'ref': _REF},
    'git_log': {'paths': _FILES, 'ref': _REF, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}},
    'git_stage': {'paths': _FILES}, 'git_unstage': {'paths': _FILES},
    'git_commit': {'message': {**_TEXT, 'description': '提交说明；只提交当前暂存区，不自动暂存，不改作者身份'}},
    'git_branches': {},
    'git_branch': {'action': {'type': 'string', 'enum': ['create', 'delete']}, 'name': _REF, 'start_point': _REF},
    'git_switch': {'name': _REF},
    'git_remotes': {},
    'git_remote': {'action': {'type': 'string', 'enum': ['add', 'remove']}, 'name': _REF, 'url': _TEXT},
    'git_fetch': {'remote': _REF, 'branch': _REF},
    'git_pull': {'remote': _REF, 'branch': _REF},
    'git_push': {'remote': _REF, 'branch': _REF, 'remote_branch': _REF, 'set_upstream': _BOOL},
    'git_init': {'branch': _REF},
    'git_clone': {'url': _TEXT, 'branch': _REF},
}
_REQUIRED = {'git_stage': ['paths'], 'git_unstage': ['paths'], 'git_commit': ['message'],
             'git_branch': ['action', 'name'], 'git_switch': ['name'], 'git_remote': ['action', 'name'],
             'git_clone': ['url', 'path']}
GIT_SCHEMAS = {name: {'type': 'object', 'additionalProperties': False,
                      'properties': {'path': _PATH, **fields}, 'required': _REQUIRED.get(name, [])}
               for name, fields in _FIELDS.items()}


def validate_git(name: str, args: dict[str, Any]) -> None:
    contract = GIT_SCHEMAS[name]
    if set(args) - contract['properties'].keys():
        raise ValueError('未知 Git 参数')
    for key in contract['required']:
        if key not in args:
            raise ValueError(f'缺少参数：{key}')
    for key, value in args.items():
        field = contract['properties'][key]
        kind = field['type']
        if kind == 'boolean':
            if type(value) is not bool:
                raise ValueError(f'{key} 必须为布尔值')
        elif kind == 'integer':
            if type(value) is not int or not field['minimum'] <= value <= field['maximum']:
                raise ValueError(f'{key} 超出允许的整数范围')
        elif kind == 'array':
            if not isinstance(value, list) or not 1 <= len(value) <= 200:
                raise ValueError('paths 必须包含 1–200 个明确路径')
            if any(not isinstance(item, str) or not item.strip() or '\0' in item for item in value):
                raise ValueError('paths 包含无效路径')
        elif not isinstance(value, str) or not value.strip() or '\0' in value:
            raise ValueError(f'{key} 必须为非空字符串且不包含空字符')
        if 'enum' in field and value not in field['enum']:
            raise ValueError(f'{key} 不在允许范围内')
        if key in {'name', 'ref', 'start_point', 'branch', 'remote', 'remote_branch'}:
            if value.startswith('-') or any(ord(char) < 32 for char in value):
                raise ValueError(f'{key} 不能为选项或包含控制字符')
    if name == 'git_remote' and args['action'] == 'add' and not args.get('url'):
        raise ValueError('添加远端需要 url')
    if name == 'git_remote' and args['action'] == 'remove' and 'url' in args:
        raise ValueError('删除远端不接受 url')
    if name == 'git_branch' and args['action'] == 'delete' and 'start_point' in args:
        raise ValueError('删除分支不接受 start_point')
    if name in {'git_clone', 'git_remote'} and args.get('url'):
        url = args['url']
        if url.startswith('-') or re.match(r'^[A-Za-z][A-Za-z0-9+.-]*::', url) or any(ord(char) < 32 for char in url):
            raise ValueError('远端地址无效，不允许选项、外部命令协议或控制字符')
        # 本地来源一并拒绝（2026-11-17 审计 P2-7）：`file:///C:/secret-repo`、
        # `C:/Users/x/repo`、UNC 与裸绝对路径都会把沙箱之外的仓库复制进项目
        # 再被读出，是真实的越沙箱读取通道。clone/remote-add 只收网络 URL
        # （https/ssh/git 协议或 git@host:path 的 scp 形式）。
        if (re.match(r'^[A-Za-z]:', url)
                or url.startswith('/')
                or url.startswith('\\')
                or re.match(r'^(?:file|ftp|ftps|ws|wss|data|local|disk|ext):', url, re.I)):
            raise ValueError('远端地址必须是网络 URL（https://、ssh:// 或 git@host:path 形式）；'
                             '本地路径克隆会读取项目之外的文件，被拒绝')
        is_network_url = bool(re.match(r'^(?:https?|ssh|git)://\S+', url, re.I))
        is_scp_url = bool(re.match(r'^[^\s@:/\\]+@[^\s@:/\\]+:[^\s]+$', url))
        if not (is_network_url or is_scp_url):
            raise ValueError('远端地址必须是网络 URL（https://、ssh://、git:// 或 git@host:path 形式）；'
                             '相对路径或本地路径被拒绝')
