# 步行赛计时 API（FastAPI + SQLite）

各计时站按 **选手号 + 本机毫秒时刻** 报打卡，服务端用本站时差把本机时刻
校正为主钟时刻，按必经站序自动重判最早完赛成绩。支持乱序补传、同站多刷、
裁判对单站时差定时更正（生效前后分别按旧时差/新时差判罚）。

## 判罚规则

- 校正时刻 `corrected_ms = local_ms + 本站生效时差 offset_ms`，全部为 Unix 毫秒整数。
- 从发令时刻起按站序（1 → N，末站即终点）各取一笔：
  - 第 1 站取校正时刻 **≥ 发令** 的最早一笔（发令前打卡弃用）；
  - 其后每站取校正时刻 **严格大于** 上一站所选时刻的最早一笔（相等不算）。
- 贪心取法使末站时刻最小，即返回 **最早完赛用时** = 末站校正时刻 − 发令时刻。
- 任一站凑不齐 → `dnf`，并列出缺失站；同时返回该选手全部原始打卡数。
- 原始打卡只追加、永不修改，同站多刷全部保留，重判时随时可重新选用。

## 时差更正语义

- 每站时差保留完整版本历史：`POST /admin/stations/{name}/offset` 追加新版本
  （`effective_from_ms` 缺省为当前时刻，也可指定未来时刻）。
- 查询时刻 `at_ms` 下，生效的是 `effective_from_ms <= at_ms` 的最新版本。
- **生效前**：照常收打卡，成绩按旧时差计算；**生效后**：以新时差对全部历史
  打卡（含待生效期间收下的）重判。
- 所有查询端点支持 `?at_ms=` 模拟任意时刻，便于裁判复核与演示。

## 收台签收语义（相邻两站人员交接）

本站志愿者在收台时发起签收（`POST /handovers`），系统按站序取本站的前一站
作为"上一站"核对两站之间的人员交接：

1. **交接名单**：取上一站在签收生效时刻 `effective_ms` 之前已入库的打卡，按
   选手号去重（同号多刷只算一人）。
2. **逐人核对**（只认生效时刻前已入库的记录，`received_ms < effective_ms`）：
   - 本站已有打卡 → `arrived` 到站；**本站卡先于上一站补传到达也算到站**，
     只看签收时是否已入库，不看两站打卡先后；
   - 否则裁判登记过本段退赛（`POST /admin/dnf`，同站同号重复登记幂等）→ `dnf`；
   - 两者皆无 → `pending` 待核。
3. **退回**：只要有待核号码，签收返回 HTTP 409 并列出号码；退回单据仍落库
   留档（`status=rejected`），不影响此前已签成的单据。
4. **签成与快照**：全员核清即签成（`status=signed`），每人的到站/退赛结果
   作为快照存盘；之后凭单号 `GET /handovers/{id}` 查到的永远是签收当时的情况，
   后续补传不改变旧单内容。
5. **旧单失效**：签收后上一站若补进一名**不在该单名单上**的选手，最新签成单
   立即失效（`status=invalidated`，记录失效原因与时刻）——**即使此人早已在本站
   打卡到站**；判定依据是补传的入库时机，乱序补传同样算"后来补进"。
6. **重复打卡不失效**：名单上已有的号码在上一站再刷，原签收保持有效。
7. **签收期间照常补传**：两站打卡接口不设任何阻断；生效时刻之后入库的记录不
   参与本单核对，只可能触发第 5 条的失效。
8. **重签**：旧单（含退回单、失效单）始终可查；志愿者通过 `GET /handovers`
   拿到最新名单后重新发起签收，新单签成时自动取代旧签成单。

## 接口一览（Swagger 演示在 `/docs`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/admin/setup` | 初始化赛事：发令时刻 + 必经站序（末站为终点），重置旧数据 |
| POST | `/admin/stations/{station}/offset` | 裁判更正一站时差，可定时生效 |
| POST | `/admin/dnf` | 裁判登记选手在本段（前往指定站）退赛，重复登记幂等 |
| GET | `/race` | 赛事信息、站序、各站当前时差与版本历史 |
| POST | `/punches` | 上报单笔打卡（乱序补传、同站多刷均可） |
| POST | `/punches/batch` | 批量补传打卡 |
| POST | `/handovers` | 本站发起收台签收；有人待核返回 409 并列出号码 |
| GET | `/handovers` | 签收单一览（可按 `?station=` 过滤，单号倒序） |
| GET | `/handovers/{id}` | 凭单号查签收当时每人的到站/退赛快照（旧单亦可查） |
| GET | `/results/{bib}` | 单选手成绩：最早完赛用时 + 所用打卡 / DNF |
| GET | `/results` | 全部有打卡选手的成绩一览 |
| GET | `/punches/{bib}` | 选手全部原始打卡及当前校正时刻（审计） |
| GET | `/health` | 健康检查 |

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs  交互演示
```

SQLite 数据库存放在命名卷 `timing-data` 挂载的 `/data/timing.db`，
容器重启数据不丢；已开启 WAL、外键与 busy_timeout。

## 本地直接运行（无 Docker 时）

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
TIMING_DB_PATH=./data/timing.db uvicorn app.main:app --reload --port 8000
```

## 测试与端到端实测

```bash
pytest -q                      # 22 个规则测试（独立临时库）
python scripts/e2e_demo.py     # 对 :8000 运行中的服务做计时判罚场景实测
python scripts/e2e_handover.py # 对 :8000 运行中的服务做收台签收全流程实测
```

`scripts/e2e_demo.py` 演练：乱序补传 → 同站多刷取最早链 → 未来生效的时差更正
→ 生效前旧时差查成绩 → 待生效期间继续收打卡 → 生效后新时差重判 → DNF → 原始审计。

`scripts/e2e_handover.py` 演练：上一站去重名单 → 本站卡先报也算到站 → 退赛登记
核清 → 待核退回列号 → 签收快照冻结 → 名单内重复打卡不影响签收 → 上一站补进
名单外新号致旧单立即失效 → 旧单可查并按最新名单重签 → 末站收台。

## 目录结构

```
app/            FastAPI 应用（db 持久层 / services 判罚引擎 / handovers 收台 / main 路由 / schemas）
tests/          pytest 规则测试（计时判罚 + 收台签收）
scripts/        端到端实测脚本（仅标准库）
Dockerfile, docker-compose.yml, requirements.txt
```
