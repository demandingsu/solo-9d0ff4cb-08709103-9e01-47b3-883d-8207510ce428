"""收台签收核心逻辑：相邻两站人员交接核对。

业务语义
--------
1. 本站志愿者发起签收时，系统取 **上一站**（站序中本站的前一站）在签收
   生效时刻之前已入库的打卡，按选手号去重得到交接名单。同号多次打卡只算
   一人（"上一站的打卡按选手号去重"）。
2. 名单上每人按生效时刻前已入库的记录核对：
   - 本站已有打卡 -> ``arrived`` 到站（本站卡先于上一站补传到达也算，
     只看签收时是否已入库，不看两站打卡谁先到）；
   - 否则裁判登记过本段退赛 -> ``dnf``；
   - 两者皆无 -> ``pending`` 待核。
3. 只要有待核号码，签收被退回（HTTP 409）并返回待核号码列表；退回单据
   仍落库留档（status=rejected），此前已签成的旧单不受影响。
4. 全部核清则签成（status=signed），逐人结果作为快照存盘，之后凭单号
   查到的永远是签收当时的到站 / 退赛情况。
5. 签收后上一站若补进一名 **不在该单名单上** 的选手（即使此人早已在本站
   打卡到站），最新签成单立即失效（status=invalidated）；名单上的号码
   重复打卡不影响原签收。旧单始终可查，志愿者按最新名单重签。
6. 签收期间两站照常补传：核对只认生效时刻（``effective_ms``）之前已入库
   的记录（``received_ms < effective_ms``，同毫秒不计，保证边界可复现），
   生效之后到达的打卡不影响本单，只可能触发第 5 条的失效逻辑。
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import db, schemas
from .services import now_ms, stations_ordered

# 名单在 Text 字段中的分隔符；选手号自身不允许换行（bib 最长 32）
_SEP = "\n"


def encode_bibs(bibs: list[str]) -> str:
    return _SEP.join(bibs)


def decode_bibs(text: str | None) -> list[str]:
    if not text:
        return []
    return text.split(_SEP)


def station_pair(session: Session, station_name: str) -> tuple[db.Station, db.Station]:
    """返回 (上一站, 本站)；本站是第 1 站时抛 ValueError。未知站抛 LookupError。"""
    stations = list(stations_ordered(session))
    by_name = {s.name: s for s in stations}
    station = by_name.get(station_name)
    if station is None:
        raise LookupError(station_name)
    idx = stations.index(station)
    if idx == 0:
        raise ValueError(f"站 {station_name} 是第 1 站，没有上一站可交接")
    return stations[idx - 1], station


def roster_bibs(
    session: Session, prev_station_id: int, effective_ms: int
) -> list[str]:
    """上一站在生效时刻前已入库打卡的去重选手号（按号码排序，结果确定）。"""
    rows = session.scalars(
        select(db.Punch.bib)
        .where(
            db.Punch.station_id == prev_station_id,
            db.Punch.received_ms < effective_ms,
        )
        .distinct()
    ).all()
    return sorted(rows)


def _arrival(
    session: Session, station_id: int, bib: str, effective_ms: int
) -> db.Punch | None:
    """本站在生效前已入库的最早一笔打卡（按入库顺序）。"""
    return session.scalar(
        select(db.Punch)
        .where(
            db.Punch.station_id == station_id,
            db.Punch.bib == bib,
            db.Punch.received_ms < effective_ms,
        )
        .order_by(db.Punch.received_ms, db.Punch.id)
        .limit(1)
    )


def _dnf(
    session: Session, station_id: int, bib: str, effective_ms: int
) -> db.DnfRegistration | None:
    """生效前已入库的本段退赛登记。"""
    return session.scalar(
        select(db.DnfRegistration)
        .where(
            db.DnfRegistration.station_id == station_id,
            db.DnfRegistration.bib == bib,
            db.DnfRegistration.registered_ms < effective_ms,
        )
        .limit(1)
    )


def latest_signed(session: Session, station_id: int) -> db.Handover | None:
    return session.scalar(
        select(db.Handover)
        .where(
            db.Handover.station_id == station_id,
            db.Handover.status == "signed",
        )
        .order_by(db.Handover.id.desc())
        .limit(1)
    )


def create_handover(session: Session, station_name: str) -> db.Handover:
    """发起一次签收核对并落库；返回单据（signed 或 rejected）。"""
    prev, station = station_pair(session, station_name)
    effective = now_ms()
    bibs = roster_bibs(session, prev.id, effective)

    handover = db.Handover(
        station_id=station.id,
        prev_station_id=prev.id,
        status="pending",
        effective_ms=effective,
        roster_bibs=encode_bibs(bibs),
        created_ms=effective,
    )
    session.add(handover)
    session.flush()

    pending: list[str] = []
    for bib in bibs:
        arrival = _arrival(session, station.id, bib, effective)
        dnf = None if arrival is not None else _dnf(session, station.id, bib, effective)
        if arrival is not None:
            outcome = "arrived"
        elif dnf is not None:
            outcome = "dnf"
        else:
            outcome = "pending"
            pending.append(bib)
        session.add(
            db.HandoverItem(
                handover_id=handover.id,
                bib=bib,
                outcome=outcome,
                arrival_punch_id=arrival.id if arrival else None,
                arrival_received_ms=arrival.received_ms if arrival else None,
                dnf_registered_ms=dnf.registered_ms if dnf else None,
            )
        )

    if pending:
        handover.status = "rejected"
        handover.pending_bibs = encode_bibs(pending)
        # 退回不影响此前已签成的旧单
    else:
        # 新单此时仍是 pending，查出来的最新签成单必然是旧单
        previous = latest_signed(session, station.id)
        handover.status = "signed"
        if previous is not None:
            previous.status = "invalidated"
            previous.invalidated_ms = effective
            previous.invalidate_reason = f"被更新的签收单 #{handover.id} 取代"

    session.flush()
    return handover


def invalidate_after_punch(session: Session, punch: db.Punch) -> db.Handover | None:
    """新打卡入库后调用：若它是某站"上一站补进的名单外选手"，作废该站最新签成单。

    返回被作废的单据（无则 None）。只按入库时机判定，因此乱序补传的旧打卡
    同样视为"后来补进"；名单内号码的重复打卡直接跳过，原签收保持有效。
    """
    stations = list(stations_ordered(session))
    idx = next((i for i, s in enumerate(stations) if s.id == punch.station_id), -1)
    if idx < 0 or idx + 1 >= len(stations):
        return None  # 末站（无人以它为上一站）或未知站，无单可失效
    next_station = stations[idx + 1]

    handover = latest_signed(session, next_station.id)
    if handover is None or handover.prev_station_id != punch.station_id:
        return None
    if punch.bib in decode_bibs(handover.roster_bibs):
        return None  # 名单上的号码重复打卡，原签收仍有效

    handover.status = "invalidated"
    handover.invalidated_ms = punch.received_ms
    handover.invalidate_reason = (
        f"上一站补进名单外选手 {punch.bib}（打卡 #{punch.id}），旧单立即失效"
    )
    session.flush()
    return handover


def get_handover(session: Session, handover_id: int) -> db.Handover | None:
    return session.get(db.Handover, handover_id)


def list_handovers(session: Session, station_name: str | None) -> list[db.Handover]:
    stmt = select(db.Handover).order_by(db.Handover.id.desc())
    if station_name is not None:
        stations = list(stations_ordered(session))
        station = next((s for s in stations if s.name == station_name), None)
        if station is None:
            raise LookupError(station_name)
        stmt = stmt.where(db.Handover.station_id == station.id)
    return list(session.scalars(stmt).all())


def handover_to_schema(
    session: Session, handover: db.Handover
) -> schemas.HandoverResponse:
    stations = {s.id: s.name for s in stations_ordered(session)}
    return schemas.HandoverResponse(
        handover_id=handover.id,
        station=stations.get(handover.station_id, str(handover.station_id)),
        prev_station=stations.get(
            handover.prev_station_id, str(handover.prev_station_id)
        ),
        status=handover.status,
        effective_ms=handover.effective_ms,
        created_ms=handover.created_ms,
        roster_bibs=decode_bibs(handover.roster_bibs),
        pending_bibs=decode_bibs(handover.pending_bibs),
        invalidated_ms=handover.invalidated_ms,
        invalidate_reason=handover.invalidate_reason,
        items=[
            schemas.HandoverItemResponse(
                bib=item.bib,
                outcome=item.outcome,
                arrival_punch_id=item.arrival_punch_id,
                arrival_received_ms=item.arrival_received_ms,
                dnf_registered_ms=item.dnf_registered_ms,
            )
            for item in handover.items
        ],
    )
