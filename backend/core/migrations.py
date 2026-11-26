from sqlalchemy import inspect, text

from core.db import engine

# 既有部署的 artifact_flags 表需要补齐按签条重放所需的留痕列
REPLAY_COLUMNS = {
    'target_code': 'VARCHAR(160)',
    'baseline_codes': 'JSON',
    'replay_status': 'VARCHAR(32)',
}


def migrate():
    inspector = inspect(engine)
    if 'artifact_flags' not in inspector.get_table_names():
        return
    existing = {col['name'] for col in inspector.get_columns('artifact_flags')}
    with engine.begin() as conn:
        for name, ddl_type in REPLAY_COLUMNS.items():
            if name not in existing:
                conn.execute(text(f'ALTER TABLE artifact_flags ADD COLUMN {name} {ddl_type}'))
        # 旧签条没有原样本快照，天然无法重放
        conn.execute(text("UPDATE artifact_flags SET replay_status = '无法重放' "
                          "WHERE baseline_codes IS NULL AND replay_status IS NULL"))
