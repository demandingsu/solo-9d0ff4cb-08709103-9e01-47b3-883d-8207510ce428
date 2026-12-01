"""收台签收规则测试：去重名单、到站/退赛/待核、快照、失效与重签。"""

from tests.conftest import GUN, setup_race


def _punch(client, bib, station, local_ms):
    r = client.post(
        "/punches",
        json={"bib": bib, "station": station, "local_ms": local_ms},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _dnf(client, bib, station):
    r = client.post("/admin/dnf", json={"bib": bib, "station": station})
    assert r.status_code == 201, r.text
    return r.json()


def _sign(client, station, expected=201):
    r = client.post("/handovers", json={"station": station})
    assert r.status_code == expected, r.text
    return r.json()


def _get(client, handover_id):
    r = client.get(f"/handovers/{handover_id}")
    assert r.status_code == 200, r.text
    return r.json()


def test_roster_dedup_and_arrival_snapshot(client):
    """上一站同号多刷只算一人；全员到站即签成，快照逐人可查。"""
    setup_race(client)
    # cp1 是 cp2 的上一站；BIB-1 在 cp1 刷三次、BIB-2 刷一次
    for t in (10_000, 11_000, 12_000):
        _punch(client, "BIB-1", "cp1", GUN + t)
    _punch(client, "BIB-2", "cp1", GUN + 20_000)
    # 两人在本站 cp2 均有打卡
    _punch(client, "BIB-1", "cp2", GUN + 30_000)
    _punch(client, "BIB-2", "cp2", GUN + 40_000)

    body = _sign(client, "cp2")
    assert body["status"] == "signed"
    assert body["prev_station"] == "cp1"
    assert body["roster_bibs"] == ["BIB-1", "BIB-2"]  # 去重 + 号码排序
    assert body["pending_bibs"] == []
    items = {i["bib"]: i for i in body["items"]}
    assert set(items) == {"BIB-1", "BIB-2"}
    assert all(i["outcome"] == "arrived" for i in items.values())
    assert items["BIB-1"]["arrival_punch_id"] is not None

    # 凭单号查的是签收当时的快照
    got = _get(client, body["handover_id"])
    assert got["items"] == body["items"]
    assert got["status"] == "signed"


def test_current_station_punch_first_also_arrives(client):
    """本站卡先于上一站补传收到，签收时已入库即记到站。"""
    setup_race(client)
    # 先有本站卡，上一站名单后来才补全
    _punch(client, "BIB-7", "cp2", GUN + 5_000)
    _punch(client, "BIB-7", "cp1", GUN + 4_000)

    body = _sign(client, "cp2")
    assert body["status"] == "signed"
    assert body["items"][0]["outcome"] == "arrived"


def test_dnf_registration_counts_as_cleared(client):
    """裁判登记本段退赛也算核清，无需本站打卡。"""
    setup_race(client)
    _punch(client, "BIB-3", "cp1", GUN + 10_000)
    _punch(client, "BIB-4", "cp1", GUN + 11_000)
    _punch(client, "BIB-3", "cp2", GUN + 20_000)
    reg = _dnf(client, "BIB-4", "cp2")
    assert reg["already_registered"] is False

    body = _sign(client, "cp2")
    assert body["status"] == "signed"
    outcomes = {i["bib"]: i for i in body["items"]}
    assert outcomes["BIB-3"]["outcome"] == "arrived"
    assert outcomes["BIB-4"]["outcome"] == "dnf"
    assert outcomes["BIB-4"]["dnf_registered_ms"] == reg["registered_ms"]
    assert outcomes["BIB-4"]["arrival_punch_id"] is None


def test_dnf_registration_is_idempotent(client):
    setup_race(client)
    first = _dnf(client, "BIB-9", "cp2")
    second = _dnf(client, "BIB-9", "cp2")
    assert second["already_registered"] is True
    assert second["id"] == first["id"]


def test_pending_rejected_with_bib_list_and_sheet_kept(client):
    """有人待核即退回并列出号码；退回单据留档，且不会取代任何已签成单。"""
    setup_race(client)
    # cp2 先完成一次签成
    _punch(client, "BIB-1", "cp1", GUN + 10_000)
    _punch(client, "BIB-1", "cp2", GUN + 20_000)
    cp2_sheet = _sign(client, "cp2")
    assert cp2_sheet["status"] == "signed"

    # finish 站核对：BIB-1 只到过 cp2，终点无卡也无退赛登记 -> 待核退回
    r = client.post("/handovers", json={"station": "finish"})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["pending_bibs"] == ["BIB-1"]
    rejected_id = detail["handover_id"]

    rejected = _get(client, rejected_id)
    assert rejected["status"] == "rejected"
    assert rejected["station"] == "finish"
    assert rejected["prev_station"] == "cp2"
    assert rejected["pending_bibs"] == ["BIB-1"]
    assert rejected["items"][0]["outcome"] == "pending"

    # 退回不会作废旧的签成单（不同站；同站情况下新名单本身即触发失效规则）
    assert _get(client, cp2_sheet["handover_id"])["status"] == "signed"

    # 补终点卡后重签成功；退回单仍留档可查
    _punch(client, "BIB-1", "finish", GUN + 30_000)
    re_signed = _sign(client, "finish")
    assert re_signed["status"] == "signed"
    assert _get(client, rejected_id)["status"] == "rejected"


def test_snapshot_frozen_after_later_backfill(client):
    """签成后的补传不改变单据快照；生效后入库的记录不进核对。"""
    setup_race(client)
    _punch(client, "BIB-1", "cp1", GUN + 10_000)
    _punch(client, "BIB-1", "cp2", GUN + 20_000)
    sheet = _sign(client, "cp2")
    item_before = dict(sheet["items"][0])

    # 签收之后两站照常补传：同号重复打卡（不触发失效）
    _punch(client, "BIB-1", "cp1", GUN + 10_500)
    _punch(client, "BIB-1", "cp2", GUN + 21_000)

    got = _get(client, sheet["handover_id"])
    assert got["status"] == "signed"
    assert got["items"][0] == item_before
    assert got["roster_bibs"] == ["BIB-1"]


def test_prev_backfill_new_bib_invalidates_even_if_already_arrived(client):
    """上一站补进单上没有的选手 -> 旧单立即失效，即使此人早已到本站。"""
    setup_race(client)
    # BIB-5 的本站卡在签收前就已入库，但上一站名单里没有他
    _punch(client, "BIB-5", "cp2", GUN + 9_000)
    _punch(client, "BIB-1", "cp1", GUN + 10_000)
    _punch(client, "BIB-1", "cp2", GUN + 20_000)
    sheet = _sign(client, "cp2")
    assert sheet["status"] == "signed"
    assert "BIB-5" not in sheet["roster_bibs"]

    # 上一站后来补进 BIB-5（乱序补传，local_ms 甚至更早）
    _punch(client, "BIB-5", "cp1", GUN + 8_000)

    invalidated = _get(client, sheet["handover_id"])
    assert invalidated["status"] == "invalidated"
    assert invalidated["invalidate_reason"] is not None
    assert "BIB-5" in invalidated["invalidate_reason"]
    assert invalidated["items"] == sheet["items"]  # 旧单快照仍可查

    # 志愿者按最新名单重签：BIB-5 凭早已入库的本站卡记到站
    re_signed = _sign(client, "cp2")
    assert re_signed["status"] == "signed"
    assert re_signed["roster_bibs"] == ["BIB-1", "BIB-5"]
    outcomes = {i["bib"]: i["outcome"] for i in re_signed["items"]}
    assert outcomes == {"BIB-1": "arrived", "BIB-5": "arrived"}
    # 旧单仍可查，状态保持失效
    assert _get(client, sheet["handover_id"])["status"] == "invalidated"


def test_duplicate_punches_keep_signed_valid(client):
    """名单上的号码重复打卡，原签收仍有效。"""
    setup_race(client)
    _punch(client, "BIB-1", "cp1", GUN + 10_000)
    _punch(client, "BIB-1", "cp2", GUN + 20_000)
    sheet = _sign(client, "cp2")

    _punch(client, "BIB-1", "cp1", GUN + 10_800)
    _punch(client, "BIB-1", "cp1", GUN + 10_900)
    assert _get(client, sheet["handover_id"])["status"] == "signed"


def test_new_signed_sheet_supersedes_old_one(client):
    """重签成功后旧签成单被取代为失效，最新单可凭单号查询。"""
    setup_race(client)
    _punch(client, "BIB-1", "cp1", GUN + 10_000)
    _punch(client, "BIB-1", "cp2", GUN + 20_000)
    first = _sign(client, "cp2")

    _punch(client, "BIB-1", "cp1", GUN + 11_000)  # 名单内重复打卡
    second = _sign(client, "cp2")
    assert second["status"] == "signed"
    assert _get(client, first["handover_id"])["status"] == "invalidated"
    assert _get(client, second["handover_id"])["status"] == "signed"

    listing = client.get("/handovers", params={"station": "cp2"}).json()
    assert [h["handover_id"] for h in listing] == [
        second["handover_id"],
        first["handover_id"],
    ]


def test_first_station_cannot_handover_and_unknown_station_404(client):
    setup_race(client)
    r = client.post("/handovers", json={"station": "cp1"})
    assert r.status_code == 400
    r = client.post("/handovers", json={"station": "ghost"})
    assert r.status_code == 404
    r = client.post(
        "/admin/dnf", json={"bib": "1", "station": "ghost"}
    )
    assert r.status_code == 404


def test_finish_station_uses_prev_station_roster(client):
    """末站同样可以收台，名单取自倒数第二站；末站打卡不会作废任何单。"""
    setup_race(client)
    for bib in ("BIB-1", "BIB-2"):
        _punch(client, bib, "cp2", GUN + 40_000)
        _punch(client, bib, "finish", GUN + 60_000)

    body = _sign(client, "finish")
    assert body["status"] == "signed"
    assert body["prev_station"] == "cp2"
    assert body["roster_bibs"] == ["BIB-1", "BIB-2"]

    # 末站补打卡不触发失效（没有以 finish 为上一站的站）
    _punch(client, "BIB-1", "finish", GUN + 61_000)
    assert _get(client, body["handover_id"])["status"] == "signed"


def test_setup_reset_clears_handovers(client):
    setup_race(client)
    _punch(client, "BIB-1", "cp1", GUN + 10_000)
    _punch(client, "BIB-1", "cp2", GUN + 20_000)
    _sign(client, "cp2")
    # 重新初始化赛事
    setup_race(client)
    assert client.get("/handovers").json() == []
    assert client.get("/handovers/1").status_code == 404
