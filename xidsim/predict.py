# -*- coding: utf-8 -*-
"""解析推演模型：不逐块逐事务仿真，直接用速率函数积分，预测：
- 剩余 XID 随时间的变化 / 离强制只读的倒计时
- 每张表清理完成时刻、清理进度曲线
- 清理完成后年龄回落到的位置

main.py 会把这里的预测和 engine.py 的离散仿真结果对比验证。
"""
from .config import Config


def xids_between(cfg, t0, t1):
    """[t0, t1) 内消耗的 XID 数（按昼夜速率积分）"""
    total = 0.0
    t = t0
    while t < t1:
        hour = (cfg.start_hour + t // 3600) % 24
        # 本速率段结束时刻
        next_change = ((t // 3600) + 1) * 3600
        dt = min(t1, next_change) - t
        total += cfg.rate_at(hour) * dt
        t += dt
    return total


def time_to_consume(cfg, xids, t0):
    """从 t0 起消耗 xids 个事务编号需要多少秒"""
    t = t0
    left = float(xids)
    while left > 0:
        hour = (cfg.start_hour + t // 3600) % 24
        next_change = ((t // 3600) + 1) * 3600
        rate = cfg.rate_at(hour)
        avail = rate * (next_change - t)
        if left <= avail:
            return (t - t0) + left / rate
        left -= avail
        t = next_change
    return t - t0


def predict_readonly_eta(cfg, db_age, t0=0):
    """不做任何清理时，距强制只读还有多少秒"""
    return time_to_consume(cfg, cfg.xid_limit_age - db_age, t0)


def predict_scan_curve(cfg, size_mb, speed_mbps, hot, t0, horizon_s, aggressive=False):
    """预测一张表的清理进度曲线。返回 [(t, 完成比例)]，完成时比例=1.0。
    aggressive=True 表示不让步紧急清理：无视锁等待。"""
    pts = [(t0, 0.0)]
    done = 0.0
    t = t0
    step = 300  # 解析积分步长 5 分钟
    while t < t0 + horizon_s and done < size_mb:
        hour = (cfg.start_hour + t // 3600) % 24
        stall = 1.0 if aggressive else cfg.stall_factor(hour, hot)
        done += speed_mbps * stall * step
        t += step
        pts.append((t, min(1.0, done / size_mb)))
    return pts


def predict_completion(cfg, size_mb, speed_mbps, hot, t0, aggressive=False):
    """预测清理完成所需秒数"""
    pts = predict_scan_curve(cfg, size_mb, speed_mbps, hot, t0,
                             horizon_s=30 * 24 * 3600, aggressive=aggressive)
    if pts[-1][1] < 1.0:
        return None
    return pts[-1][0] - t0


def predict_remaining_curve(cfg, db_age0, t0, horizon_s, step=1800):
    """什么都不管时，剩余 XID 曲线"""
    pts = []
    t = t0
    while t <= t0 + horizon_s:
        consumed = xids_between(cfg, t0, t)
        pts.append((t, cfg.xid_limit_age - db_age0 - consumed))
        t += step
    return pts


def emergency_threshold(cfg, remaining_old_mb, n_workers=None):
    """必须切换为不让步紧急清理的阈值（剩余 XID 数）：
    若按紧急速度清完剩余老数据所需时间内消耗的 XID + 安全余量 >= 当前剩余，
    再不动手就来不及了。"""
    n = n_workers or cfg.n_workers
    t_needed = remaining_old_mb / (cfg.aggressive_mbps * n)
    return cfg.safety_margin + xids_between(cfg, 0, t_needed)


def countdown_text(cfg, db_age, t0=0):
    eta = predict_readonly_eta(cfg, db_age, t0)
    h = eta / 3600.0
    return "%.1f 小时 (%.2f 天)" % (h, h / 24.0)
