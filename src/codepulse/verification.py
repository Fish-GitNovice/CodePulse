"""Separate a model's natural stop from evidence-backed task completion."""
from __future__ import annotations

import json
from pathlib import Path


class CompletionTracker:
    def __init__(self, project=None):
        self.project = Path(project or '.').resolve()
        self.operations = {}
        self.checks = []
        self.unverified_artifacts = {}
        self.position = 0

    def observe(self, call, result, *, read_only):
        self.position += 1
        target = next((call.arguments[key] for key in ('path', 'url', 'command', 'page_id', 'action')
                       if call.arguments.get(key)), '')
        if call.arguments.get('path'):
            target = str((self.project / str(target)).resolve())
        # Different parameterized external calls must not overwrite one another.
        key = (call.tool_name, str(target) or json.dumps(call.arguments, sort_keys=True))
        # Administrative calls do not create a separate business deliverable.
        administrative = {'load_skill', 'ask_user', 'schedule', 'TeamCreate', 'TeamDelete', 'TaskCreate',
                          'TaskUpdate', 'deliver'}
        if not result.is_error and (read_only or call.tool_name in administrative):
            self.operations.pop(key, None)
        if (not read_only and call.tool_name not in administrative) or result.is_error:
            try:
                returned = json.loads(result.content)
            except (ValueError, TypeError):
                returned = {}
            if not isinstance(returned, dict):
                returned = {}
            self.operations[key] = {'tool': call.tool_name, 'tool_id': call.tool_id, 'target': key[1], 'failed': result.is_error,
                                    'position': self.position,
                                    'page_id': returned.get('page_id', call.arguments.get('page_id')),
                                    'code': result.code, 'evidence': getattr(result, 'verification', None)}
        if call.tool_name in {'verify_task', 'validate_file', 'deliver'}:
            try:
                report = json.loads(result.content)
            except (ValueError, TypeError):
                report = {}
            if not isinstance(report, dict):
                report = {}
            if call.tool_name == 'validate_file':
                report = {'verification': {'status': 'passed' if report.get('status') == 'structure_valid' else 'failed',
                                          'checks': [{'kind': 'file', 'passed': not result.is_error,
                                                      'evidence': report}]}}
            if call.tool_name == 'verify_task':
                self.checks.append({**report, 'position': self.position})
                return
            verification = report.get('verification')
            if not isinstance(verification, dict):
                return
            if call.tool_name == 'deliver' and verification.get('status') != 'passed':
                self.unverified_artifacts[key[1]] = {'path': report.get('path', key[1]), **verification}
                return
            if call.tool_name == 'deliver':
                self.unverified_artifacts.pop(key[1], None)
            self.checks.append({**verification, 'position': self.position})

    def assessment(self):
        operations = list(self.operations.values())
        failures = [op for op in operations if op['failed']]
        explicit = bool(self.checks) and self.checks[-1].get('status') == 'passed'
        def covered(op):
            # Unrelated successful checks cannot clear an unchecked operation.
            for report in self.checks:
                if report.get('position', 0) <= op['position']:
                    continue
                for check in report.get('checks', []):
                    evidence = check.get('evidence', {})
                    if check.get('passed') and op['target'] and evidence.get('path'):
                        if Path(evidence['path']).resolve() == Path(op['target']).resolve():
                            return True
                    if (check.get('passed') and check.get('kind') == 'browser' and op['tool'] == 'browser'
                            and op.get('page_id') and evidence.get('page_id') == op['page_id']):
                        return True
                    if check.get('passed') and evidence.get('tool_id') == op['tool_id']:
                        return True
            return False
        unchecked = [op for op in operations if not op['failed']
                     and (op['evidence'] or {}).get('status') != 'passed'
                     and op['tool'] not in {'verify_task'} and not covered(op)]
        blocked = any(op['code'] in {'permission_denied', 'rule', 'tool_filtered', 'vision_unavailable',
                                    'path_outside_project', 'recovery_required'} for op in failures)
        failed_checks = bool(self.checks) and self.checks[-1].get('status') != 'passed'
        status = ('needs_attention' if blocked else 'partial' if failures or failed_checks or unchecked
                  else 'completed' if operations or self.checks else 'answered')
        return {'status': status, 'checks': self.checks[-20:], 'failed_operations': failures,
                'unverified_operations': unchecked,
                'unverified_artifacts': list(self.unverified_artifacts.values()),
                'scope': 'explicit_checks' if explicit else 'observed_tool_results',
                'not_checked': ['未声明的业务要求和内容正确性不会因模型结束回复而自动通过']}
