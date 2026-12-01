# -*- coding: utf-8 -*-
"""排期规划器：在安全余量被击穿之前，把所有超龄表清完，业务高峰尽量不动。

窗口规则：
- 夜间 22:00-08:00：不让步紧急速度（aggressive_mbps），全部 worker
- 白天非高峰：2 倍默认限速，温和清理
- 业务高峰 (9-12, 14-18)：不安排手动清理

调度：按各表"剩余 XID 跌破安全余量的截止时间"最早优先 (EDF)。
输出作业段列表 [(表名, 开始, 结束, 速度MB/s, 是否不让步)]，交给
ScheduledStrategy 在仿真引擎里执行，验证可行性。
"""
from .predict import time_to_consume


def plan_window_speed(cfg, t):
    """该时刻排期允许的速度；0 表示高峰不安排。"""
    hour = (cfg.start_hour + t // 3600) % 24
    if cfg.is_peak(hour):
        return 0.0, False
    if hour >= cfg.day_end or hour < cfg.day_start:
        return cfg.aggressive_mbps, True
    return cfg.vac_mbps * 2, False


def make_plan(cfg, tables, horizon_s=4 * 24 * 3600, step=300):
    """tables: engine 里的 Table 字典（取初始状态）。返回 (jobs, report_rows)"""
    # 需要清理的表：年龄超过 freeze_max_age。扫描量加 15% 余量，
    # 吸收仿真步长/窗口对齐造成的段边界误差，避免"差最后一格没扫完"。
    SLACK = 1.15
    pending = {}
    for name, tbl in tables.items():
        if tbl.spec.init_age > cfg.freeze_max_age:
            pending[name] = {"left_mb": tbl.size_mb * SLACK, "size_mb": tbl.size_mb,
                             "init_age": tbl.spec.init_age, "done_at": None,
                             "hot": tbl.hot}
    # 每表的截止时间：剩余 XID 耗尽（该表撞只读线）的时刻
    for name, p in pending.items():
        remaining = cfg.xid_limit_age - p["init_age"]
        p["deadline"] = time_to_consume(cfg, max(0, remaining), 0)

    jobs = []          # (table, seg_start, seg_end, speed, aggressive)
    open_seg = {}      # table -> [seg_start, speed, agg]
    t = 0
    while t < horizon_s and any(p["done_at"] is None for p in pending.values()):
        speed, agg = plan_window_speed(cfg, t)
        active = []
        if speed > 0:
            # 最早截止优先，最多 n_workers 张表同时清；
            # 非紧急窗口按锁等待减速后的有效速度估算（与仿真一致）
            hour = (cfg.start_hour + t // 3600) % 24
            todo = sorted((p for p in pending.items() if p[1]["done_at"] is None),
                          key=lambda kv: kv[1]["deadline"])
            for name, p in todo[:cfg.n_workers]:
                eff = speed if agg else speed * cfg.stall_factor(hour, p["hot"])
                p["left_mb"] -= eff * step
                active.append(name)
                if name in open_seg and open_seg[name][1] != speed:
                    # 窗口切换（夜间紧急<->白天温和）：切分作业段
                    seg_start, sp, ag = open_seg.pop(name)
                    jobs.append((name, seg_start, t, sp, ag))
                if name not in open_seg:
                    open_seg[name] = [t, speed, agg]
                if p["left_mb"] <= 0:
                    p["done_at"] = t + step
        # 关闭不在活动集合里的段
        for name in list(open_seg):
            if name not in active:
                seg_start, sp, ag = open_seg.pop(name)
                jobs.append((name, seg_start, t, sp, ag))
        t += step
    for name, (seg_start, sp, ag) in open_seg.items():
        jobs.append((name, seg_start, t, sp, ag))

    rows = []
    ok = True
    for name, p in sorted(pending.items(), key=lambda kv: kv[1]["deadline"]):
        feasible = p["done_at"] is not None and p["done_at"] <= p["deadline"]
        ok = ok and feasible
        rows.append({"table": name, "size_gb": p["size_mb"] / 1024,
                     "deadline": p["deadline"], "done_at": p["done_at"],
                     "feasible": feasible})
    return sorted(jobs, key=lambda j: (j[1], j[0])), rows, ok
