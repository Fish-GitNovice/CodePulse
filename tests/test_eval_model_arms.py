from pathlib import Path


def test_model_arms_require_expected_completion(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'scripts'))
    from eval_model_arms import passed

    ok = {'answer': True}
    assert passed(ok, '', 'stop', False)
    assert passed({'first_tool': True}, '', 'blocked_tool', True)
    assert not passed(ok, '', 'blocked_tool', False)
    assert not passed(ok, '', 'stop', True)
    assert not passed({'first_tool': False}, '', 'blocked_tool', True)
    assert not passed(ok, 'TimeoutError', 'stop', False)
    assert not passed(ok, '', 'length', False)
    assert not passed({}, '', 'stop', False)
