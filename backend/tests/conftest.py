import os
import sys
from pathlib import Path

import fakeredis
import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

DB_PATH = Path('/tmp/replay-integration.db')
if DB_PATH.exists():
    DB_PATH.unlink()

os.environ.setdefault('DATABASE_URL', f'sqlite:///{DB_PATH}')
os.environ.setdefault('REDIS_URL', 'redis://localhost:6379/0')
os.environ.setdefault('JWT_SECRET', 'test-secret')
os.environ['SEED_DEMO'] = 'false'

import core.queueing as queueing  # noqa: E402
from core.app import app  # noqa: E402
from core.db import metadata, engine  # noqa: E402
from domain.learning import calculate  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

queueing.broker = fakeredis.FakeRedis(decode_responses=True)


def run_worker_once():
    """模拟 worker：从队列取一个任务并就地计算。"""
    item = queueing.broker.lmove(queueing.QUEUE, f'{queueing.QUEUE}:processing',
                                 src='LEFT', dest='RIGHT')
    if item is None:
        return None
    import json
    job = json.loads(item)
    status = {'owner': job['owner'], 'input': job['input']}
    try:
        status.update(status='ready', result=calculate(job['input']))
    except ValueError as exc:
        status.update(status='rejected', detail=str(exc))
    queueing.broker.set(f'compute:{job["token"]}', json.dumps(status, allow_nan=False), ex=86400)
    queueing.broker.lrem(f'{queueing.QUEUE}:processing', 1, item)
    return job['token']


@pytest.fixture
def client():
    # 每个用例独立重建库，避免窗口状态在用例间串扰
    metadata.drop_all(engine)
    metadata.create_all(engine)
    from scripts.seed_demo import seed
    seed()
    queueing.broker.flushdb()
    with TestClient(app) as c:
        yield c
    metadata.drop_all(engine)


def login(client, role):
    resp = client.post('/auth/login', json={'email': f'{role}@demo.test',
                                            'password': 'DemoC0de!2026'})
    assert resp.status_code == 200
    return {'Authorization': 'Bearer ' + resp.json()['token']}


@pytest.fixture
def reviewer(client):
    return login(client, 'reviewer')


@pytest.fixture
def operator(client):
    return login(client, 'operator')


@pytest.fixture
def viewer(client):
    return login(client, 'viewer')
