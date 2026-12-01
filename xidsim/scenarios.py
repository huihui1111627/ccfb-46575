# -*- coding: utf-8 -*-
"""处理方案（场景）定义与批量运行。

S0 基线：什么都不管，只靠默认限速的自动清理
S1 杀掉长事务
S2 调高清理速度 4 倍
S3 按危险程度排优先级手动清
S4 拆分大表为分区，并行清理
S5 剩余低于阈值时切换不让步的紧急清理
S6 推荐排期（schedule.py 生成的计划：杀长事务+夜间紧急速度+错峰）
"""
import copy
from . import engine
from .engine import Strategy, Sim
from .config import Config, make_cluster, make_long_txns
from .predict import emergency_threshold


class DefaultStrategy(Strategy):
    name = "S0 默认清理(基线)"


class KillTxnStrategy(Strategy):
    name = "S1 杀掉长事务"
    def __init__(self, kill_at=3600):
        self.kill_at = kill_at
        self.done = False
    def on_tick(self, sim):
        if not self.done and sim.t >= self.kill_at:
            sim.kill_long_txns(min_age_xid=int(0.5 * 69_500_000))
            self.done = True


class FastVacuumStrategy(Strategy):
    name = "S2 清理提速4倍"
    def speed_for(self, sim, table):
        return sim.cfg.vac_mbps * 4


class PriorityStrategy(Strategy):
    """按危险程度排优先级：所有 worker 集中清最危险的表（撞线最早），
    一张清完再下一张，而不是默认的多表分散并行。"""
    name = "S3 先清最危险的表"
    shared_scan = True
    def pick_table(self, sim, busy):
        cands = [t for t in sim.tables.values()
                 if t.name not in busy
                 and t.age(sim.xid) > sim.cfg.freeze_max_age]
        if not cands:
            return None
        # 最危险 = 年龄最大（撞线最早），同年龄取小的先清完
        tgt = max(cands, key=lambda t: (t.age(sim.xid), -t.size_mb))
        return tgt


class PartitionStrategy(Strategy):
    """把大表拆成 64GB 分区：每张分区独立推进 relfrozenxid，可并行清。"""
    name = "S4 拆分大表并行清"
    def __init__(self, split_at=1800, part_mb=64 * 1024):
        self.split_at = split_at
        self.part_mb = part_mb
        self.done = False
    def on_tick(self, sim):
        if self.done or sim.t < self.split_at:
            return
        self.done = True
        new_tables = {}
        for name, tbl in list(sim.tables.items()):
            if tbl.size_mb < self.part_mb * 1.5:
                continue
            n_parts = max(2, int(tbl.size_mb // self.part_mb))
            per = tbl.n_blocks // n_parts
            for i in range(n_parts):
                lo, hi = i * per, (i + 1) * per if i < n_parts - 1 else tbl.n_blocks
                part = copy.copy(tbl)
                part.spec = copy.copy(tbl.spec)
                part.spec.grow_mb_per_h = tbl.spec.grow_mb_per_h / n_parts
                part.name = "%s_p%d" % (name, i)
                part.oldest = tbl.oldest[lo:hi].copy()
                part.cold_mask = tbl.cold_mask[lo:hi].copy()
                part.n_blocks = hi - lo
                part.relfrozenxid = int(part.oldest[part.oldest != engine.FROZEN].min()) \
                    if (part.oldest != engine.FROZEN).any() else tbl.relfrozenxid
                part.scan_mb = 0.0
                part.scanning = False
                new_tables[part.name] = part
            del sim.tables[name]
            sim.events.append((sim.t, "拆分大表 %s -> %d 个分区(短暂锁表)" % (name, n_parts)))
            pad = len(sim.series["t"])
            for pname in new_tables:
                # 曲线对齐：拆分前的历史用父表当前值补齐
                sim.series["ages"][pname] = [sim.xid - new_tables[pname].relfrozenxid] * pad
                sim.series["frozen"][pname] = [new_tables[pname].frozen_frac()] * pad
        sim.tables.update(new_tables)
        sim.cfg.n_workers += 2   # 分区后 autovacuum 可并行度提高


class EmergencyStrategy(Strategy):
    """剩余 XID 低于阈值 -> 全部 worker 切换不让步紧急清理。"""
    name = "S5 紧急清理(阈值触发)"
    def __init__(self):
        self.threshold = None
        self.triggered_at = None
    def on_tick(self, sim):
        if self.threshold is None:
            old_mb = sum(t.size_mb * (1 - t.frozen_frac())
                         for t in sim.tables.values()
                         if t.age(sim.xid) > sim.cfg.freeze_max_age)
            self.threshold = emergency_threshold(sim.cfg, old_mb)
        if self.triggered_at is None and sim.remaining() < self.threshold:
            self.triggered_at = sim.t
            sim.events.append((sim.t, "剩余低于阈值 %.2f 亿，切换不让步紧急清理"
                               % (self.threshold / 1e8)))
    def is_aggressive(self, sim, table):
        return self.triggered_at is not None
    def speed_for(self, sim, table):
        return sim.cfg.aggressive_mbps if self.triggered_at is not None else sim.cfg.vac_mbps


class ScheduledStrategy(Strategy):
    """按 schedule.py 生成的排期执行：jobs = [(table, start, end, speed, aggressive)]"""
    name = "S6 推荐排期"
    def __init__(self, jobs, kill_at=600):
        self.jobs = jobs
        self.kill_at = kill_at
        self.killed = False
    def on_tick(self, sim):
        if not self.killed and sim.t >= self.kill_at:
            sim.kill_long_txns(min_age_xid=1)
            self.killed = True
    def _active_job(self, sim, table_name):
        for tbl_name, start, end, speed, agg in self.jobs:
            if tbl_name == table_name and start <= sim.t < end:
                return speed, agg
        return None
    def continue_table(self, sim, table):
        # 高峰/窗口外暂停半扫的表，高峰尽量不动
        return self._active_job(sim, table.name) is not None
    def pick_table(self, sim, busy):
        for tbl_name, start, end, speed, agg in self.jobs:
            if start <= sim.t < end and tbl_name not in busy:
                t = sim.tables.get(tbl_name)
                if t is not None and not t.scanning and t.relfrozenxid < sim.cutoff():
                    return t
        return None
    def speed_for(self, sim, table):
        j = self._active_job(sim, table.name)
        return j[0] if j else sim.cfg.vac_mbps
    def is_aggressive(self, sim, table):
        j = self._active_job(sim, table.name)
        return bool(j and j[1])


SCENARIOS = [
    ("S0", "默认清理(基线)", lambda: DefaultStrategy()),
    ("S1", "杀掉长事务", lambda: KillTxnStrategy()),
    ("S2", "清理提速4倍", lambda: FastVacuumStrategy()),
    ("S3", "先清最危险的表", lambda: PriorityStrategy()),
    ("S4", "拆分大表并行清", lambda: PartitionStrategy()),
    ("S5", "紧急清理(阈值触发)", lambda: EmergencyStrategy()),
]


def run_scenario(key, cfg=None, horizon_s=4 * 24 * 3600, jobs=None):
    cfg = cfg or Config()
    specs, xid_now = make_cluster(cfg)
    long_txns = make_long_txns(cfg, xid_now)
    if key == "S6":
        strategy = ScheduledStrategy(jobs or [])
    else:
        strategy = dict((k, f) for k, _n, f in SCENARIOS)[key]()
    sim = Sim(cfg, specs, xid_now, long_txns, strategy)
    sim.run(horizon_s)
    return sim


def run_all(horizon_s=4 * 24 * 3600, jobs=None):
    out = {}
    for key, name, _f in SCENARIOS:
        out[key] = (name, run_scenario(key, horizon_s=horizon_s))
    out["S6"] = ("推荐排期(组合方案)", run_scenario("S6", horizon_s=horizon_s, jobs=jobs))
    return out
