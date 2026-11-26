from fastapi import HTTPException
from sqlalchemy import select

from core.queueing import submit, result
from core.records import get, insert, need, scan, update
from domain.weight_windows_model import weight_windows
from domain.artifact_flags_model import artifact_flags
from domain.learning import calculate

MIN_BASELINE = 30


def _baseline_for(conn, target):
    """同秤架的已登记历史窗，末 12 个由 calculate 留作 0.95 定阈值窗。"""
    return [x for x in scan(conn, weight_windows) if x['gauge'] == target['gauge'] and
            x['code'] != target['code'] and x['state'] == '已登记']


def _find_by_token(conn, token):
    return conn.execute(select(artifact_flags).where(artifact_flags.c.token == token)).mappings().first()


def decompose(conn, user, data):
    row = get(conn, weight_windows, data.window_code)
    history = _baseline_for(conn, row)
    need(len(history) >= MIN_BASELINE, '至少需要同秤架三十窗基线')
    return submit(user, {'target': row, 'baseline': history})


def classify_pulse(conn, user, data):
    target = get(conn, weight_windows, data.window_code, lock=True)
    prior = _find_by_token(conn, data.token)
    if prior is not None:
        # 签认受理后中断的恢复路径：分析号即使已过期，也接着原签条签，重试不新增签条
        need(prior['window_code'] == target['code'], '该分析号已用于另一观测窗的签条')
        return dict(prior)
    need(target['state'] == '已登记', '观测窗此前已有处置')
    need(data.action in ('保留', '排除'), '选择保留或排除')
    try:
        run = result(user, data.token)
        need(run['input']['target']['code'] == target['code'], '分析号与观测窗不匹配')
        metrics = run['result']
        baseline = run['input']['baseline']
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        # 分析号已过期：用当时口径的三路读数、训练窗与留作定阈值的窗就地重算
        baseline = _baseline_for(conn, target)
        need(len(baseline) >= MIN_BASELINE, '至少需要同秤架三十窗基线')
        metrics = calculate({'target': target, 'baseline': baseline})
    if data.action == '排除':
        need(not target['protected'], '人工保留窗口禁止剔除')
        need(metrics['score'] > metrics['cutoff'], '无足够残差证据剔除')
    row = insert(conn, artifact_flags, code=data.code, window_code=target['code'],
        score=metrics['score'], limit_value=metrics['cutoff'], action=data.action, token=data.token,
        target_code=target['code'], baseline_codes=[x['code'] for x in baseline])
    update(conn, weight_windows, target['code'],
           state='脉冲排除' if data.action == '排除' else '人工保留')
    return row


def replay_judgement(conn, user, data):
    """按签条冻结的原样本重放判分，不依赖仍在 Redis 中的分析号。"""
    flag = get(conn, artifact_flags, data.code, lock=True)
    codes = flag['baseline_codes']
    if not codes:
        row = update(conn, artifact_flags, flag['code'], replay_status='无法重放')
        return {**row, 'replay': {'status': '无法重放',
                'reason': '旧签条缺少原样本快照，无法按当时的训练窗重放'}}
    windows = {x['code']: x for x in scan(conn, weight_windows)}
    target_code = flag['target_code'] or flag['window_code']
    target = windows.get(target_code)
    missing = [c for c in codes if c not in windows]
    if target is None or missing or len(codes) < MIN_BASELINE:
        update(conn, artifact_flags, flag['code'], replay_status='材料退回')
        if target is not None:
            update(conn, weight_windows, target_code, state='待复核')
        return {**get(conn, artifact_flags, flag['code']), 'replay': {
            'status': '材料退回',
            'reason': '判分材料不全，观测窗仍待复核',
            'missing_windows': missing + ([] if target is not None else [target_code])}}
    metrics = calculate({'target': target, 'baseline': [windows[c] for c in codes]})
    matched = (metrics['score'] == flag['score'] and metrics['cutoff'] == flag['limit_value'])
    row = update(conn, artifact_flags, flag['code'], replay_status='已重放')
    # 材料补齐后重放成功，恢复签条所载处置对应的窗状态
    update(conn, weight_windows, target_code,
           state='脉冲排除' if flag['action'] == '排除' else '人工保留')
    return {**row, 'replay': {
        'status': '已重放',
        'metrics': metrics,
        'matches_ticket': matched,
        'ticket': {'score': flag['score'], 'limit_value': flag['limit_value']}}}
