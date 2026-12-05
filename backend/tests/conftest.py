"""Pytest 引导：把 backend 目录放进 sys.path，并为核心配置提供默认环境变量。

已有环境变量（例如评测方提供的 DATABASE_URL）优先；默认指向本机验证用 Postgres。
"""
import os
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

os.environ.setdefault("DATABASE_URL", "postgresql://wangxu@127.0.0.1:18199/wangxu")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")
os.environ.setdefault("PROJECT_ID", "wangxu-0040")
os.environ.setdefault("JWT_SECRET", "pytest-mic-allocation-secret-key-0123456789abcdef")
os.environ.setdefault("SEED_DEMO", "false")
