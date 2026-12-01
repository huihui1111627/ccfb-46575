# -*- coding: utf-8 -*-
"""XID 回卷风险推演工具主程序。

用法: python3 main.py
输出: report.html（图表面板）+ 终端摘要
"""
from xidsim.config import Config, make_cluster, make_long_txns
from xidsim.engine import Sim
from xidsim.scenarios import run_all, DefaultStrategy
from xidsim.schedule import make_plan
from xidsim.predict import (predict_readonly_eta, emergency_threshold,
                            xids_between)
from xidsim.report import build_report, fmt_eta

HORIZON = 4 * 24 * 3600   # 推演 4 天


def build_initial_sim(cfg):
    """构造初始集群（不运行），供排期和预测取初始状态。"""
    specs, xid_now = make_cluster(cfg)
    long_txns = make_long_txns(cfg, xid_now)
    return Sim(cfg, specs, xid_now, long_txns, DefaultStrategy()), xid_now


def validate_against_sim(cfg, sim_s6, jobs, init_tables):
    """解析推演 vs 逐块仿真：各表清理完成时刻 + 整库剩余 XID 曲线。"""
    # 1) 各表完成时刻：按排期段积分有效速度（非紧急段要乘锁等待减速）
    segs = {}
    for name, start, end, speed, agg in jobs:
        segs.setdefault(name, []).append((start, end, speed, agg))
    sim_done = {}
    for t, ev in sim_s6.events:
        if ev.startswith("完成清理 "):
            nm = ev.split(" ")[1]
            sim_done.setdefault(nm, t)
    rows = []
    completions = {}
    for name, ss in sorted(segs.items()):
        tbl = init_tables[name]
        size = tbl.size_mb
        acc, done = 0.0, None
        for start, end, speed, agg in ss:
            # 逐小时积分有效速度
            t = start
            while t < end and acc < size:
                hour = (cfg.start_hour + t // 3600) % 24
                stall = 1.0 if agg else cfg.stall_factor(hour, tbl.hot)
                eff = speed * stall
                nxt = min(end, ((t // 3600) + 1) * 3600)
                need = size - acc
                if eff * (nxt - t) >= need:
                    done = t + need / eff
                    acc = size
                    break
                acc += eff * (nxt - t)
                t = nxt
            if done is not None:
                break
        if done is not None:
            completions[name] = done
        sh = sim_done.get(name)
        rows.append({"table": name,
                     "pred_h": done / 3600 if done else None,
                     "sim_h": sh / 3600 if sh else None,
                     "dev_h": abs(done - sh) / 3600 if (done and sh) else None})
    # 2) 整库剩余 XID 曲线：未完成的表年龄随消耗增长，完成的表回落到 freeze_min_age 附近
    init_ages = {n: t.spec.init_age for n, t in init_tables.items()}
    step = 600
    done_times = sorted(completions.values())
    pred_pts = []
    max_dev, max_dev_pct = 0.0, 0.0
    sim_t = sim_s6.series["t"]
    sim_r = sim_s6.series["remaining"]
    for t in range(0, HORIZON + 1, step):
        consumed = xids_between(cfg, 0, t)
        worst = 0
        for nm, a0 in init_ages.items():
            td = completions.get(nm)
            if td is None or t < td:
                age = a0 + consumed
            else:
                age = cfg.freeze_min_age + xids_between(cfg, td, t)
            worst = max(worst, age)
        rem = cfg.xid_limit_age - worst
        pred_pts.append((t / 3600.0, rem))
        # 与仿真对表：完成时刻附近剩余曲线有跳变，跳过 ±20 分钟窗口
        if any(abs(t - td) < 1200 for td in done_times):
            continue
        for st, sr in zip(sim_t, sim_r):
            if abs(st - t) < step / 2:
                dev = abs(sr - rem)
                if dev > max_dev:
                    max_dev = dev
                    max_dev_pct = dev / max(1.0, abs(sr)) * 100
    return {"tables": rows, "remaining_pred_curve": pred_pts,
            "rem_max_dev": max_dev, "rem_max_dev_pct": max_dev_pct,
            "readonly_pred": predict_readonly_eta(cfg, max(init_ages.values())),
            "readonly_sim": None}  # readonly_sim 由"完全不管"仿真填入


def run_nothing_sim(cfg):
    """完全不管（连自动清理也不生效）的参照仿真，用于验证只读时刻推演。"""
    import copy
    cfg0 = copy.copy(cfg)
    cfg0.n_workers = 0
    specs, xid_now = make_cluster(cfg0)
    sim = Sim(cfg0, specs, xid_now, make_long_txns(cfg0, xid_now), DefaultStrategy())
    sim.run(HORIZON)
    return sim


def main():
    cfg = Config()
    init_sim, xid_now = build_initial_sim(cfg)
    init_tables = init_sim.tables

    print("=" * 64)
    print("XID 回卷风险推演")
    print("当前剩余事务编号: %.2f 亿" % ((cfg.xid_limit_age - init_sim.db_age()) / 1e8))
    eta = predict_readonly_eta(cfg, init_sim.db_age())
    print("不做处理距强制只读: %s" % fmt_eta(eta))

    # 紧急清理阈值
    old_mb = sum(t.size_mb for t in init_tables.values()
                 if t.spec.init_age > cfg.freeze_max_age)
    thr = emergency_threshold(cfg, old_mb)
    print("必须切换不让步紧急清理的阈值: 剩余 %.2f 亿（当前已低于阈值！）" % (thr / 1e8))

    # 排期
    jobs, plan_rows, plan_ok = make_plan(cfg, init_tables, horizon_s=HORIZON)
    print("\n推荐排期: %d 个作业段, 可行性=%s" % (len(jobs), plan_ok))
    for r in plan_rows[:6]:
        print("  %-18s %6.0fGB  截止=%s  清完=%s" %
              (r["table"], r["size_gb"], fmt_eta(r["deadline"]),
               fmt_eta(r["done_at"])))

    # 跑全部场景
    print("\n运行 7 个场景仿真 (4 天, 步长 %ds)..." % cfg.tick_s)
    sims = run_all(horizon_s=HORIZON, jobs=jobs)
    print("\n%-26s %-14s %-14s %-12s %-10s %-10s" %
          ("方案", "是否只读", "剩余最低(亿)", "恢复安全", "白天影响", "高峰影响"))
    for key, (name, sim) in sorted(sims.items()):
        sm = sim.summary()
        ro = "是 @%s" % fmt_eta(sm["readonly_at"]) if sm["readonly_at"] is not None else "否"
        print("%-4s%-22s %-14s %-14.2f %-12s %-10.1f%% %-10.1f%%" %
              (key, name, ro, sm["min_remaining"] / 1e8,
               fmt_eta(sm["safe_at"]) if sm["safe_at"] is not None else "未恢复",
               sm["impact_day_avg"] * 100, sm["impact_peak_max"] * 100))

    # 验证：解析推演 vs 仿真
    validation = validate_against_sim(cfg, sims["S6"][1], jobs, init_tables)
    nothing = run_nothing_sim(cfg)
    validation["readonly_sim"] = nothing.readonly_at
    print("\n验证: 整库剩余XID曲线 推演vs仿真 最大偏差 %.3f 亿 (%.1f%%)" %
          (validation["rem_max_dev"] / 1e8, validation["rem_max_dev_pct"]))
    print("只读时刻(完全不管): 推演=%s  仿真=%s" %
          (fmt_eta(validation["readonly_pred"]), fmt_eta(validation["readonly_sim"])))
    devs = [r["dev_h"] for r in validation["tables"] if r["dev_h"] is not None]
    if devs:
        print("各張表清理完成时刻: 推演vs仿真 最大偏差 %.2f 小时, 平均 %.2f 小时"
              % (max(devs), sum(devs) / len(devs)))

    emergency_info = {"threshold": thr, "old_mb": old_mb}
    build_report("report.html", cfg, sims, jobs, plan_rows, plan_ok,
                 validation, emergency_info, xid_now)
    print("\n报告已生成: report.html")


if __name__ == "__main__":
    main()
