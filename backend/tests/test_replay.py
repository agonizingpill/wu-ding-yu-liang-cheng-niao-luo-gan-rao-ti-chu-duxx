from tests.conftest import run_worker_once

from core.queueing import broker


def list_flags(client, headers):
    return client.get('/artifact_flags', headers=headers).json()


def get_flag(client, headers, code):
    return next(x for x in list_flags(client, headers) if x['code'] == code)


def seed_flag(client, reviewer, code, window_code, action='排除'):
    """走完整 decompose -> worker -> classify 流程，产出一张新签条。"""
    resp = client.post('/artifact_flags/decompose', json={'window_code': window_code},
                       headers=reviewer)
    assert resp.status_code == 200
    token = resp.json()['token']
    run_worker_once()
    resp = client.post('/artifact_flags/classify-pulse',
                       json={'code': code, 'token': token, 'window_code': window_code,
                             'action': action}, headers=reviewer)
    assert resp.status_code == 200, resp.text
    return token, resp.json()


def test_seed_ticket_carries_replay_snapshot(client, reviewer):
    flag = get_flag(client, reviewer, 'PULSE-0')
    assert flag['replay_status'] == '已重放'
    assert flag['target_code'] == 'W-03'
    assert len(flag['baseline_codes']) == 47
    assert 'W-03' not in flag['baseline_codes']


def test_replay_recomputes_seed_ticket_and_keeps_recorded_values(client, reviewer):
    resp = client.post('/artifact_flags/replay-judgement', json={'code': 'PULSE-0'},
                       headers=reviewer)
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    replay = payload['replay']
    assert replay['status'] == '已重放'
    # 种子签条分数是手写示意值，重算值与签条不同，但签条原值保持不动
    assert replay['matches_ticket'] is False
    assert replay['ticket'] == {'score': 0.1, 'limit_value': 3.1}
    assert replay['metrics']['baseline'] == 47
    assert replay['metrics']['held_out'] == 12
    assert payload['score'] == 0.1 and payload['limit_value'] == 3.1


def test_replay_after_algorithm_change_still_returns_ticket_values(client, reviewer, monkeypatch):
    # 模拟算法升级：重放口径变化后分数不再相同，但签条上的分数与阈值保持不动
    from domain import artifact_flags_service as service
    original = service.calculate

    def upgraded(data):
        out = original(data)
        out['score'] = round(out['score'] + 0.5, 4)
        return out

    monkeypatch.setattr(service, 'calculate', upgraded)
    resp = client.post('/artifact_flags/replay-judgement', json={'code': 'PULSE-0'},
                       headers=reviewer)
    assert resp.status_code == 200
    replay = resp.json()['replay']
    assert replay['status'] == '已重放'
    assert replay['matches_ticket'] is False
    assert replay['ticket']['score'] != replay['metrics']['score']
    stored = get_flag(client, reviewer, 'PULSE-0')
    # 签条原值不被重算覆盖
    assert stored['score'] == replay['ticket']['score']
    assert stored['replay_status'] == '已重放'


def test_classify_snapshots_materials_and_replay_matches(client, reviewer):
    token, row = seed_flag(client, reviewer, 'PULSE-NEW', 'W-14')
    assert row['target_code'] == 'W-14'
    assert len(row['baseline_codes']) >= 30
    assert 'W-14' not in row['baseline_codes']
    resp = client.post('/artifact_flags/replay-judgement', json={'code': 'PULSE-NEW'},
                       headers=reviewer)
    assert resp.json()['replay']['matches_ticket'] is True


def test_recovery_after_acceptance_with_expired_analytic_token(client, reviewer):
    window_code = 'W-17'
    resp = client.post('/artifact_flags/decompose', json={'window_code': window_code},
                       headers=reviewer)
    token = resp.json()['token']
    run_worker_once()
    # 受理后中断：分析号在 Redis 中过期被清掉
    broker.delete(f'compute:{token}')
    payload = {'code': 'PULSE-EXPIRED', 'token': token, 'window_code': window_code,
               'action': '排除'}
    resp = client.post('/artifact_flags/classify-pulse', json=payload, headers=reviewer)
    assert resp.status_code == 200, resp.text
    assert resp.json()['token'] == token
    # 重试不新增签条，幂等返回原签条
    again = client.post('/artifact_flags/classify-pulse', json=payload, headers=reviewer)
    assert again.status_code == 200
    assert again.json()['code'] == 'PULSE-EXPIRED'
    assert len(list_flags(client, reviewer)) == len({
        f['code'] for f in list_flags(client, reviewer)})


def test_replay_idempotent_without_creating_tickets(client, reviewer):
    before = len(list_flags(client, reviewer))
    for _ in range(2):
        resp = client.post('/artifact_flags/replay-judgement', json={'code': 'PULSE-0'},
                           headers=reviewer)
        assert resp.status_code == 200
    assert len(list_flags(client, reviewer)) == before


def test_replay_missing_baseline_returns_materials_and_window_pending_review(client, reviewer):
    token, _ = seed_flag(client, reviewer, 'PULSE-GAP', 'W-23')
    # 补录前的旧基线窗被移除，材料不全
    missing_code = next(iter(get_flag(client, reviewer, 'PULSE-GAP')['baseline_codes']))
    # 没有删除接口：直接在库层面模拟原样本缺失
    from core.db import engine
    from sqlalchemy import text
    with engine.begin() as conn:
        conn.execute(text('DELETE FROM weight_windows WHERE code = :c'), {'c': missing_code})
    resp = client.post('/artifact_flags/replay-judgement', json={'code': 'PULSE-GAP'},
                       headers=reviewer)
    assert resp.status_code == 200
    replay = resp.json()['replay']
    assert replay['status'] == '材料退回'
    assert missing_code in replay['missing_windows']
    flag = get_flag(client, reviewer, 'PULSE-GAP')
    assert flag['replay_status'] == '材料退回'
    window = next(x for x in client.get('/weight_windows', headers=reviewer).json()
                  if x['code'] == 'W-23')
    assert window['state'] == '待复核'


def test_replay_succeeds_after_materials_are_re_recorded(client, reviewer):
    # 自包含：先退回，再把缺失的原样本补录回来，重放成功且窗恢复签条所载处置
    seed_flag(client, reviewer, 'PULSE-GAP2', 'W-24')
    missing = get_flag(client, reviewer, 'PULSE-GAP2')['baseline_codes'][0]
    from core.db import engine
    from sqlalchemy import text
    with engine.begin() as conn:
        conn.execute(text('DELETE FROM weight_windows WHERE code = :c'), {'c': missing})
    rejected = client.post('/artifact_flags/replay-judgement', json={'code': 'PULSE-GAP2'},
                           headers=reviewer)
    assert rejected.json()['replay']['status'] == '材料退回'
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO weight_windows (code, gauge, probes, rain_mm, protected, state) "
            "VALUES (:c, 'G-SCI', '[0.0, 0.0, 0.0]', 0.0, 0, '已登记')"), {'c': missing})
    resp = client.post('/artifact_flags/replay-judgement', json={'code': 'PULSE-GAP2'},
                       headers=reviewer)
    assert resp.status_code == 200
    assert resp.json()['replay']['status'] == '已重放'
    window = next(x for x in client.get('/weight_windows', headers=reviewer).json()
                  if x['code'] == 'W-24')
    assert window['state'] == '脉冲排除'


def test_legacy_ticket_without_snapshot_cannot_replay(client, reviewer):
    from core.db import engine
    from sqlalchemy import text
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO artifact_flags (code, window_code, score, limit_value, action, token, "
            "target_code, baseline_codes, replay_status) VALUES "
            "('PULSE-OLD', 'W-07', 1.0, 2.0, '保留', 'legacy-token', NULL, NULL, NULL)"))
    resp = client.post('/artifact_flags/replay-judgement', json={'code': 'PULSE-OLD'},
                       headers=reviewer)
    assert resp.status_code == 200
    body = resp.json()
    assert body['replay']['status'] == '无法重放'
    assert body['replay_status'] == '无法重放'
    # 观测窗状态不被改动
    window = next(x for x in client.get('/weight_windows', headers=reviewer).json()
                  if x['code'] == 'W-07')
    assert window['state'] == '已登记'


def test_protected_window_rejection_blocks_exclusion_even_when_token_expired(client, reviewer):
    window_code = 'W-08'
    resp = client.post('/weight_windows/protect-window',
                       json={'window_code': window_code, 'protected': True}, headers=reviewer)
    assert resp.status_code == 200
    resp = client.post('/artifact_flags/decompose', json={'window_code': window_code},
                       headers=reviewer)
    token = resp.json()['token']
    run_worker_once()
    broker.delete(f'compute:{token}')
    resp = client.post('/artifact_flags/classify-pulse',
                       json={'code': 'PULSE-PROT', 'token': token,
                             'window_code': window_code, 'action': '排除'}, headers=reviewer)
    assert resp.status_code == 409
    assert '人工保留' in resp.json()['detail']
    # 未产生签条
    assert all(f['code'] != 'PULSE-PROT' for f in list_flags(client, reviewer))


def test_viewer_cannot_replay_and_operator_cannot_classify(client, viewer, operator):
    resp = client.post('/artifact_flags/replay-judgement', json={'code': 'PULSE-0'},
                       headers=viewer)
    assert resp.status_code == 403
    resp = client.post('/artifact_flags/classify-pulse',
                       json={'code': 'X', 'token': 't', 'window_code': 'W-00', 'action': '保留'},
                       headers=operator)
    assert resp.status_code == 403


def test_unknown_ticket_replay_returns_404(client, reviewer):
    resp = client.post('/artifact_flags/replay-judgement', json={'code': 'NO-SUCH-FLAG'},
                       headers=reviewer)
    assert resp.status_code == 404


def test_classify_rejects_token_bound_to_other_window(client, reviewer):
    resp = client.post('/artifact_flags/decompose', json={'window_code': 'W-09'},
                       headers=reviewer)
    token = resp.json()['token']
    run_worker_once()
    resp = client.post('/artifact_flags/classify-pulse',
                       json={'code': 'PULSE-MISMATCH', 'token': token, 'window_code': 'W-10',
                             'action': '保留'}, headers=reviewer)
    assert resp.status_code == 409
    assert '不匹配' in resp.json()['detail']
