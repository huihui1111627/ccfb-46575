# -*- coding: utf-8 -*-
"""全局配置与测试集群数据生成。

模拟 PostgreSQL 事务 ID (XID) 回卷问题：
- XID 年龄 = 当前 XID - relfrozenxid，年龄达到 XID_LIMIT_AGE 时库强制只读
- 后台清理 (autovacuum) 逐块冻结老行，推进 relfrozenxid
"""
from dataclasses import dataclass, field


@dataclass
class Config:
    # ---- XID 空间 ----
    xid_limit_age: int = 2_100_000_000      # 年龄达到此值 -> 强制只读
    safety_margin: int = 150_000_000        # 安全余量：剩余 XID 应始终大于此值
    freeze_min_age: int = 50_000_000        # vacuum_freeze_min_age
    freeze_max_age: int = 400_000_000       # autovacuum_freeze_max_age（触发反回卷清理）

    # ---- 业务负载（XID 消耗速度，个/秒）----
    day_rate: float = 1200.0                # 白天 08:00-22:00
    night_rate: float = 250.0               # 夜间
    day_start: int = 8
    day_end: int = 22
    peak_spans: tuple = ((9, 12), (14, 18))  # 业务高峰，锁竞争最激烈

    # ---- 清理进程 ----
    n_workers: int = 2                      # autovacuum worker 数
    vac_mbps: float = 6.0                   # 默认限速（成本延迟节流）
    aggressive_mbps: float = 60.0           # 紧急/不让步清理速度
    block_mb: int = 256                     # 仿真粒度：一个块组 = 256MB（含 32768 个 8KB 页）

    # ---- 仿真 ----
    tick_s: int = 120                       # 步长（秒）
    start_hour: int = 2                     # 凌晨 2 点收到告警

    # ---- 业务影响模型 ----
    io_capacity_mbps: float = 1200.0        # 存储总带宽，清理 I/O 挤占业务

    def rate_at(self, hour):
        """该小时的 XID 消耗速度（个/秒）"""
        return self.day_rate if self.day_start <= hour < self.day_end else self.night_rate

    def is_peak(self, hour):
        return any(a <= hour < b for a, b in self.peak_spans)

    def stall_factor(self, hour, hot):
        """清理被业务锁/IO 竞争拖慢的比例（1.0 = 不减速）。热表在高峰几乎被挡死。"""
        if self.is_peak(hour):
            return 0.15 if hot else 0.5
        if self.day_start <= hour < self.day_end:
            return 0.8 if hot else 0.9
        return 1.0

    def impact_mult(self, hour):
        """同样清理带宽在不同时间段对业务读写的放大系数"""
        if self.is_peak(hour):
            return 2.5
        if self.day_start <= hour < self.day_end:
            return 1.5
        return 1.0


@dataclass
class TableSpec:
    name: str
    kind: str          # append=只插入流水表  update=频繁更新状态表  mixed=混合
    size_mb: float
    init_age: int      # 初始最老未冻结行的 XID 年龄
    hot: bool = False  # 是否业务热点表（高峰锁竞争严重）
    cold_frac: float = 0.0   # update 表中从不被更新的冷数据块比例
    grow_mb_per_h: float = 0.0  # append 表每小时新增数据量


def make_cluster(cfg):
    """造测试集群：约 40 张表，几张特别大的流水表/状态表，年龄分布含超限大表。"""
    specs = []
    xid_now = 4_000_000_000

    A = cfg.xid_limit_age  # 2.1e9
    # -- 3 张超大只插入流水表：从来没被完整冻结过，是最危险的 --
    specs.append(TableSpec("flow_order_log",   "append", 400*1024, int(A*0.948), hot=True,  grow_mb_per_h=2048))
    specs.append(TableSpec("flow_pay_log",     "append", 320*1024, int(A*0.940), hot=True,  grow_mb_per_h=1536))
    specs.append(TableSpec("flow_msg_log",     "append", 280*1024, int(A*0.930), hot=False, grow_mb_per_h=1024))
    # -- 2 张超大频繁更新状态表：大部分块较新，但有一条从不更新的冷尾巴 --
    specs.append(TableSpec("state_account",    "update", 200*1024, int(A*0.78), hot=True,  cold_frac=0.15))
    specs.append(TableSpec("state_device",     "update", 150*1024, int(A*0.72), hot=False, cold_frac=0.20))
    # -- 10 张中型混合表 --
    import random
    rng = random.Random(42)
    for i in range(10):
        specs.append(TableSpec(
            "biz_mid_%02d" % i, "mixed",
            size_mb=rng.choice([20, 32, 48, 64, 80]) * 1024,
            init_age=int(A * rng.uniform(0.40, 0.90)),
            hot=(i % 3 == 0), cold_frac=0.3))
    # -- 25 张小表 --
    for i in range(25):
        specs.append(TableSpec(
            "biz_small_%02d" % i,
            rng.choice(["append", "update", "mixed"]),
            size_mb=rng.choice([512, 1024, 2048, 4096, 8192]),
            init_age=int(A * rng.uniform(0.10, 0.72)),
            hot=(i % 5 == 0), cold_frac=0.3,
            grow_mb_per_h=64 if i % 4 == 0 else 0))
    return specs, xid_now


def make_long_txns(cfg, xid_now):
    """长事务列表: (开始时的XID, 计划提交时刻[仿真秒], 名称)。
    其中一个已经挂了 3 天没提交——正是它拖着冻结地平线。"""
    per_day = cfg.day_rate * 14 * 3600 + cfg.night_rate * 10 * 3600
    return [
        (int(xid_now - 3.0 * per_day), 60 * 3600, "batch_recon_job(已挂3天)"),
        (int(xid_now - 1.0 * per_day), 30 * 3600, "report_export(已挂1天)"),
        (int(xid_now - 0.3 * per_day), 8 * 3600,  "manual_sql_console"),
    ]
