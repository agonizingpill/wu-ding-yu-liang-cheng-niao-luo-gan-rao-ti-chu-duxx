from sqlalchemy import Column, Float, ForeignKey, JSON, String, Table

from core.db import metadata


artifact_flags = Table('artifact_flags', metadata,
    Column('code', String(64), primary_key=True),
    Column('window_code', String(160), ForeignKey('weight_windows.code'), nullable=False),
    Column('score', Float, nullable=False),
    Column('limit_value', Float, nullable=False),
    Column('action', String(160), nullable=False),
    Column('token', String(64), nullable=False, unique=True),
    # 签认时冻结的判分材料：目标窗与基线窗编号（含末 12 个留作定阈值的窗）
    Column('target_code', String(160), nullable=True),
    Column('baseline_codes', JSON, nullable=True),
    # 重放状态：已重放／无法重放／材料退回
    Column('replay_status', String(32), nullable=True),
)
