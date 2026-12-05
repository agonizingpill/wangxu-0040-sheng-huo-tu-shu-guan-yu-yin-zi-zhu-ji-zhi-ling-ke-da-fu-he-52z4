"""分麦子系统的请求模型与标识约束（与既有 trial/command 正则风格一致）。"""
from datetime import datetime

from pydantic import BaseModel, Field

from domain.commands import INTENT, LOCALE

SESSION_CODE = r"^[A-Z0-9-]{3,28}$"
READER_CODE = r"^[A-Z0-9-]{3,28}$"
RECORD_REF = r"^[A-Z0-9-]{3,28}$"
MIC_TYPE = r"^(directional|original)$"


class SessionIn(BaseModel):
    code: str = Field(pattern=SESSION_CODE)
    kiosk: str | None = Field(default=None, pattern=r"^[A-Z0-9-]{3,26}$")
    title: str | None = Field(default=None, max_length=120)
    cutoff_at: datetime | None = None


class CandidateIn(BaseModel):
    reader: str = Field(pattern=READER_CODE)
    label: str | None = Field(default=None, max_length=60)
    intent: str = Field(pattern=INTENT)
    locale: str = Field(pattern=LOCALE)
    words_per_min: float | None = Field(default=None, ge=60, le=260, allow_inf_nan=False)
    noise_db: float | None = Field(default=None, ge=15, le=80, allow_inf_nan=False)
    onset_ms: float | None = Field(default=None, ge=0, le=1500, allow_inf_nan=False)
    repeat_prompt: bool | None = None


class CandidateBatch(BaseModel):
    candidates: list[CandidateIn] = Field(min_length=1, max_length=50)


class MicRecordIn(BaseModel):
    ref: str = Field(pattern=RECORD_REF)
    reader: str = Field(pattern=READER_CODE)
    intent: str = Field(pattern=INTENT)
    locale: str = Field(pattern=LOCALE)
    mic_type: str = Field(pattern=MIC_TYPE)
    assigned_mic: str | None = Field(default=None, pattern=MIC_TYPE)
    responded: bool
    understood: bool | None = None
    words_per_min: float | None = Field(default=None, ge=60, le=260, allow_inf_nan=False)
    noise_db: float | None = Field(default=None, ge=15, le=80, allow_inf_nan=False)
    onset_ms: float | None = Field(default=None, ge=0, le=1500, allow_inf_nan=False)
    repeat_prompt: bool | None = None
    # 允许补录时显式指定到达时间，用于晚到归场与 late 标记；缺省取数据库 now()。
    arrived_at: datetime | None = None
    event_at: datetime | None = None


class RecoverBatchIn(BaseModel):
    refs: list[str] | None = Field(default=None, max_length=200)
