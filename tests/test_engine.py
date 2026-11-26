# -*- coding: utf-8 -*-
"""引擎对拍与边界测试（纯标准库，可直接 python tests/test_engine.py 运行）。

对拍方法：对每张单据真实撤掉后用独立 BF 重算全港（参考实现，刻意不做任何
增量优化），与引擎输出的稳健区间逐点比较，保证"避免逐单重算"的优化结果
与朴素定义完全一致。并行部分另与串行结果逐字段对拍，并用延迟注入验证
乱序归并与实际并行加速、故障时停止派发。
"""

import math
import os
import random
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.engine import (  # noqa: E402
    INF,
    ParallelComputeError,
    Sheet,
    ValidationError,
    compute,
    resolve_parallelism,
)


def brute_force_bounds(sheets, datum, span_limit=20):
    """参考实现：枚举撤掉每张单 + 不撤单，BF 求每个点的可行界。"""
    points = {datum}
    for s in sheets:
        points.add(s.point_a)
        points.add(s.point_b)
    points = sorted(points)

    def solve(active):
        arcs = []
        for s in active:
            arcs.append((s.point_a, s.point_b, s.hi, s.sid))
            arcs.append((s.point_b, s.point_a, -s.lo, s.sid))
        n = len(points)
        # 超源检测负环
        d = {p: 0 for p in points}
        for _ in range(n):
            upd = False
            for u, v, w, _ in arcs:
                if d[u] + w < d[v]:
                    d[v] = d[u] + w
                    upd = True
            if not upd:
                break
        else:
            return None  # 矛盾
        fwd = {p: INF for p in points}
        fwd[datum] = 0
        for _ in range(n - 1):
            for u, v, w, _ in arcs:
                if fwd[u] != INF and fwd[u] + w < fwd[v]:
                    fwd[v] = fwd[u] + w
        rev = {p: INF for p in points}
        rev[datum] = 0
        for _ in range(n - 1):
            for u, v, w, _ in arcs:  # 反向：原 v->u
                if rev[v] != INF and rev[v] + w < rev[u]:
                    rev[u] = rev[v] + w
        out = {}
        for p in points:
            if fwd[p] == INF or rev[p] == INF:
                out[p] = (None, None)
            else:
                out[p] = (-rev[p], fwd[p])
        return out

    base = solve(sheets)
    if base is None:
        return None
    # 有界撤单情形的极值（引擎同时把断开单号记入 unbound）
    rob = {p: [base[p][0], base[p][1]] for p in points}
    unbound = {p: [] for p in points}
    for s in sheets:
        sub = [x for x in sheets if x.sid != s.sid]
        got = solve(sub)
        assert got is not None, "撤单不应产生新矛盾"
        for p in points:
            lo, hi = got[p]
            if lo is None:
                unbound[p].append(s.sid)
            else:
                rob[p][0] = min(rob[p][0], lo)
                rob[p][1] = max(rob[p][1], hi)
    return base, rob, unbound


def random_sheets(seed, n_points=6, n_sheets=12, datum="D0"):
    """生成保证可行的随机联测单：先定各点真值高程，单据区间围绕
    h_b - h_a 的真值取；这样随机图不会必现负环。"""
    rnd = random.Random(seed)
    pts = [datum] + ["P%d" % i for i in range(1, n_points)]
    height = {datum: 0}
    for p in pts[1:]:
        height[p] = rnd.randint(-40, 120)
    sheets = []
    for i in range(n_sheets):
        a, b = rnd.sample(pts, 2)
        true_diff = height[b] - height[a]
        width = rnd.randint(0, 8)
        sid = "T%02d" % i
        sheets.append(Sheet(sid, a, b, true_diff - width, true_diff + width))
    # 保证基准连通：随机生成一棵生成树
    shuffled = pts[1:]
    rnd.shuffle(shuffled)
    connected = {datum}
    for j, p in enumerate(shuffled):
        parent = rnd.choice(sorted(connected))
        true_diff = height[p] - height[parent]
        sheets.append(Sheet("TT%02d" % j, parent, p, true_diff - 4, true_diff + 4))
        connected.add(p)
    return sheets


def test_random_against_brute_force():
    tested = 0
    for seed in range(120):
        if tested >= 60:
            break
        sheets = random_sheets(seed)
        brute0 = brute_force_bounds(sheets, "D0")
        if brute0 is None:
            continue  # 该随机图本身矛盾，矛盾检测另有专项测试
        report = compute(sheets)
        assert report.ok, "参考实现认为可行时引擎不应报矛盾"
        base, rob, unbound = brute0
        by_point = {n.point: n for n in report.nodes}
        for p, n in by_point.items():
            blo, bhi = base[p]
            assert n.cur_lo == blo and n.cur_hi == bhi, (seed, p, n, base[p])
            rlo, rhi = rob[p]
            assert n.rob_lo == rlo and n.rob_hi == rhi, (seed, p, n, rob[p])
            assert sorted(n.unbounded_on_removal) == sorted(unbound[p]), (seed, p, n, unbound[p])
            if blo is None:
                assert n.status == "PENDING"
            elif unbound[p]:
                assert n.status == "FAIL" and "断开" in n.reason
            elif rhi - rlo > 20:
                assert n.status == "FAIL" and "跨度" in n.reason
            else:
                assert n.status == "OK"
        tested += 1
    print("test_random_against_brute_force: %d 个随机图与暴力枚举对拍全部通过" % tested)


def test_parallel_resurvey_sheets_count_separately():
    # 两条同值复测单，撤任一条仍连通，稳健区间==单据本身区间
    sheets = [
        Sheet("A1", "D0", "Z", 10, 14),
        Sheet("A2", "D0", "Z", 10, 14),
    ]
    r = compute(sheets)
    n = {x.point: x for x in r.nodes}["Z"]
    assert (n.cur_lo, n.cur_hi) == (10, 14)
    assert (n.rob_lo, n.rob_hi) == (10, 14)
    assert n.unbounded_on_removal == [] and n.status == "OK"
    # 只剩一张时它就是桥
    r2 = compute(sheets[:1])
    n2 = {x.point: x for x in r2.nodes}["Z"]
    assert n2.unbounded_on_removal == ["A1"] and n2.status == "FAIL"
    print("test_parallel_resurvey_sheets_count_separately: 通过")


def test_bridge_detection():
    sheets = [
        Sheet("B1", "D0", "X", 0, 4),
        Sheet("B2", "X", "Y", -2, 2),
        Sheet("B3", "Y", "Q", 5, 9),
    ]
    r = compute(sheets)
    by = {n.point: n for n in r.nodes}
    assert by["X"].unbounded_on_removal == ["B1"]
    assert by["Y"].unbounded_on_removal == ["B1", "B2"]
    assert by["Q"].unbounded_on_removal == ["B1", "B2", "B3"]
    assert all(by[p].status == "FAIL" for p in ("X", "Y", "Q"))
    print("test_bridge_detection: 通过")


def test_span_threshold_boundary():
    # 跨度恰好 20 -> 合图；21 -> 不合图
    base = [Sheet("K1", "D0", "Z", 0, 10), Sheet("K2", "D0", "Z", 10, 20)]
    r = compute(base)
    n = {x.point: x for x in r.nodes}["Z"]
    # 现行交集 [10,10]；撤 K1 -> [10,20]，撤 K2 -> [0,10]，稳健 [0,20] 跨度20
    assert (n.rob_lo, n.rob_hi) == (0, 20) and n.status == "OK"
    base2 = [Sheet("K1", "D0", "Z", 0, 10), Sheet("K2", "D0", "Z", 10, 21)]
    r2 = compute(base2)
    n2 = {x.point: x for x in r2.nodes}["Z"]
    assert (n2.rob_lo, n2.rob_hi) == (0, 21) and n2.status == "FAIL"
    # 撤 K2 只剩 [0,10] -> 最小下界 0；撤 K1 只剩 [10,21] -> 最大上界 21
    assert n2.min_lo_sheet == "K2" and n2.max_hi_sheet == "K1"
    print("test_span_threshold_boundary: 通过")


def test_contradiction_negative_cycle():
    # D0->A [10,12], A->B [0,0](精确), B->D0 要求 h_D0-h_B ∈ [-13,-11]
    # 即 h_B ∈ [11,13]；与 h_B=h_A∈[10,12] 交集存在，不矛盾。
    # 改成强制矛盾：B->D0 lo=-9 hi=-9 => h_B=9，与 h_B>=10 冲突
    sheets = [
        Sheet("C1", "D0", "A", 10, 12),
        Sheet("C2", "A", "B", 0, 0),
        Sheet("C3", "B", "D0", -9, -9),
    ]
    r = compute(sheets)
    assert not r.ok and r.contradictions
    c = r.contradictions[0]
    assert set(c.cycle_sheet_ids) == {"C1", "C2", "C3"}
    assert c.cycle_bound < 0
    assert c.cycle_points[0] == c.cycle_points[-1]
    print("test_contradiction_negative_cycle: 通过（闭环 %s，界 %d mm）"
          % (" -> ".join(c.cycle_points), c.cycle_bound))


def test_disconnected_pending():
    sheets = [Sheet("D1", "X", "Y", 0, 4)]
    r = compute(sheets)
    by = {n.point: n for n in r.nodes}
    assert by["D0"].status == "OK" and (by["D0"].rob_lo, by["D0"].rob_hi) == (0, 0)
    assert by["X"].status == "PENDING" and by["Y"].status == "PENDING"
    print("test_disconnected_pending: 通过")


def test_validation_errors():
    for bad in [
        Sheet("", "D0", "Z", 0, 1),
        Sheet("E1", "D0", "D0", 0, 1),
        Sheet("E2", "D0", "Z", 5, 4),
    ]:
        try:
            bad.validate()
        except ValidationError:
            continue
        raise AssertionError("应拒绝: %s" % bad)
    try:
        compute([Sheet("F1", "D0", "Z", 0, 1), Sheet("F1", "D0", "Q", 0, 1)])
    except ValidationError:
        pass
    else:
        raise AssertionError("重复编号应拒绝")
    print("test_validation_errors: 通过")


def test_empty_sheets():
    r = compute([])
    assert r.ok and len(r.nodes) == 1 and r.nodes[0].point == "D0"
    assert r.nodes[0].status == "OK" and r.nodes[0].rob_lo == 0
    print("test_empty_sheets: 通过")


def test_parallel_edges_bridge_chain():
    """含平行复测单的桥链：两条平行边时无桥，撤掉一条后剩单成桥。"""
    sheets = [
        Sheet("P1", "D0", "X", 0, 4),
        Sheet("P2", "D0", "X", 1, 5),    # 与 P1 平行，二者均非桥
        Sheet("P3", "X", "Y", 2, 6),     # 唯一通道，是 X-Y 的桥
    ]
    r = compute(sheets)
    by = {n.point: n for n in r.nodes}
    assert by["X"].unbounded_on_removal == []
    assert by["Y"].unbounded_on_removal == ["P3"]
    # 撤 P1 后只剩 P2 接 X，X 的稳健区间覆盖两条单据各自的可行域
    assert by["X"].rob_lo == 0 and by["X"].rob_hi == 5
    print("test_parallel_edges_bridge_chain: 通过")


def test_extreme_sheet_witnesses():
    # 三路径，验证 min_lo_sheet / max_hi_sheet 指认真正取极值的单
    sheets = [
        Sheet("W1", "D0", "Z", 0, 100),
        Sheet("W2", "D0", "Z", 40, 60),
        Sheet("W3", "D0", "Z", 45, 55),
    ]
    r = compute(sheets)
    n = {x.point: x for x in r.nodes}["Z"]
    # 现行交集 [45,55]；撤 W1 -> [45,55]；撤 W2 -> [45,55]；撤 W3 -> [40,60]
    assert (n.cur_lo, n.cur_hi) == (45, 55)
    assert (n.rob_lo, n.rob_hi) == (40, 60)
    assert n.min_lo_sheet == "W3" and n.max_hi_sheet == "W3"
    print("test_extreme_sheet_witnesses: 通过")


def _report_signature(report):
    """报告的可比对签名（含归并顺序敏感的极值单号与判定文字）。"""
    return [
        (n.point, n.cur_lo, n.cur_hi, n.rob_lo, n.rob_hi,
         tuple(n.unbounded_on_removal), n.min_lo_sheet, n.max_hi_sheet,
         n.status, n.reason)
        for n in report.nodes
    ]


def test_parallel_equals_serial_all_k():
    """K=1 串行与 K>1 并行在全部随机图上逐字段一致；在途项不超过 K。"""
    tested = 0
    plan = {"fork": range(50), "forkserver": range(6), "spawn": range(6)}
    for method, seeds in plan.items():
        os.environ["DATUM_MP_START_METHOD"] = method
        for seed in seeds:
            sheets = random_sheets(seed)
            base = compute(sheets, parallelism=1)
            assert base.parallelism == 1 and base.workers_used in (0, 1)
            for k in (2, 3, 4, 7):
                par = compute(sheets, parallelism=k)
                assert _report_signature(par) == _report_signature(base), \
                    (method, seed, k)
                assert par.parallelism == k
                assert par.max_pending <= k, (method, seed, k, par.max_pending)
                # 未复算或只有 1 项时也允许完全不建进程
                assert par.workers_used <= k
            tested += 1
    os.environ.pop("DATUM_MP_START_METHOD", None)
    print("test_parallel_equals_serial_all_k: %d 个随机图 × 4 种 K × 3 种启动方式"
          " 与串行逐字段一致" % tested)


def test_actual_parallel_speedup():
    """延迟注入：K>1 的耗时明显低于串行，峰值在途项达 K，说明真在并行。

    延迟放在 worker 内（sleep 期间不占 CPU），因此在 CPU 配额很小的容器里
    也能稳定体现并行；真实 CPU 计算的加速比取决于机器核数，不在此断言。
    """
    sheets = random_sheets(7, n_points=12, n_sheets=40)
    delay = {s.sid: 0.1 for s in sheets}
    base = compute(sheets, parallelism=1)
    t0 = time.perf_counter()
    serial = compute(sheets, parallelism=1, _hooks={"delay_s": delay})
    t_serial = time.perf_counter() - t0
    t0 = time.perf_counter()
    par = compute(sheets, parallelism=4, _hooks={"delay_s": delay})
    t_par = time.perf_counter() - t0
    assert _report_signature(serial) == _report_signature(base)
    assert _report_signature(par) == _report_signature(base)
    assert par.recompute_jobs > 4, "样本应足够多复算项"
    assert par.max_pending == 4, par.max_pending
    assert par.workers_used >= 2, par.workers_used
    assert t_par < t_serial * 0.6, (t_serial, t_par)
    print("test_actual_parallel_speedup: %d 项复算，串行 %.2fs，K=4 %.2fs"
          "（%.1fx），峰值在途 %d，实际进程 %d"
          % (par.recompute_jobs, t_serial, t_par, t_serial / t_par,
             par.max_pending, par.workers_used))


def test_out_of_order_merge_equals_serial():
    """让编号靠前的复算项延迟、靠后的先完成，验证乱序完成后仍按序归并。"""
    sheets = random_sheets(11, n_points=16, n_sheets=60)
    base = compute(sheets, parallelism=1)
    order = sorted(s.sid for s in sheets)
    delays = {sid: (0.04 if i < len(order) // 2 else 0.0)
              for i, sid in enumerate(order)}
    for k in (2, 3, 5):
        par = compute(sheets, parallelism=k, _hooks={"delay_s": delays})
        assert _report_signature(par) == _report_signature(base), k
    print("test_out_of_order_merge_equals_serial: 延迟前段单据、后段先完成，"
          "K=2/3/5 归并结果均与串行一致")


def test_tie_extremum_sheet_stable():
    """并列极值时极值来源单号不受并行度与完成次序影响。"""
    sheets = [
        Sheet("A", "D0", "Z", 0, 100),
        Sheet("B", "D0", "Z", 0, 100),
        Sheet("C", "D0", "Z", 40, 60),
    ]
    got = []
    for k in (1, 2, 4):
        n = {x.point: x for x in compute(sheets, parallelism=k).nodes}["Z"]
        got.append((n.rob_lo, n.rob_hi, n.min_lo_sheet, n.max_hi_sheet))
    # 撤 C 剩 A、B，两个并列；按原规则取编号升序先到者 C（现行区间即来源）
    assert len(set(got)) == 1 and got[0][:2] == (0, 100), got
    assert got[0][2] == got[0][3] == "C", got
    print("test_tie_extremum_sheet_stable: K=1/2/4 并列极值来源同为 %s"
          % (got[0][2],))


def test_failure_stops_dispatch_and_raises():
    """并行复算有项失败：抛错、不再派发后续项、不返回半成品结果。"""
    sheets = random_sheets(3, n_points=20, n_sheets=80)
    trace = tempfile.mkdtemp(prefix="datum-trace-")
    full = compute(sheets, parallelism=1)
    assert full.recompute_jobs > 3

    # 用串行侧找出实际参与复算的编号（顺序即编号升序）
    tdir = tempfile.mkdtemp(prefix="datum-trace-")
    compute(sheets, parallelism=4, _hooks={"trace_dir": tdir})
    ran = sorted(f[len("started-"):] for f in os.listdir(tdir))
    assert len(ran) == full.recompute_jobs
    victim = ran[0]

    tdir2 = tempfile.mkdtemp(prefix="datum-trace-")
    # 让其余复算项都变慢，确保在首个窗口内就观察到失败，派发不再继续
    slow = {sid: 0.3 for sid in ran if sid != victim}
    try:
        compute(sheets, parallelism=2,
                _hooks={"fail_sid": victim, "delay_s": slow,
                        "trace_dir": tdir2})
    except ParallelComputeError as exc:
        assert victim in str(exc) and "停止派发" in str(exc)
    else:
        raise AssertionError("应抛 ParallelComputeError")

    started = {f[len("started-"):] for f in os.listdir(tdir2)}
    # 只有初始窗口（K 项）会被派发；其余（含失败项之后的所有编号）不再派发
    assert started == set(ran[:2]), (sorted(started), ran[:2])
    # 同一批数据改用正常钩子仍可完成，结果与串行一致
    ok = compute(sheets, parallelism=2)
    assert _report_signature(ok) == _report_signature(full)
    print("test_failure_stops_dispatch_and_raises: 故障单据 %s 后未再派发"
          "（仅初始窗口 %d 项），抛错且不产出半成品；重跑结果与串行一致"
          % (victim, len(started)))


def test_worker_crash_is_reported():
    """子进程被硬杀（os._exit）：转成 ParallelComputeError，不挂死父进程。"""
    sheets = random_sheets(4, n_points=16, n_sheets=60)
    tdir = tempfile.mkdtemp(prefix="datum-trace-")
    compute(sheets, parallelism=3, _hooks={"trace_dir": tdir})
    ran = sorted(f[len("started-"):] for f in os.listdir(tdir))
    assert ran
    try:
        compute(sheets, parallelism=3, _hooks={"crash_sid": ran[0]})
    except ParallelComputeError as exc:
        assert "复算失败" in str(exc)
    else:
        raise AssertionError("子进程崩溃应抛 ParallelComputeError")
    print("test_worker_crash_is_reported: 子进程崩溃被捕获为并行核算失败")


def test_parallelism_config_validation():
    assert resolve_parallelism(1) == 1
    assert resolve_parallelism(6) == 6
    for bad in (0, -2, True, False, "3", 2.5):
        try:
            resolve_parallelism(bad)
        except ValidationError:
            continue
        raise AssertionError("应拒绝并行度 %r" % (bad,))
    os.environ["DATUM_PARALLELISM"] = "5"
    try:
        assert resolve_parallelism() == 5
        os.environ["DATUM_PARALLELISM"] = "abc"
        try:
            resolve_parallelism()
        except ValidationError:
            pass
        else:
            raise AssertionError("非法环境变量应拒绝")
    finally:
        os.environ.pop("DATUM_PARALLELISM", None)
    print("test_parallelism_config_validation: 通过")


def test_real_cpu_speedup_on_multicore():
    """真实 CPU 计算（无注入）在有 ≥4 核配额时加速；配额不足则自动跳过。

    机器核数检测：Linux 读 cgroup v2 cpu.max，否则退回 os.cpu_count()。
    """
    def cpu_budget():
        try:
            with open("/sys/fs/cgroup/cpu.max") as fh:
                quota, period = fh.read().split()
            if quota != "max":
                return int(quota) / int(period)
        except (OSError, ValueError):
            pass
        return os.cpu_count() or 1

    budget = cpu_budget()
    if budget < 4:
        print("test_real_cpu_speedup_on_multicore: CPU 配额 %.1f 核 < 4，跳过"
              % budget)
        return
    sheets = random_sheets(21, n_points=400, n_sheets=4000)
    base = compute(sheets, parallelism=1)
    t0 = time.perf_counter()
    serial = compute(sheets, parallelism=1)
    t_serial = time.perf_counter() - t0
    t0 = time.perf_counter()
    par = compute(sheets, parallelism=4)
    t_par = time.perf_counter() - t0
    assert _report_signature(par) == _report_signature(base)
    assert par.recompute_jobs > 20
    print("test_real_cpu_speedup_on_multicore: %d 项复算，串行 %.2fs，K=4 %.2fs"
          "（%.2fx，CPU 配额 %.1f 核）"
          % (par.recompute_jobs, t_serial, t_par, t_serial / t_par, budget))


if __name__ == "__main__":
    test_random_against_brute_force()
    test_parallel_resurvey_sheets_count_separately()
    test_bridge_detection()
    test_span_threshold_boundary()
    test_contradiction_negative_cycle()
    test_disconnected_pending()
    test_validation_errors()
    test_empty_sheets()
    test_parallel_edges_bridge_chain()
    test_extreme_sheet_witnesses()
    test_parallel_equals_serial_all_k()
    test_actual_parallel_speedup()
    test_out_of_order_merge_equals_serial()
    test_tie_extremum_sheet_stable()
    test_failure_stops_dispatch_and_raises()
    test_worker_crash_is_reported()
    test_parallelism_config_validation()
    test_real_cpu_speedup_on_multicore()
    print("\n全部引擎测试通过。")
