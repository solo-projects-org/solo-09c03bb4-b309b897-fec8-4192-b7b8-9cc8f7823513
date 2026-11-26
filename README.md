# 港区水深基准改正表（Flask + SQLite）

海图组用：录入联测单后自动核算每个零点相对港区基准（D0，改正量固定为 0）
的水深基准改正范围，要求改正表在**日后作废任意一张联测单后仍然成立**。

## 核算口径

每张联测单填：编号、零点 A、零点 B、闭区间 `[lo, hi]`（整数毫米），含义

```
lo ≤ h_B − h_A ≤ hi
```

其中 `h_X` 为零点 X 相对港区基准 D0 的改正量（`h_D0 = 0`）。单据建模为
差分约束有向图（A→B 权 hi，B→A 权 −lo）：

- **矛盾检测**：超源 Bellman-Ford 找负环，负环即高差互相矛盾的冲突闭环，
  页面/接口列出闭环涉及的零点、单据编号与闭环推出的严格上界（负值）。
- **现行改正范围**：D0 正向最短路给上界、反向图最短路给下界。
- **稳健改正范围**（核心需求）：覆盖"撤掉任一张联测单后所有可能改正量"
  的最窄闭区间，即对所有撤单情形取 `min 下界 / max 上界`；撤单后与基准
  断开则该方向无界。
- **合图判定**：只有稳健范围有界且跨度 ≤ 20 mm（`SPAN_LIMIT` 可调）才可
  合图。原本未连到基准的标 **待联测**；其余不达标时指出：
  - 撤哪张单会断开基准（无向图 Tarjan 桥，平行复测单按编号分别计、互不为桥）；
  - 分别撤哪张单得到最小下界 / 最大上界。
- **避免逐单重算全港**：只对紧弧（出现在某条最短路上的弧）所属单据做撤单
  SPFA；桥单据的影响由一次 Tarjan 直接给出。`tests/test_engine.py` 用暴力
  逐单撤除法对拍 60 个随机图，结果与优化实现逐项一致。

## 并行撤单复算（K 路）

单据多时，改正表要等每一项撤单复算依次做完。现在每一项撤单复算可派发到
独立进程、用多个 CPU 核并行完成：

- **并行度 K** 由 `DATUM_PARALLELISM` 配置（构造函数参数 `parallelism` 亦可），
  `K=1` 时完全串行、不建进程池。默认 1。
- **窗口限制**：一次核算中，已派发但尚未归并的复算项最多 **K** 个；完成一项
  归并一项后再续派，内存与在途结果均有上界。
- **确定性归并**：每个复算项只产出"撤掉该单后各点的可行界"，彼此独立。
  **任一项算完即归并**，归并规则与"按单据编号升序串行"逐字段等价、且与
  完成次序无关：稳健区间取 min/max；**并列极值取编号最小者**（等价于串行
  升序时"先到者胜"）；撤单断开的单号最终按编号排序。因此无论哪个核先算完，
  改正区间、合图判定、极值单号都与原串行结果一致（`tests/test_engine.py` 用
  延迟注入制造乱序完成，K=2/3/4/7 与串行逐字段对拍；并列极值另有专项）。
- **整批生效**：所有复算项成功、且新单集无矛盾后，联测单与改正表快照在
  **同一个 SQLite 事务**里一起提交；任何一项失败都不会出现"新单据已生效、
  改正表还是旧的"的中间态。
- **失败即停**：任一复算项异常（含子进程崩溃 / 池故障）即停止派发本次剩余项、
  等待在途项收尾后抛 `ParallelComputeError`；存储层回滚，**现行单据与改正表
  原样保留**，接口返回 500。下一笔合法提交仍按 K 并行核算（进程池按请求新建，
  不残留损坏状态）。
- 快照中记录本次核算的 `parallelism`（K）、`recompute_jobs`（复算项数）、
  `max_pending`（峰值在途项）、`workers_used`（实际参与进程数），页面与
  `/api/table` 均可查看，便于核对实际并行情况。

## 数据与事务

- SQLite（WAL 模式），单据表 `sheets` + 改正表 JSON 快照 `snapshots`。
- 补单/换报在**单个事务**内完成：写新单据 → 核算 → 无矛盾才连同改正表快照
  一起提交；矛盾、核算失败或保存失败一律回滚，**现行单据与现行改正表原样
  保留**，核算期间其他请求仍可读到旧快照（连接按请求开闭，WAL 快照读不阻塞）。
- 同一对零点的复测单可同值，按编号分别存储、分别参与核算。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 现行改正表 + 单据页面（含补单/换报表单，显示并行度与复算统计） |
| GET | `/api/table` | 现行改正表 JSON 快照（含并行统计字段） |
| GET | `/api/sheets` | 现行联测单 |
| POST | `/api/sheets` | 补交，body `{"sheets":[{sid,point_a,point_b,lo,hi}]}` |
| PUT | `/api/sheets/<sid>` | 按号换报（编号须已存在），body 为单据字段 |
| POST | `/api/sample` | 空库时载入样例（非空库拒绝） |
| GET | `/healthz` | 健康检查 |

矛盾返回 HTTP 409 并带 `contradictions`；输入错误 400；并行复算失败或保存
失败返回 500，数据不变。

## Docker Compose 启动

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
# 容器首次启动自动载入样例（LOAD_SAMPLE_ON_EMPTY=1），数据存命名卷 datum-data
```

设置并行度（K）：

```bash
DATUM_PARALLELISM=8 docker compose up --build   # 8 路并行
docker compose up --build                       # 用 compose 文件默认值 4
```

也可以直接改 `docker-compose.yml` 里 `DATUM_PARALLELISM` 的默认值。页面可正常
补单、按号换报、查表。

环境变量：`DATUM_DB`（默认 `/data/datum.db`）、`DATUM_POINT`（默认 `D0`）、
`SPAN_LIMIT`（默认 `20`）、`DATUM_PARALLELISM`（默认 `1`，compose 中为 `4`）、
`DATUM_MP_START_METHOD`（可选；不设则自动选择：多线程服务用 `forkserver`，
单线程用 `fork`；compose 中直接设为 `forkserver`）、`LOAD_SAMPLE_ON_EMPTY`（默认 `1`）。

> 进程池启动方式：多线程 Web 进程（gunicorn gthread）里用 `forkserver`，
> 由独立单线程进程孵化 worker，避免把其他线程持有的锁带进子进程；单线程
> 脚本用 `fork` 启动开销最低。`spawn`/`forkserver` 在脚本里直接调用
> `compute()` 时需要常规的 `if __name__ == "__main__"` 保护。

不用 Docker 时：

```bash
pip install -r requirements.txt
python -m app.bootstrap            # 可选：建库并载样例
DATUM_PARALLELISM=4 gunicorn --bind 0.0.0.0:8000 "app.webapp:create_app()"
```

## 样例覆盖的情形

9 张单 / 9 个零点：Z1 复测双单冗余（可合图）、Z2 多路径冗余（可合图）、
Z3 松单致稳健跨度 34 mm（不合图，给出极值单号）、Z4 唯一通道 S06 是桥
（撤 S06 即断开基准，无界）、Z5/Z6 与 Z7/Z8 不连基准（待联测）。
样例在 K=1 与 K>1 下结果完全一致。

## 自测

```bash
python tests/test_engine.py            # 纯标准库，含暴力对拍、并行/串行对拍、
                                       # 实际并行加速、乱序归并、故障停止派发
python tests/test_storage_web.py       # 需要 flask；含事务、K 配置、失败回滚后补单
```

## 目录

```
app/engine.py       差分约束/最短路/桥/稳健区间 + K 路并行撤单复算（标准库）
app/storage.py      SQLite 事务与快照、核算失败回滚
app/webapp.py       Flask 路由（显示/接收并行统计）
app/templates/      单页中文界面
app/sample_data.py  样例联测单
app/bootstrap.py    容器启动引导
tests/              引擎对拍 + 并行自测 + 存储/Web 测试
```
