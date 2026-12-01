"""请求 / 响应模型。所有时间字段均为 Unix 毫秒整数。"""

from __future__ import annotations

from pydantic import BaseModel, Field


class StationSetup(BaseModel):
    name: str = Field(..., min_length=1, max_length=64, examples=["cp1"])
    initial_offset_ms: int = Field(0, description="建站初始时差（本机 -> 主钟）")


class SetupRequest(BaseModel):
    """初始化赛事：清空旧数据，写入发令时刻与必经站序。"""

    gun_ms: int = Field(..., description="发令时刻，主钟 Unix 毫秒")
    stations: list[StationSetup] = Field(
        ..., min_length=1, description="按必经顺序给出，末站即终点"
    )


class PunchRequest(BaseModel):
    bib: str = Field(..., min_length=1, max_length=32)
    station: str = Field(..., min_length=1, max_length=64, description="站名")
    local_ms: int = Field(..., description="该站本机打卡毫秒时刻")


class PunchBatchRequest(BaseModel):
    punches: list[PunchRequest] = Field(..., min_length=1)


class PunchRecord(BaseModel):
    punch_id: int
    station: str
    seq: int
    local_ms: int
    offset_ms: int
    corrected_ms: int
    received_ms: int


class StoredPunch(BaseModel):
    punch_id: int
    bib: str
    station: str
    local_ms: int
    received_ms: int


class CorrectOffsetRequest(BaseModel):
    station: str = Field(..., min_length=1, max_length=64)
    new_offset_ms: int = Field(..., description="更正后的时差（本机 -> 主钟）")
    effective_from_ms: int | None = Field(
        None,
        description="生效的主钟毫秒时刻；缺省为服务端当前时刻。"
        "可指定未来时刻，生效前成绩仍按旧时差计算。",
    )


class OffsetVersion(BaseModel):
    offset_ms: int
    effective_from_ms: int


class StationInfo(BaseModel):
    seq: int
    name: str
    active_offset_ms: int
    offset_versions: list[OffsetVersion]


class RaceInfo(BaseModel):
    initialized: bool
    gun_ms: int | None = None
    stations: list[StationInfo] = Field(default_factory=list)
    as_of_ms: int


class UsedPunch(BaseModel):
    seq: int
    station: str
    punch_id: int
    local_ms: int
    offset_ms: int
    corrected_ms: int


class ResultResponse(BaseModel):
    bib: str
    status: str = Field(..., description="finished 或 dnf")
    as_of_ms: int
    gun_ms: int | None = None
    elapsed_ms: int | None = Field(None, description="最早完赛用时（末站校正时刻 - 发令）")
    used_punches: list[UsedPunch] = Field(default_factory=list)
    missing_stations: list[str] = Field(
        default_factory=list, description="DNF 时无法凑齐的站（按站序）"
    )
    stored_punches: int = Field(0, description="该选手名下原始打卡总数")


class RawPunchesResponse(BaseModel):
    bib: str
    as_of_ms: int
    punches: list[PunchRecord] = Field(default_factory=list)


class BatchAccepted(BaseModel):
    accepted: int
    punches: list[StoredPunch]


# ---------------------------------------------------------------------------
# 收台签收（相邻两站人员交接）
# ---------------------------------------------------------------------------


class DnfRequest(BaseModel):
    station: str = Field(..., min_length=1, max_length=64, description="本站站名（退赛发生在前往本站的本段）")
    bib: str = Field(..., min_length=1, max_length=32)
    note: str | None = Field(None, max_length=500)


class DnfResponse(BaseModel):
    id: int
    station: str
    bib: str
    registered_ms: int
    note: str | None = None
    already_registered: bool = Field(
        False, description="True 表示此前已登记过，本次为幂等重复提交"
    )


class HandoverRequest(BaseModel):
    station: str = Field(..., min_length=1, max_length=64, description="本站站名")


class HandoverItemResponse(BaseModel):
    bib: str
    outcome: str = Field(..., description="arrived 到站 / dnf 本段退赛 / pending 待核")
    arrival_punch_id: int | None = None
    arrival_received_ms: int | None = None
    dnf_registered_ms: int | None = None


class HandoverResponse(BaseModel):
    handover_id: int
    station: str
    prev_station: str
    status: str = Field(..., description="signed / rejected / invalidated")
    effective_ms: int
    created_ms: int
    roster_bibs: list[str] = Field(default_factory=list, description="签收时上一站去重名单")
    pending_bibs: list[str] = Field(default_factory=list)
    invalidated_ms: int | None = None
    invalidate_reason: str | None = None
    items: list[HandoverItemResponse] = Field(default_factory=list)
