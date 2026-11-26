# -*- coding: utf-8 -*-
"""港区水深基准改正核算引擎（纯标准库）。

建模
----
每张联测单 ``s = (编号, 零点A, 零点B, 下界lo, 上界hi)``（单位：毫米）表示
``lo <= h_B - h_A <= hi``，其中 h_X 是零点 X 相对港区基准 D0 的改正量，
港区基准固定 h_D0 = 0。每条联测单生成两条有向差约束弧：

* A -> B，权上界 hi      （h_B <= h_A + hi）
* B -> A，权上界 -lo     （h_A <= h_B - lo）

可行域为差分约束系统：有负环即高差互相矛盾，负环即为冲突闭环。
从 D0 出发的最短路给出上界 h_v <= d(D0, v)；反向图给出下界
h_v >= -d_rev(D0, v)（即 -d(v, D0)）。

"撤掉任一张单后所有可能的改正量" 的最窄覆盖区间（稳健区间）：
rob_lo_v = min_{删除单据 e} 可行下界，rob_hi_v = max_{删除单据 e} 可行上界，
删除后与 D0 断开则该方向无界。只对真正参与某条最短路的单据重新求解，
桥（删除即断开基准的单据）直接由 Tarjan 一次扫描判定，避免逐单重算全港。

并行
----
各撤单复算项彼此独立，可交给多个进程并行完成（并行度 K，K=1 为串行）。
调度窗口保证"已派发但尚未归并"的项不超过 K；任一项完成即归并。归并规则
与"按单据编号升序串行"逐字段等价且与完成次序无关：区间取 min/max，
并列极值取编号最小者（并列时来源单号小者胜），因此改正区间、合图判定和
极值单号在任何完成顺序下都与串行结果一致。
"""

from __future__ import annotations

import math
import multiprocessing
import os
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

INF = math.inf

# 并行撤单复算的进程池启动方式。
#
# 未显式设置时按当前进程状态自动选择：
# * 单线程（脚本、测试、串行服务）-> fork：启动开销最低，且脚本直接调用
#   compute() 也不要求 ``if __name__ == "__main__"`` 保护；
# * 多线程（gunicorn gthread 等）-> forkserver：worker 由独立单线程进程孵化，
#   不会把服务进程其他线程持有的锁带进子进程。
# 环境变量 DATUM_MP_START_METHOD 可显式覆盖（fork / forkserver / spawn）。
START_METHOD_ENV = "DATUM_MP_START_METHOD"
PARALLELISM_ENV = "DATUM_PARALLELISM"


def _default_start_method() -> str:
    if not hasattr(os, "fork"):
        return "spawn"
    return "forkserver" if threading.active_count() > 1 else "fork"


class ValidationError(ValueError):
    """联测单输入不合法。"""


class ParallelComputeError(RuntimeError):
    """并行撤单复算过程中有复算项失败（进程异常退出 / 池故障）。

    抛出前已停止派发剩余复算项；调用方（存储层）负责回滚，现行单据与
    改正表保持上一笔成功提交的状态。
    """


@dataclass(frozen=True)
class Sheet:
    sid: str
    point_a: str
    point_b: str
    lo: int          # 毫米，h_b - h_a 的闭区间下界
    hi: int          # 毫米，闭区间上界

    def validate(self) -> None:
        if not isinstance(self.sid, str) or not self.sid.strip():
            raise ValidationError("联测单编号不能为空")
        if not isinstance(self.point_a, str) or not self.point_a.strip():
            raise ValidationError("联测单 %s 的零点 A 不能为空" % self.sid)
        if not isinstance(self.point_b, str) or not self.point_b.strip():
            raise ValidationError("联测单 %s 的零点 B 不能为空" % self.sid)
        if self.point_a.strip() == self.point_b.strip():
            raise ValidationError(
                "联测单 %s 的两个零点不能相同：%s" % (self.sid, self.point_a)
            )
        if isinstance(self.lo, bool) or isinstance(self.hi, bool):
            raise ValidationError("联测单 %s 的高差必须为整数毫米" % self.sid)
        if not isinstance(self.lo, int) or not isinstance(self.hi, int):
            raise ValidationError("联测单 %s 的高差必须为整数毫米" % self.sid)
        if self.lo > self.hi:
            raise ValidationError(
                "联测单 %s 的高差区间下界 %d 大于上界 %d"
                % (self.sid, self.lo, self.hi)
            )


@dataclass
class Contradiction:
    """一个冲突闭环（差约束负环）。"""

    cycle_sheet_ids: List[str]
    cycle_points: List[str]
    cycle_bound: int  # 闭环推出的严格上界，负数即自相矛盾


@dataclass
class NodeResult:
    point: str
    reachable: bool                       # 现行全图是否连到基准
    # 现行（全单）可行闭区间
    cur_lo: Optional[int] = None
    cur_hi: Optional[int] = None
    # 撤单稳健区间：覆盖撤掉任一张单后所有可能改正量的最窄区间
    rob_lo: Optional[int] = None
    rob_hi: Optional[int] = None
    unbounded_on_removal: List[str] = field(default_factory=list)
    # 分别撤哪张单取到最小下界 / 最大上界
    min_lo_sheet: Optional[str] = None
    max_hi_sheet: Optional[str] = None
    # 判定
    status: str = "PENDING"               # PENDING / OK / FAIL
    reason: str = ""


@dataclass
class ComputeReport:
    datum: str
    nodes: List[NodeResult]
    contradictions: List[Contradiction]
    sheet_count: int
    point_count: int
    # 本次核算的并行复算统计（便于页面/测试核对实际并行度）
    parallelism: int = 1          # 生效的并行度 K
    recompute_jobs: int = 0       # 需要逐单撤单复算的单据数
    max_pending: int = 0          # 已派发但尚未归并的复算项峰值（<= K）
    workers_used: int = 0         # 实际参与复算的进程数（1 表示串行/单进程）

    @property
    def ok(self) -> bool:
        return not self.contradictions


# --------------------------------------------------------------------------- #
# 图结构
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Arc:
    u: str
    v: str
    w: int
    sheet_id: str
    direction: str   # "ab" 表示 A->B（用上界），"ba" 表示 B->A（用负下界）


def build_graph(sheets: Sequence[Sheet], datum: str):
    """返回 (点集, 有向弧表, 邻接表, 无向边表)。"""
    points = {datum}
    arcs: List[Arc] = []
    adj: Dict[str, List[int]] = {}
    undirected: List[Tuple[str, str, str]] = []

    for s in sheets:
        a, b = s.point_a.strip(), s.point_b.strip()
        points.add(a)
        points.add(b)
        i1 = len(arcs)
        arcs.append(Arc(a, b, s.hi, s.sid, "ab"))
        i2 = len(arcs)
        arcs.append(Arc(b, a, -s.lo, s.sid, "ba"))
        adj.setdefault(a, []).append(i1)
        adj.setdefault(b, []).append(i2)
        undirected.append((a, b, s.sid))

    for p in points:
        adj.setdefault(p, [])
    return sorted(points), arcs, adj, undirected


# --------------------------------------------------------------------------- #
# 最短路（SPFA）与负环提取
# --------------------------------------------------------------------------- #
def spfa(
    points: Sequence[str],
    arcs: Sequence[Arc],
    adj: Dict[str, List[int]],
    source: str,
    disabled_sheet: Optional[str] = None,
):
    """单源 SPFA 最短路。返回 (距离表, bad_arc)。

    正常情况 bad_arc 为 None；存在可达负环时距离表为 None。
    调用前矛盾已由超源 Bellman-Ford 排除，bad_arc 仅作防御性返回。
    """
    dist = {p: INF for p in points}
    in_queue = {p: False for p in points}
    relax_count = {p: 0 for p in points}
    queue: List[str] = [source]
    dist[source] = 0
    in_queue[source] = True

    head = 0
    n = len(points)
    while head < len(queue):
        u = queue[head]
        head += 1
        in_queue[u] = False
        du = dist[u]
        for ai in adj[u]:
            arc = arcs[ai]
            if disabled_sheet is not None and arc.sheet_id == disabled_sheet:
                continue
            nd = du + arc.w
            if nd < dist[arc.v]:
                dist[arc.v] = nd
                if not in_queue[arc.v]:
                    relax_count[arc.v] += 1
                    if relax_count[arc.v] >= n:
                        return None, ai
                    queue.append(arc.v)
                    in_queue[arc.v] = True
    return dist, None


def extract_negative_cycle(
    arcs: Sequence[Arc], pred_arc: Dict[str, int], start_arc_idx: int
) -> Tuple[List[str], List[str], int]:
    """从触发第 n 次松弛的弧出发，沿前驱还原一个负环。"""
    start_arc = arcs[start_arc_idx]
    seen: Dict[str, int] = {}
    path_points: List[str] = []
    path_arcs: List[int] = []
    cur = start_arc.v
    while cur not in seen:
        seen[cur] = len(path_points)
        ai = pred_arc[cur]
        path_arcs.append(ai)
        path_points.append(cur)
        cur = arcs[ai].u
    cut = seen[cur]
    cycle_points = [cur] + list(reversed(path_points[cut:]))
    cycle_arc_ids = list(reversed(path_arcs[cut:]))
    bound = sum(arcs[ai].w for ai in cycle_arc_ids)
    return [arcs[ai].sheet_id for ai in cycle_arc_ids], cycle_points, bound


def _bellman_ford_super_source(
    points: Sequence[str],
    arcs: Sequence[Arc],
    adj: Dict[str, List[int]],
    disabled: Iterable[str] = (),
):
    """超源 Bellman-Ford：返回 (dist, pred_arc, bad_arc)。

    无负环时 bad_arc 为 None；有负环时 bad_arc 是第 n 轮仍可松弛的弧，
    可沿 pred_arc 还原闭环。图小（港内零点/单据量级），BF 实现简单且
    对负环判定严格可靠。
    """
    blocked = set(disabled)
    dist = {p: 0 for p in points}
    pred_arc: Dict[str, int] = {}
    n = len(points)
    bad_arc: Optional[int] = None
    for _ in range(n):
        bad_arc = None
        updated = False
        for u in points:
            du = dist[u]
            for ai in adj[u]:
                arc = arcs[ai]
                if arc.sheet_id in blocked:
                    continue
                nd = du + arc.w
                if nd < dist[arc.v]:
                    dist[arc.v] = nd
                    pred_arc[arc.v] = ai
                    bad_arc = ai
                    updated = True
        if not updated:
            return dist, pred_arc, None
    return dist, pred_arc, bad_arc


def find_all_contradictions(
    points: Sequence[str], arcs: Sequence[Arc], adj: Dict[str, List[int]]
) -> List[Contradiction]:
    """反复找负环并禁用环上一张单，直到系统可行，列出全部冲突闭环。

    禁用只作用于本函数的枚举过程；每个报告的闭环都确实是当前系统中的
    负环，禁用一张环上单保证过程至多 |单据| 步终止。
    """
    out: List[Contradiction] = []
    disabled: set = set()
    for _ in range(len(arcs) + 1):
        _, pred, bad_arc_idx = _bellman_ford_super_source(points, arcs, adj, disabled)
        if bad_arc_idx is None:
            break
        ids, cyc_pts, bound = extract_negative_cycle(arcs, pred, bad_arc_idx)
        if not ids:
            break
        out.append(
            Contradiction(
                cycle_sheet_ids=ids,
                cycle_points=cyc_pts,
                cycle_bound=bound,
            )
        )
        disabled.add(ids[0])
    return out


# --------------------------------------------------------------------------- #
# 无向桥（删除即断开基准的单据），平行复测单各自计边、互不成为桥
# --------------------------------------------------------------------------- #
def find_bridge_sheets(
    points: Sequence[str], undirected: Sequence[Tuple[str, str, str]], datum: str
) -> Dict[str, List[str]]:
    """Tarjan 求无向多重图桥，并给出每个点连基准路径上的桥单据列表。"""
    neigh: Dict[str, List[Tuple[str, str]]] = {p: [] for p in points}
    for a, b, sid in undirected:
        neigh[a].append((b, sid))
        neigh[b].append((a, sid))

    tin: Dict[str, int] = {}
    low: Dict[str, int] = {}
    bridges: set = set()
    timer = 0
    import sys
    sys.setrecursionlimit(max(10000, len(points) * 4 + 1000))

    def dfs(u: str, parent_edge: Optional[str]) -> None:
        nonlocal timer
        timer += 1
        tin[u] = low[u] = timer
        for v, sid in neigh[u]:
            if sid == parent_edge:
                continue
            if v in tin:
                low[u] = min(low[u], tin[v])
            else:
                dfs(v, sid)
                low[u] = min(low[u], low[v])
                if low[v] > tin[u]:
                    bridges.add(sid)

    dfs(datum, None)

    # 沿无向生成树（按边 ID 区分平行复测单）记录每个点到基准路径上的桥
    bridges_to_point: Dict[str, List[str]] = {datum: []}
    visited = {datum}
    stack: List[Tuple[str, Optional[str]]] = [(datum, None)]  # (点, 进入该点的边)
    while stack:
        u, entry_edge = stack.pop()
        for v, sid in neigh[u]:
            if sid == entry_edge or v in visited:
                continue
            visited.add(v)
            chain = list(bridges_to_point[u])
            if sid in bridges:
                chain.append(sid)
            bridges_to_point[v] = chain
            stack.append((v, sid))
    for p in points:
        bridges_to_point.setdefault(p, [])
    return bridges_to_point


# --------------------------------------------------------------------------- #
# 主核算
# --------------------------------------------------------------------------- #
def _bounds_from_dist(d_fwd, d_rev, point: str):
    """由正向/反向最短路得到 (下界, 上界)，不可达返回 None。"""
    if d_fwd is None or point not in d_fwd or d_fwd[point] == INF:
        return None, None
    hi = d_fwd[point]
    if d_rev is None or point not in d_rev or d_rev[point] == INF:
        return None, None
    lo = -d_rev[point]
    return lo, hi


# --------------------------------------------------------------------------- #
# 并行撤单复算
#
# 复算单位是"撤掉一张相关单据后，从基准重跑正向/反向两次最短路"。各项彼此
# 独立、结果只与单据编号有关，因此可以派发到多个 CPU 核，完成即归并。
# 归并规则（见 _apply_recompute）等价于按单据编号升序串行处理，且与完成
# 次序无关，所以并行结果与串行逐字段一致。
# --------------------------------------------------------------------------- #
def resolve_parallelism(value: Optional[int] = None) -> int:
    """解析并行度 K；显式参数优先，否则读环境变量，默认 1（串行）。"""
    if value is None:
        raw = os.environ.get(PARALLELISM_ENV, "1")
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise ValidationError(
                "%s 必须是不小于 1 的整数，当前为 %r" % (PARALLELISM_ENV, raw)
            )
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValidationError("并行度 K 必须是不小于 1 的整数，当前为 %r" % (value,))
    return value


def resolve_start_method() -> str:
    """解析进程池启动方式；非法值快速失败。"""
    method = os.environ.get(START_METHOD_ENV) or _default_start_method()
    if method not in multiprocessing.get_all_start_methods():
        raise ValidationError(
            "%s=%r 不是本机可用的进程启动方式（可用：%s）"
            % (START_METHOD_ENV, method,
               "、".join(multiprocessing.get_all_start_methods()))
        )
    return method


_WORKER_STATE: Dict[str, object] = {}


def _init_recompute_worker(state: dict) -> None:
    _WORKER_STATE.clear()
    _WORKER_STATE.update(state)


def _recompute_task(task: Tuple[int, str]):
    """撤掉一张单据后重跑两次最短路，返回该单据在各点上的可行界。

    返回 ``(序号, 单据号, [(lo, hi) 按 targets 顺序], pid)``；某点不可达时
    该项为 ``(None, None)``。任务必须可 pickle，因此只用模块级函数。
    """
    idx, sid = task
    st = _WORKER_STATE
    hooks = st.get("hooks") or {}
    trace_dir = hooks.get("trace_dir")
    if trace_dir:
        try:
            open(os.path.join(trace_dir, "started-%s" % sid), "w").close()
        except OSError:
            pass
    if hooks.get("fail_sid") == sid:
        raise RuntimeError("联测单 %s 的撤单复算失败（测试注入）" % sid)
    if hooks.get("crash_sid") == sid:
        os._exit(97)  # 模拟复算子进程异常退出，供故障自测
    delays = hooks.get("delay_s") or {}
    if sid in delays:
        time.sleep(float(delays[sid]))
    points = st["points"]
    arcs = st["arcs"]
    adj = st["adj"]
    rev_arcs = st["rev_arcs"]
    rev_adj = st["rev_adj"]
    datum = st["datum"]
    df, _ = spfa(points, arcs, adj, datum, disabled_sheet=sid)
    dr, _ = spfa(points, rev_arcs, rev_adj, datum, disabled_sheet=sid)
    return idx, sid, [_bounds_from_dist(df, dr, p) for p in st["targets"]], os.getpid()


def _apply_recompute(
    results: Dict[str, NodeResult],
    targets: Sequence[str],
    sid: str,
    bounds: Sequence[Tuple[Optional[int], Optional[int]]],
) -> None:
    """把一张单据的撤单复算结果并入稳健区间。

    归并规则与原串行逐行等价，但**与完成次序无关**：
    * 下界取更小者；上界取更大者；
    * 与当前极值并列时不覆盖，除非该极值来源单号更大——等价于按单据编号
      升序处理时"先到者胜"，因此并列极值时始终选编号最小者；
    * 初始区间（现行区间）没有来源单号，并列时保留（与原实现一致）。
    """
    for p, (lo_e, hi_e) in zip(targets, bounds):
        r = results[p]
        if lo_e is None:
            # 理论上非桥不会断开；防御性处理（最终统一排序）
            if sid not in r.unbounded_on_removal:
                r.unbounded_on_removal.append(sid)
            continue
        if lo_e < r.rob_lo or (
            lo_e == r.rob_lo and r.min_lo_sheet is not None
            and sid < r.min_lo_sheet
        ):
            r.rob_lo, r.min_lo_sheet = lo_e, sid
        if hi_e > r.rob_hi or (
            hi_e == r.rob_hi and r.max_hi_sheet is not None
            and sid < r.max_hi_sheet
        ):
            r.rob_hi, r.max_hi_sheet = hi_e, sid


def _recompute_parallel(
    points, arcs, adj, rev_arcs, rev_adj, datum,
    targets: Sequence[str],
    sids: Sequence[str],
    k: int,
    results: Dict[str, NodeResult],
    hooks: Optional[dict] = None,
) -> Tuple[int, int]:
    """多进程撤单复算，返回 (在途项峰值, 实际进程数)。

    调度用滑动窗口：一次最多 K 项"已派发但尚未归并"，完成一项即归并、
    随即续派下一项。归并由 ``_apply_recompute`` 保证与"按单据编号升序串行"
    的 min/max 及并列取舍完全一致，因此完成次序不影响结果。

    任一项失败（异常 / 子进程崩溃 / 池故障）即停止派发剩余项，等待在途项
    收尾后抛 ``ParallelComputeError``；不会返回半成品。

    ``hooks`` 仅供自测：fail_sid / crash_sid / delay_s / trace_dir。
    """
    state = {
        "points": list(points),
        "arcs": list(arcs),
        "adj": {p: list(v) for p, v in adj.items()},
        "rev_arcs": list(rev_arcs),
        "rev_adj": {p: list(v) for p, v in rev_adj.items()},
        "datum": datum,
        "targets": list(targets),
        "hooks": dict(hooks or {}),
    }
    method = resolve_start_method()
    ctx = multiprocessing.get_context(method)
    worker_pids: set = set()
    dispatched = 0          # 已派发项数
    merged = 0              # 已归并项数
    max_pending = 0         # 峰值在途（已派发未归并）
    failure: Optional[BaseException] = None

    # 进程数不超过实际复算项数，避免为少量任务起大量进程
    executor = ProcessPoolExecutor(
        max_workers=min(k, len(sids)), mp_context=ctx,
        initializer=_init_recompute_worker, initargs=(state,),
    )
    futures = {}
    try:
        while True:
            # 窗口未满且未失败时续派；失败后不再派发任何新项
            while (failure is None
                   and dispatched < len(sids)
                   and dispatched - merged < k):
                idx = dispatched
                try:
                    fut = executor.submit(_recompute_task, (idx, sids[idx]))
                except Exception as exc:  # 池已损坏 / 无法再起进程
                    failure = ParallelComputeError(
                        "撤单复算失败（单据 %s）：%s；已停止派发本次剩余复算"
                        "并保留现行单据与改正表" % (sids[idx], exc)
                    )
                    break
                futures[fut] = idx
                dispatched += 1
                max_pending = max(max_pending, dispatched - merged)

            if merged >= len(sids):
                break
            if not futures:
                if failure is not None:
                    break
                if dispatched < len(sids):
                    continue
                failure = ParallelComputeError(
                    "撤单复算调度异常：尚有 %d 项未归并但已无在途任务"
                    % (len(sids) - merged)
                )
                break

            done, _ = wait(list(futures), return_when=FIRST_COMPLETED)
            for fut in done:
                idx = futures.pop(fut)
                try:
                    got_idx, sid, bounds, pid = fut.result()
                except Exception as exc:  # 含 worker 崩溃 / 池故障
                    if failure is None:
                        failure = ParallelComputeError(
                            "撤单复算失败（单据 %s）：%s；已停止派发本次剩余复算"
                            "并保留现行单据与改正表" % (sids[idx], exc)
                        )
                    continue
                if got_idx != idx or sid != sids[idx]:
                    if failure is None:
                        failure = ParallelComputeError(
                            "撤单复算结果与派发项不匹配（期望 %s，收到 %s）"
                            % (sids[idx], sid)
                        )
                    continue
                worker_pids.add(pid)
                # 完成即归并（合并规则本身与次序无关）
                _apply_recompute(results, targets, sid, bounds)
                merged += 1

            if failure is not None:
                # 停止派发：取消尚未开始的项（在途项无法取消，等收尾）
                for fut in list(futures):
                    fut.cancel()
    finally:
        for fut in futures:
            fut.cancel()
        executor.shutdown(wait=True, cancel_futures=True)

    if failure is not None:
        raise failure
    # 防御性兜底：未连通的撤单项统一按编号排序（与串行一致）
    for r in results.values():
        if r.unbounded_on_removal:
            r.unbounded_on_removal.sort()
    return max_pending, len(worker_pids)


def compute(
    sheets: Sequence[Sheet],
    datum: str = "D0",
    span_limit: int = 20,
    parallelism: Optional[int] = None,
    _hooks: Optional[dict] = None,
) -> ComputeReport:
    k = resolve_parallelism(parallelism)
    sheets = list(sheets)
    seen_ids = set()
    for s in sheets:
        s.validate()
        if s.sid in seen_ids:
            raise ValidationError("联测单编号重复：%s" % s.sid)
        seen_ids.add(s.sid)

    points, arcs, adj, undirected = build_graph(sheets, datum)

    # 1) 矛盾检测：超源 Bellman-Ford + 逐环枚举
    contradictions = find_all_contradictions(points, arcs, adj)
    if contradictions:
        return ComputeReport(
            datum=datum,
            nodes=[NodeResult(point=p, reachable=False, status="PENDING",
                              reason="存在冲突闭环，暂不核算") for p in points],
            contradictions=contradictions,
            sheet_count=len(sheets),
            point_count=len(points),
            parallelism=k,
        )

    if not sheets:
        nodes = [NodeResult(point=datum, reachable=True, cur_lo=0, cur_hi=0,
                           rob_lo=0, rob_hi=0, status="OK")]
        nodes += [NodeResult(point=p, reachable=False, status="PENDING",
                             reason="尚未与港区基准联测") for p in points if p != datum]
        return ComputeReport(datum, sorted(nodes, key=lambda r: r.point), [], 0,
                             len(points), parallelism=k)

    # 2) 现行全图：正向最短路（上界）与反向图最短路（下界）
    rev_arcs = [Arc(arc.v, arc.u, arc.w, arc.sheet_id, arc.direction) for arc in arcs]
    rev_adj: Dict[str, List[int]] = {p: [] for p in points}
    for ai, arc in enumerate(rev_arcs):
        rev_adj[arc.u].append(ai)

    d_fwd, _ = spfa(points, arcs, adj, datum)
    d_rev, _ = spfa(points, rev_arcs, rev_adj, datum)

    # 3) 桥：撤掉即断开基准的单据
    bridges_to_point = find_bridge_sheets(points, undirected, datum)

    # 4) 找出真正参与最短路（正向或反向）的单据，只对这些单据重算。
    #    一条弧 (u,v,w) 是紧弧当且仅当 d[u] + w == d[v]。
    relevant: set = set()
    for arc in arcs:
        if d_fwd[arc.u] != INF and d_fwd[arc.v] != INF and d_fwd[arc.u] + arc.w == d_fwd[arc.v]:
            relevant.add(arc.sheet_id)
    for arc in rev_arcs:
        if d_rev[arc.u] != INF and d_rev[arc.v] != INF and d_rev[arc.u] + arc.w == d_rev[arc.v]:
            relevant.add(arc.sheet_id)

    results: Dict[str, NodeResult] = {}
    for p in points:
        lo0, hi0 = _bounds_from_dist(d_fwd, d_rev, p)
        reachable = lo0 is not None
        results[p] = NodeResult(point=p, reachable=reachable,
                                cur_lo=lo0, cur_hi=hi0)

    # 基准点恒为 0
    results[datum].reachable = True
    results[datum].cur_lo = results[datum].cur_hi = 0
    results[datum].rob_lo = results[datum].rob_hi = 0
    results[datum].status = "OK"

    # 稳健区间初值 = 现行区间（无单可撤的极限情形也被覆盖）
    for p, r in results.items():
        if r.reachable:
            r.rob_lo, r.rob_hi = r.cur_lo, r.cur_hi

    # 5) 桥单据：撤掉后路径上含该桥的点与基准断开 -> 无界
    for p, r in results.items():
        if not r.reachable or p == datum:
            continue
        r.unbounded_on_removal = sorted(bridges_to_point.get(p, []))

    # 6) 非桥且相关的单据：撤单重算（每次只跑两次单源 SPFA，非全量组合）
    non_bridge_relevant = sorted(sid for sid in relevant
                                 if not any(sid in chain for chain in bridges_to_point.values()))
    # 注：桥单撤掉后连通分量改变，其影响已在 unbounded_on_removal 记录；
    # 对仍连通的点桥单不在其路径上，距离必然不变，故跳过。
    targets = sorted(p for p, r in results.items() if r.reachable and p != datum)
    jobs = len(non_bridge_relevant)
    max_pending = 0
    workers_used = 0
    if jobs:
        if k == 1 or jobs == 1:
            # 串行：逐单复算并按编号升序归并，保持与原实现相同的并列取舍。
            # 只有 1 个复算项时并行没有收益，也走这里（不建进程池）。
            delays = (_hooks or {}).get("delay_s") or {}
            for sid in non_bridge_relevant:
                if sid in delays:  # 仅自测用：模拟该单复算耗时
                    time.sleep(float(delays[sid]))
                df, _ = spfa(points, arcs, adj, datum, disabled_sheet=sid)
                dr, _ = spfa(points, rev_arcs, rev_adj, datum, disabled_sheet=sid)
                _apply_recompute(
                    results, targets, sid,
                    [_bounds_from_dist(df, dr, p) for p in targets],
                )
            max_pending = 1
            workers_used = 1
            # 防御性兜底：与并行路径一致，断开撤单项按编号排序
            for r in results.values():
                if r.unbounded_on_removal:
                    r.unbounded_on_removal.sort()
        else:
            max_pending, workers_used = _recompute_parallel(
                points, arcs, adj, rev_arcs, rev_adj, datum, targets,
                non_bridge_relevant, k, results, _hooks,
            )

    # 7) 判定
    for p, r in results.items():
        if p == datum:
            continue
        if not r.reachable:
            r.status = "PENDING"
            r.reason = "尚未与港区基准联测，待联测"
            continue
        if r.unbounded_on_removal:
            r.status = "FAIL"
            r.reason = "撤掉单据 %s 后与港区基准断开，改正范围无界" % "、".join(
                r.unbounded_on_removal)
            continue
        span = r.rob_hi - r.rob_lo
        if span > span_limit:
            r.status = "FAIL"
            r.reason = (
                "稳健区间跨度 %d mm 超过 %d mm 限值"
                "（撤 %s 得最小下界 %d，撤 %s 得最大上界 %d）"
                % (span, span_limit,
                   r.min_lo_sheet or "—", r.rob_lo,
                   r.max_hi_sheet or "—", r.rob_hi)
            )
            continue
        r.status = "OK"
        r.reason = "可合图：稳健区间跨度 %d mm" % span

    ordered = [results[p] for p in points]
    return ComputeReport(datum, ordered, [], len(sheets), len(points),
                         parallelism=k, recompute_jobs=jobs,
                         max_pending=max_pending, workers_used=workers_used)
