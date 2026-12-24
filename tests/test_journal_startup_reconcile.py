"""取消与进程遗留的执行记录必须脱离 running，且不能削弱人工核对拦截。

覆盖审计 P1-2：
* 用户停止时正在执行的写操作转为 uncertain，主记录不再停留在 running；
* 启动对账按进程存活证据判定，不凭时间戳误杀另一窗口的长任务；
* 遗留 running 的写步骤转为 uncertain 后，restore 仍然拒绝重放。
"""
import asyncio
from contextlib import aclosing
from copy import deepcopy
import hashlib
import subprocess
import sys

import pytest

from codepulse.agent import Agent
from codepulse.conversation import Conversation
from codepulse.execution import (
    ExecutionJournal, RecoveryBlocked, owner_token, reconcile_on_startup,
)
from codepulse.llm import StreamEnd, ToolCallComplete, ToolUseBlock
from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry


CHILD = '''
import sys, time
from filelock import FileLock
locks = [FileLock(path, thread_local=False) for path in sys.argv[1:]]
for lock in locks:
    lock.acquire(timeout=10)
print('ready', flush=True)
time.sleep(60)
'''


class Provider:
    name = model = 'offline'
    context_window = 200_000

    def __init__(self, scripts):
        self.scripts, self.requests = scripts, []

    async def stream(self, request):
        index = len(self.requests)
        self.requests.append(deepcopy(request))
        for event in self.scripts[index]:
            if isinstance(event, Exception):
                raise event
            yield event

    async def close(self):
        return None


def make_agent(root, provider):
    registry = new_default_registry(root)
    engine = PermissionEngine(root, mode='bypassPermissions', sandbox=registry.sandbox, user_dir=root / 'rules')
    agent = Agent(provider, registry, 'test system', permission_engine=engine)
    agent.execution_journal = ExecutionJournal(root)
    return agent


@pytest.fixture
def holder():
    processes = []

    def hold(*paths):
        process = subprocess.Popen([sys.executable, '-c', CHILD, *map(str, paths)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        processes.append(process)
        assert process.stdout.readline().strip() == 'ready', process.stderr.read()
        return process

    yield hold
    for process in processes:
        process.kill()
        process.wait(timeout=10)
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()


def pending(journal, tool='write', arguments=None):
    call = ToolCallComplete('step-1', tool, arguments or {'path': 'a.txt', 'content': 'A'})
    conversation = Conversation()
    conversation.add_user('写入文件')
    conversation.add_assistant('', tool_uses=[ToolUseBlock(call.tool_id, call.tool_name, call.arguments)])
    ident = journal.begin(conversation.messages(), {})
    journal.intent(ident, call, False)
    return ident, call


def claim_path(journal, run_id):
    return journal.path.parent / (hashlib.sha256(run_id.encode()).hexdigest()[:32] + '.execution.lock')


def marker_path(journal, token):
    return journal.path.parent / '.journal-owners' / f'{token}.lock'


def status_of(journal, run_id):
    with journal.connect() as db:
        run = db.execute('SELECT status FROM executions WHERE id=?', (run_id,)).fetchone()[0]
        steps = [row[0] for row in db.execute('SELECT status FROM steps WHERE run_id=?', (run_id,))]
    return run, steps


def test_cancelled_tool_step_becomes_uncertain_and_the_run_leaves_running(tmp_path, monkeypatch):
    provider = Provider([[ToolCallComplete('t1', 'write', {'path': 'a.txt', 'content': 'A'}),
                          StreamEnd(stop_reason='tool_calls')]])
    agent = make_agent(tmp_path, provider)
    journal = agent.execution_journal
    tool = agent.registry.get('write')

    async def scenario():
        running = asyncio.Event()

        async def hang(args):
            running.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(tool, 'execute', hang)
        conversation = Conversation()
        conversation.add_user('写入文件')

        async def collect():
            async with aclosing(agent.run(conversation)) as events:
                return [event async for event in events]

        task = asyncio.create_task(collect())
        await asyncio.wait_for(running.wait(), 10)
        for _ in range(500):
            if agent.execution_id and status_of(journal, agent.execution_id)[1] == ['running']:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())
    run_status, steps = status_of(journal, agent.execution_id)
    assert steps == ['uncertain']
    assert run_status != 'running'


def test_reconcile_marks_a_dead_owner_run_and_restore_still_refuses_replay(tmp_path):
    journal = ExecutionJournal(tmp_path)
    ident, call = pending(journal)
    with journal.connect() as db:
        db.execute("UPDATE executions SET owner='999999-dead' WHERE id=?", (ident,))

    assert journal.reconcile_stale_runs() == 1
    run_status, steps = status_of(journal, ident)
    assert (run_status, steps) == ('interrupted', ['uncertain'])
    with pytest.raises(RecoveryBlocked, match='待核对'):
        journal.restore(ident)

    journal.resolve(ident, call.tool_id, 'not_applied')
    conversation, record = journal.restore(ident)
    assert record['steps'][0]['status'] == 'not_applied'
    assert conversation.history[-1].tool_results[0].is_error


def test_reconcile_leaves_a_run_owned_by_a_live_process_alone(tmp_path, holder):
    journal = ExecutionJournal(tmp_path)
    ident, _ = pending(journal)
    token = '424242-live'
    marker = marker_path(journal, token)
    marker.parent.mkdir(parents=True, exist_ok=True)
    with journal.connect() as db:
        db.execute('UPDATE executions SET owner=? WHERE id=?', (token, ident))
    holder(marker)

    assert journal.reconcile_stale_runs() == 0
    assert status_of(journal, ident) == ('running', ['running'])


def test_reconcile_runs_once_per_process_even_for_new_journals(tmp_path):
    journal = ExecutionJournal(tmp_path)
    ident, _ = pending(journal)
    with journal.connect() as db:
        db.execute("UPDATE executions SET owner='999999-dead' WHERE id=?", (ident,))

    assert reconcile_on_startup(journal) == 1
    assert reconcile_on_startup(ExecutionJournal(tmp_path)) == 0
    assert status_of(journal, ident) == ('interrupted', ['uncertain'])


def test_a_legacy_run_without_an_owner_is_left_for_the_next_upgrade(tmp_path):
    journal = ExecutionJournal(tmp_path)
    ident, _ = pending(journal)
    assert journal.reconcile_stale_runs() == 0
    assert status_of(journal, ident) == ('running', ['running'])


def test_claim_notice_distinguishes_a_live_owner_from_a_dead_one(tmp_path, holder):
    journal = ExecutionJournal(tmp_path)
    ident, _ = pending(journal)
    holder(claim_path(journal, ident), marker_path(journal, '424242-live'))
    with journal.connect() as db:
        db.execute("UPDATE executions SET owner='424242-live' WHERE id=?", (ident,))
    with pytest.raises(RecoveryBlocked, match='仍在运行'):
        with journal.claim(ident):
            pass

    with journal.connect() as db:
        db.execute("UPDATE executions SET owner='999999-dead' WHERE id=?", (ident,))
    with pytest.raises(RecoveryBlocked, match='已退出'):
        with journal.claim(ident):
            pass


def test_a_read_only_step_never_blocks_resume_after_a_stop(tmp_path):
    journal = ExecutionJournal(tmp_path)
    conversation = Conversation()
    conversation.add_user('读取文件')
    ident = journal.begin(conversation.messages(), {})
    journal.intent(ident, ToolCallComplete('r1', 'read', {'path': 'a.txt'}), True)

    journal.interrupt(ident)
    assert status_of(journal, ident) == ('interrupted', ['not_applied'])
    conversation, record = journal.restore(ident)
    assert record['status'] == 'interrupted'


def test_own_token_is_recognised_as_live(tmp_path):
    journal = ExecutionJournal(tmp_path)
    assert owner_token(journal.path) == owner_token(journal.path)
    assert marker_path(journal, owner_token(journal.path)).exists()
