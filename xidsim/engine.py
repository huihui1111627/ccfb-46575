# -*- coding: utf-8 -*-
"""逐事务、逐块的离散仿真引擎。

每个仿真步 (tick)：
1. 按白天/晚上不同速度消耗 XID
2. 业务负载：流水表追加新块；状态表随机更新块（块上最老 XID 随之前移）
3. 长事务推进/提交，决定冻结地平线 horizon
4. 清理 worker 逐块扫描冻结：被锁挡住(stall)、被地平线拖住(cutoff)、被限速
5. 记录指标：每表年龄、剩余 XID、清理进度、业务影响
"""
import math
import numpy as np

FROZEN = -1


class Table:
    def __init__(self, spec, cfg, xid_now, rng):
        self.spec = spec
        self.name = spec.name
        self.kind = spec.kind
        self.hot = spec.hot
        self.n_blocks = max(1, int(math.ceil(spec.size_mb / cfg.block_mb)))
        self.block_mb = cfg.block_mb
        self.oldest = np.empty(self.n_blocks, dtype=np.int64)
        old_xid = xid_now - spec.init_age
        if spec.kind == "append":
            # 流水表：块按写入时间排列，最老的块最老
            self.oldest[:] = np.linspace(old_xid, xid_now - 1, self.n_blocks).astype(np.int64)
            self.cold_mask = np.zeros(self.n_blocks, dtype=bool)
        else:
            # 更新/混合表：冷块保持老 XID，热块较新
            n_cold = int(self.n_blocks * spec.cold_frac)
            self.cold_mask = np.zeros(self.n_blocks, dtype=bool)
            self.cold_mask[:n_cold] = True
            rng.shuffle(self.cold_mask)
            hot_age = (rng.random(self.n_blocks) * 0.05 + 0.001) * spec.init_age
            self.oldest[:] = np.where(self.cold_mask, old_xid,
                                      xid_now - hot_age.astype(np.int64))
        self.relfrozenxid = int(self.oldest.min())
        # 清理扫描状态
        self.scan_mb = 0.0
        self.scanning = False
        self.passes_done = 0
        self.grow_acc = 0.0

    @property
    def size_mb(self):
        return self.n_blocks * self.block_mb

    def age(self, xid_now):
        return xid_now - self.relfrozenxid

    def frozen_frac(self):
        return float((self.oldest == FROZEN).mean())

    def touch_updates(self, xid_now, tick_s, rng):
        """业务更新：热块被随机命中，块上最老 XID 前移。冷块永远不被更新。"""
        if self.kind == "append":
            return
        hot_idx = np.nonzero(~self.cold_mask & (self.oldest != FROZEN))[0]
        if hot_idx.size == 0:
            return
        half_life_s = 12 * 3600.0
        p = 1.0 - 0.5 ** (tick_s / half_life_s)
        hit = hot_idx[rng.random(hot_idx.size) < p]
        if hit.size:
            self.oldest[hit] = (self.oldest[hit] + (xid_now - self.oldest[hit]) // 2)

    def grow(self, xid_now, tick_s):
        """流水表追加新块"""
        rate = self.spec.grow_mb_per_h / 3600.0
        if rate <= 0:
            return
        self.grow_acc += rate * tick_s
        n_new = int(self.grow_acc // self.block_mb)
        if n_new > 0:
            self.grow_acc -= n_new * self.block_mb
            self.oldest = np.concatenate([self.oldest,
                                          np.full(n_new, xid_now, dtype=np.int64)])
            self.cold_mask = np.concatenate([self.cold_mask, np.zeros(n_new, bool)])
            self.n_blocks += n_new

    def scan_advance(self, mb, cutoff):
        """清理推进 mb 兆字节，冻结 cutoff 之前的块。返回是否完成整表扫描。"""
        start_blk = int(self.scan_mb // self.block_mb)
        self.scan_mb += mb
        end_blk = min(int(self.scan_mb // self.block_mb), self.n_blocks)
        if end_blk > start_blk:
            seg = self.oldest[start_blk:end_blk]
            seg[(seg != FROZEN) & (seg < cutoff)] = FROZEN
        if self.scan_mb >= self.n_blocks * self.block_mb:
            unfrozen = self.oldest[self.oldest != FROZEN]
            self.relfrozenxid = int(unfrozen.min()) if unfrozen.size else int(cutoff)
            self.scanning = False
            self.scan_mb = 0.0
            self.passes_done += 1
            return True
        return False


class Strategy:
    """清理策略接口：决定 worker 清哪张表、用多快速度、是否不让步。"""
    name = "base"

    def pick_table(self, sim, busy):
        """默认：反回卷清理，年龄超过 freeze_max_age 的表里选最老的。"""
        cands = [t for t in sim.tables.values()
                 if not t.scanning and t.name not in busy
                 and t.age(sim.xid) > sim.cfg.freeze_max_age]
        if not cands:
            return None
        return max(cands, key=lambda t: t.age(sim.xid))

    def speed_for(self, sim, table):
        return sim.cfg.vac_mbps

    def is_aggressive(self, sim, table):
        return False

    def continue_table(self, sim, table):
        """是否继续清这张扫了一半的表（排期策略在高峰会暂停）。"""
        return True

    #: 是否允许多个 worker 集中清同一张表（共享扫描进度）
    shared_scan = False


class Sim:
    def __init__(self, cfg, specs, xid_now, long_txns, strategy, seed=7):
        self.cfg = cfg
        self.xid = xid_now
        self.t = 0
        self.strategy = strategy
        rng = np.random.default_rng(seed)
        self.rng = rng
        self.tables = {}
        for spec in specs:
            self.tables[spec.name] = Table(spec, cfg, xid_now, rng)
        # 长事务: [start_xid, commit_t, name]
        self.long_txns = [list(tx) for tx in long_txns]
        self.killed_txns = []
        self.readonly_at = None
        # 记录序列
        self.series = {"t": [], "remaining": [], "db_age": [], "impact": [],
                       "horizon_age": [], "ages": {s.name: [] for s in specs},
                       "frozen": {s.name: [] for s in specs}}
        self.impact_day_acc = [0.0, 0]   # 白天业务影响累计
        self.impact_peak_max = 0.0
        self.events = []

    # ---- 派生状态 ----
    def hour(self):
        return (self.cfg.start_hour + self.t // 3600) % 24

    def horizon(self):
        """冻结地平线：最老活跃事务的 xmin"""
        h = self.xid - 1000
        for start_xid, commit_t, _name in self.long_txns:
            if self.t < commit_t:
                h = min(h, start_xid)
        return h

    def cutoff(self):
        return min(self.xid - self.cfg.freeze_min_age, self.horizon())

    def db_age(self):
        return max(t.age(self.xid) for t in self.tables.values())

    def remaining(self):
        return self.cfg.xid_limit_age - self.db_age()

    def kill_long_txns(self, min_age_xid):
        now_h = self.horizon()
        for tx in list(self.long_txns):
            if self.xid - tx[0] >= min_age_xid and self.t < tx[1]:
                self.long_txns.remove(tx)
                self.killed_txns.append((self.t, tx[2]))
                self.events.append((self.t, "杀掉长事务 %s" % tx[2]))

    # ---- 主循环 ----
    def run(self, horizon_s, record_every=5):
        cfg = self.cfg
        n_ticks = int(horizon_s // cfg.tick_s)
        for i in range(n_ticks):
            if self.readonly_at is not None:
                break
            self.step()
            if i % record_every == 0:
                self.record()
        self.record()
        return self

    def step(self):
        cfg = self.cfg
        tick = cfg.tick_s
        hour = self.hour()
        # 1. XID 消耗
        self.xid += int(cfg.rate_at(hour) * tick)
        # 2. 业务负载
        for tbl in self.tables.values():
            tbl.touch_updates(self.xid, tick, self.rng)
            tbl.grow(self.xid, tick)
        # 3. 长事务自然提交
        for tx in list(self.long_txns):
            if self.t >= tx[1]:
                self.long_txns.remove(tx)
                self.events.append((self.t, "长事务 %s 自然提交" % tx[2]))
        # 4. 策略钩子（杀长事务、改参数、紧急模式等）
        if hasattr(self.strategy, "on_tick"):
            self.strategy.on_tick(self)
        # 5. 清理 worker
        cutoff = self.cutoff()
        active_mbps = 0.0
        busy = set()
        # 策略不再想继续的半扫表：暂停（保留进度），让出 worker
        for t in self.tables.values():
            if t.scanning and not self.strategy.continue_table(self, t):
                t.scanning = False
        for _w in range(cfg.n_workers):
            # 找当前这个 worker 正在清的表（简化：每表一个扫描位，worker 可抢占式继续）
            tbl = None
            for t in self.tables.values():
                if t.scanning and (t.name not in busy or self.strategy.shared_scan):
                    tbl = t
                    break
            if tbl is None:
                tbl = self.strategy.pick_table(self, busy)
                if tbl is not None:
                    tbl.scanning = True
            if tbl is None:
                continue
            busy.add(tbl.name)
            aggressive = self.strategy.is_aggressive(self, tbl)
            base = self.strategy.speed_for(self, tbl)
            stall = 1.0 if aggressive else cfg.stall_factor(hour, tbl.hot)
            speed = base * stall
            active_mbps += speed
            done = tbl.scan_advance(speed * tick, cutoff)
            if done:
                self.events.append((self.t, "完成清理 %s (pass %d)" % (tbl.name, tbl.passes_done)))
        # 6. 业务影响
        impact = active_mbps / cfg.io_capacity_mbps * cfg.impact_mult(hour)
        if cfg.day_start <= hour < cfg.day_end:
            self.impact_day_acc[0] += impact
            self.impact_day_acc[1] += 1
        if cfg.is_peak(hour):
            self.impact_peak_max = max(self.impact_peak_max, impact)
        self._impact = impact
        # 7. 强制只读判定
        if self.remaining() <= 0:
            self.readonly_at = self.t
            self.events.append((self.t, "!!! 事务编号耗尽，数据库强制只读 !!!"))
        self.t += tick

    def record(self):
        s = self.series
        s["t"].append(self.t)
        s["remaining"].append(self.remaining())
        s["db_age"].append(self.db_age())
        s["impact"].append(getattr(self, "_impact", 0.0))
        s["horizon_age"].append(self.xid - self.horizon())
        for name, tbl in self.tables.items():
            s["ages"][name].append(tbl.age(self.xid))
            s["frozen"][name].append(tbl.frozen_frac())

    # ---- 汇总指标 ----
    def summary(self):
        s = self.series
        day_avg = (self.impact_day_acc[0] / self.impact_day_acc[1]
                   if self.impact_day_acc[1] else 0.0)
        safe_t = None
        for t, r in zip(s["t"], s["remaining"]):
            if r >= self.cfg.safety_margin:
                safe_t = t
                break
        return {
            "readonly_at": self.readonly_at,
            "min_remaining": min(s["remaining"]) if s["remaining"] else 0,
            "safe_at": safe_t,
            "impact_day_avg": day_avg,
            "impact_peak_max": self.impact_peak_max,
            "events": self.events,
        }
