"""SQLite 持久层：发令时刻、站序、各站时差（含更正历史）与原始打卡。

时间约定
--------
所有时刻均为 **Unix 毫秒整数**。各站打卡上报的是该站本机毫秒时刻
``local_ms``，本站时差 ``offset_ms`` 与本机时刻相加即为主钟校正时刻::

    corrected_ms = local_ms + offset_ms

时差更正在 ``effective_from_ms`` 之前不生效：该时刻之前一律按旧时差计算；
生效之后以新时差重判，期间收到的打卡同样按新时差计算。
"""

from __future__ import annotations

import os

from sqlalchemy import (
    BigInteger,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

DB_PATH = os.environ.get("TIMING_DB_PATH", "/data/timing.db")
CONNECT_ARGS = {"check_same_thread": False}


class Base(DeclarativeBase):
    pass


class RaceConfig(Base):
    """单行表：发令时刻（主钟毫秒）。未初始化时表为空。"""

    __tablename__ = "race_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    gun_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)


class Station(Base):
    """必经站。``seq`` 从 1 开始且连续，最大 seq 的站即终点。"""

    __tablename__ = "stations"
    __table_args__ = (UniqueConstraint("seq", name="uq_stations_seq"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)

    offsets: Mapped[list["StationOffset"]] = relationship(
        back_populates="station",
        cascade="all, delete-orphan",
        order_by="StationOffset.effective_from_ms",
    )


class StationOffset(Base):
    """站时差的版本历史。

    建站时写入一条生效时刻为 0 的初始时差；裁判更正时追加新版本。
    任一时刻 ``at_ms`` 生效的是 ``effective_from_ms <= at_ms`` 中的最新一条。
    """

    __tablename__ = "station_offsets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    station_id: Mapped[int] = mapped_column(
        ForeignKey("stations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    offset_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    effective_from_ms: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    station: Mapped[Station] = relationship(back_populates="offsets")


class Punch(Base):
    """原始打卡。只追加、永不修改；同站多刷与乱序补传都各存一笔。"""

    __tablename__ = "punches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bib: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    station_id: Mapped[int] = mapped_column(
        ForeignKey("stations.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    # 选手/站点本机毫秒时刻（未校正）
    local_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 服务端收到打卡的主钟毫秒，用于审计与演示
    received_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)


class DnfRegistration(Base):
    """裁判登记：某选手在本段（上一站 -> 本站）退赛。

    同一 (选手, 本站) 只保留一条，重复登记幂等。签收时作为该选手已核清
    的依据之一（退赛），与"本站有打卡"（到站）二选一。
    """

    __tablename__ = "dnf_registrations"
    __table_args__ = (
        UniqueConstraint("bib", "station_id", name="uq_dnf_bib_station"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bib: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    # 退赛发生在前往该站的本段，由该站在收台时核对
    station_id: Mapped[int] = mapped_column(
        ForeignKey("stations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    registered_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class Handover(Base):
    """收台签收单：本站志愿者按上一站名单核对相邻两站人员交接。

    ``status``:
      - ``signed``  签成生效；
      - ``rejected`` 有人待核被退回，单据留档并列出待核号码；
      - ``invalidated`` 上一站后来补进名单外的选手，旧单立即失效（旧单仍可查）。
    每个本站始终只有最新一张 signed 单；新单签成或上一站补人都会改变状态。
    """

    __tablename__ = "handovers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    station_id: Mapped[int] = mapped_column(
        ForeignKey("stations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    prev_station_id: Mapped[int] = mapped_column(
        ForeignKey("stations.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    # 生效时刻：只核对该时刻之前已入库的打卡（同毫秒不计，边界可复现）
    effective_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 签收时上一站按选手号去重后的名单
    roster_bibs: Mapped[str] = mapped_column(Text, nullable=False)
    pending_bibs: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    invalidated_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    invalidate_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    items: Mapped[list["HandoverItem"]] = relationship(
        back_populates="handover",
        cascade="all, delete-orphan",
        order_by="HandoverItem.id",
    )


class HandoverItem(Base):
    """签收单中每名选手在签收时刻的核对结果快照（到站 / 退赛 / 待核）。"""

    __tablename__ = "handover_items"
    __table_args__ = (
        UniqueConstraint("handover_id", "bib", name="uq_handover_item_bib"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    handover_id: Mapped[int] = mapped_column(
        ForeignKey("handovers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    bib: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    # arrived / dnf / pending
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    # arrived 时所依据的本站打卡（签收时本站最早入库的一笔）
    arrival_punch_id: Mapped[int | None] = mapped_column(
        ForeignKey("punches.id", ondelete="SET NULL"), nullable=True
    )
    arrival_received_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    dnf_registered_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    handover: Mapped[Handover] = relationship(back_populates="items")


def make_engine(db_path: str | None = None):
    url = f"sqlite:///{db_path or DB_PATH}"
    engine = create_engine(url, connect_args=CONNECT_ARGS, future=True)

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record):  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

    return engine


engine = make_engine()
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, future=True)


def init_db() -> None:
    Base.metadata.create_all(engine)
