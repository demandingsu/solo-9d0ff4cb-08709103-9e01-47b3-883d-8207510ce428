"""收台签收端到端实测：对运行中的 API 演练相邻两站人员交接全流程。

用法：先启动服务（uvicorn app.main:app --port 8000），再运行
    python scripts/e2e_handover.py
脚本只依赖标准库，打印每一步请求与关键响应。

覆盖场景
--------
- 上一站同号多刷按选手号去重；
- 本站卡先于上一站补传收到，签收时已入库即记到站；
- 裁判登记本段退赛也算核清；有人待核退回并列出号码；
- 签收期间两站照常补传，核对只认生效前已入库记录（快照冻结）；
- 签收后上一站补进单上没有的选手 -> 旧单立即失效（即使此人早已到站）；
- 名单内号码重复打卡，原签收仍有效；旧单仍可查，按最新名单重签。
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8000"
GUN = 1_700_000_000_000
START = time.time()


def call(method: str, path: str, payload: dict | None = None, params: dict | None = None):
    url = BASE + path
    if params:
        url += "?" + "&".join(f"{k}={v}" for k, v in params.items())
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def show(title: str, status: int, body) -> None:
    print(f"\n=== {title} -> HTTP {status}")
    print(json.dumps(body, ensure_ascii=False, indent=2))


def punch(bib: str, station: str, delta: int) -> None:
    st, body = call(
        "POST",
        "/punches",
        {"bib": bib, "station": station, "local_ms": GUN + delta},
    )
    assert st == 201, body


def outcomes(sheet: dict) -> dict:
    return {i["bib"]: i["outcome"] for i in sheet["items"]}


def main() -> int:
    status, body = call("GET", "/health")
    if status != 200:
        print("服务未就绪，请先在 8000 端口启动 API", file=sys.stderr)
        return 1
    print("健康检查:", body)

    # 1. 初始化赛事：cp1 -> cp2 -> finish
    status, body = call(
        "POST",
        "/admin/setup",
        {
            "gun_ms": GUN,
            "stations": [
                {"name": "cp1", "initial_offset_ms": 0},
                {"name": "cp2", "initial_offset_ms": 0},
                {"name": "finish", "initial_offset_ms": 0},
            ],
        },
    )
    assert status == 200, body
    print("\n1. 赛事初始化完成（cp1 -> cp2 -> finish）")

    # 2. 本站先报：BIB-3 先在 cp2 打卡，上一站 cp1 还没他的记录
    punch("BIB-3", "cp2", 25_000)
    print("2. 本站先报：BIB-3 的 cp2 卡先入库（cp1 尚无其打卡）")

    # 3. 上一站 cp1 报打卡：BIB-1 多刷三次（去重算 1 人）、BIB-2、BIB-3
    for delta in (10_000, 11_000, 12_000):
        punch("BIB-1", "cp1", delta)
    punch("BIB-2", "cp1", 20_000)
    punch("BIB-3", "cp1", 22_000)  # 乱序补传，local 时刻早于本站卡
    print("3. cp1 补传：BIB-1 三刷、BIB-2 一刷、BIB-3 一刷（名单应去重为 3 人）")

    # 4. 本站到站：BIB-1 有 cp2 卡；BIB-2 无卡也无退赛登记 -> 待核
    punch("BIB-1", "cp2", 30_000)

    # 5. 第一次签收：BIB-2 待核，退回并列出号码
    status, body = call("POST", "/handovers", {"station": "cp2"})
    show("5. 首次签收（期望 409 退回，待核 BIB-2）", status, body)
    assert status == 409
    assert body["detail"]["pending_bibs"] == ["BIB-2"]
    rejected_id = body["detail"]["handover_id"]

    # 6. 裁判登记 BIB-2 在本段退赛
    status, body = call(
        "POST",
        "/admin/dnf",
        {"station": "cp2", "bib": "BIB-2", "note": "途中崴脚，随收容车离开"},
    )
    show("6. 裁判登记 BIB-2 本段退赛", status, body)
    assert status == 201 and body["already_registered"] is False
    # 幂等：重复登记不产生新记录
    status, again = call("POST", "/admin/dnf", {"station": "cp2", "bib": "BIB-2"})
    assert status == 201 and again["already_registered"] is True and again["id"] == body["id"]

    # 7. 重新签收：到站 / 退赛 / 本站先报全部核清，签成
    status, sheet = call("POST", "/handovers", {"station": "cp2"})
    show("7. 重新签收（期望 signed：BIB-1/3 到站、BIB-2 退赛）", status, sheet)
    assert status == 201
    assert sheet["status"] == "signed"
    assert sheet["roster_bibs"] == ["BIB-1", "BIB-2", "BIB-3"]
    assert outcomes(sheet) == {
        "BIB-1": "arrived",
        "BIB-2": "dnf",
        "BIB-3": "arrived",  # 本站卡先收到也算到站
    }
    signed_id = sheet["handover_id"]
    assert sheet["items"][0]["arrival_punch_id"] is not None

    # 8. 凭单号查询签收当时快照
    status, got = call("GET", f"/handovers/{signed_id}")
    show(f"8. 凭单号 #{signed_id} 查询快照", status, got)
    assert status == 200 and got["items"] == sheet["items"]

    # 9. 签收期间两站照常补传：名单内号码重复打卡，原签收仍有效；快照不变
    punch("BIB-1", "cp1", 13_000)
    punch("BIB-1", "cp2", 31_000)
    status, got = call("GET", f"/handovers/{signed_id}")
    show("9. 名单内重复打卡后查旧单（期望仍 signed、快照不变）", status, got)
    assert got["status"] == "signed"
    assert got["items"] == sheet["items"]

    # 10. 签收后上一站补进单上没有的 BIB-4；其 cp2 卡其实早已入库
    punch("BIB-4", "cp2", 8_000)  # 先补本站卡
    punch("BIB-4", "cp1", 7_000)  # 上一站补进新号 -> 旧单立即失效
    status, got = call("GET", f"/handovers/{signed_id}")
    show("10. cp1 补进名单外 BIB-4 后查旧单（期望 invalidated）", status, got)
    assert got["status"] == "invalidated"
    assert "BIB-4" in got["invalidate_reason"]
    assert got["items"] == sheet["items"]  # 旧单快照仍完整可查

    # 11. 志愿者按最新名单重签：BIB-4 凭早已到站的 cp2 卡记到站
    status, re_signed = call("POST", "/handovers", {"station": "cp2"})
    show("11. 按最新名单重签（期望 4 人全部核清）", status, re_signed)
    assert status == 201
    assert re_signed["status"] == "signed"
    assert re_signed["roster_bibs"] == ["BIB-1", "BIB-2", "BIB-3", "BIB-4"]
    assert outcomes(re_signed)["BIB-4"] == "arrived"

    # 12. 旧单仍可查；签收单一览按单号倒序
    status, old = call("GET", f"/handovers/{signed_id}")
    assert old["status"] == "invalidated"
    status, listing = call("GET", "/handovers", params={"station": "cp2"})
    show("12. cp2 签收单一览（倒序，含退回/失效/签成）", status, listing)
    assert status == 200
    ids = [h["handover_id"] for h in listing]
    assert ids == sorted(ids, reverse=True)
    assert {h["status"] for h in listing} == {"rejected", "invalidated", "signed"}
    assert rejected_id in ids

    # 13. 边界：第 1 站无上一站拒绝；未知站 404；末站可收台
    status, body = call("POST", "/handovers", {"station": "cp1"})
    show("13a. 第 1 站发起签收（期望 400）", status, body)
    assert status == 400
    status, body = call("POST", "/handovers", {"station": "ghost"})
    assert status == 404
    punch("BIB-1", "finish", 60_000)
    punch("BIB-3", "finish", 60_000)
    punch("BIB-4", "finish", 60_000)
    # BIB-2 在 cp1->cp2 段退赛、从未在 cp2 打卡，故不在 finish 的交接名单上
    status, finish_sheet = call("POST", "/handovers", {"station": "finish"})
    show("13b. 末站 finish 收台（期望 signed，名单取自 cp2，不含已退赛的 BIB-2）", status, finish_sheet)
    assert status == 201
    assert finish_sheet["prev_station"] == "cp2"
    assert finish_sheet["roster_bibs"] == ["BIB-1", "BIB-3", "BIB-4"]
    assert outcomes(finish_sheet) == {
        "BIB-1": "arrived",
        "BIB-3": "arrived",
        "BIB-4": "arrived",
    }

    print("\n全部断言通过 ✔  耗时约 {:.1f}s".format(time.time() - START))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
