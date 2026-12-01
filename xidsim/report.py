# -*- coding: utf-8 -*-
"""生成单文件 HTML 报告（内嵌 SVG，无外部依赖）。"""
import html

COLORS = ["#e6194b", "#3cb44b", "#4363d8", "#f58231", "#911eb4", "#42d4f4",
          "#f032e6", "#bfef45", "#469990", "#9A6324", "#800000", "#000075",
          "#aaffc3", "#dcbeff", "#808000"]


def _fmt_xid(v):
    if abs(v) >= 1e8:
        return "%.1f亿" % (v / 1e8)
    if abs(v) >= 1e4:
        return "%.0f万" % (v / 1e4)
    return "%.0f" % v


def _fmt_hour(h):
    d = int(h // 24)
    hh = h % 24
    return "第%d天%02d:00" % (d + 1, hh) if d else "%02d:00" % hh


def line_chart(series, w=860, h=300, y_fmt=_fmt_xid, hlines=(), x_max=None,
               y_label="", y_min=None, y_max=None):
    """series: [(label, color, [(t_hours, y), ...])]  hlines: [(y, label, color)]"""
    pad_l, pad_r, pad_t, pad_b = 64, 12, 18, 34
    xs = [x for _l, _c, pts in series for x, _y in pts]
    ys = [y for _l, _c, pts in series for _x, y in pts]
    if not xs or not ys:
        return ""
    x0, x1 = 0, x_max or max(xs)
    y0 = min(ys + [y for y, _l, _c in hlines]) if y_min is None else y_min
    y1 = max(ys + [y for y, _l, _c in hlines]) if y_max is None else y_max
    if y1 <= y0:
        y1 = y0 + 1
    span = y1 - y0
    y0 -= span * 0.06
    y1 += span * 0.06

    def X(x):
        return pad_l + (x - x0) / (x1 - x0) * (w - pad_l - pad_r)

    def Y(y):
        return pad_t + (1 - (y - y0) / (y1 - y0)) * (h - pad_t - pad_b)

    out = ['<svg width="%d" height="%d" viewBox="0 0 %d %d" '
           'xmlns="http://www.w3.org/2000/svg">' % (w, h, w, h)]
    out.append('<rect width="%d" height="%d" fill="#111418"/>' % (w, h))
    # 网格与坐标
    for i in range(6):
        yy = y0 + (y1 - y0) * i / 5
        out.append('<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" stroke="#2a2f36"/>'
                   % (pad_l, Y(yy), w - pad_r, Y(yy)))
        out.append('<text x="%d" y="%.1f" fill="#8b949e" font-size="11" '
                   'text-anchor="end">%s</text>' % (pad_l - 6, Y(yy) + 4, y_fmt(yy)))
    x_step = 6 if x1 <= 48 else 12
    xx = 0
    while xx <= x1:
        out.append('<text x="%.1f" y="%d" fill="#8b949e" font-size="11" '
                   'text-anchor="middle">%s</text>' % (X(xx), h - 14, _fmt_hour(xx)))
        xx += x_step
    out.append('<text x="%d" y="%d" fill="#8b949e" font-size="11">%s</text>'
               % (pad_l, 12, html.escape(y_label)))
    for y, lab, color in hlines:
        out.append('<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" stroke="%s" '
                   'stroke-dasharray="6,4" stroke-width="1.5"/>'
                   % (pad_l, Y(y), w - pad_r, Y(y), color))
        out.append('<text x="%d" y="%.1f" fill="%s" font-size="11">%s</text>'
                   % (pad_l + 4, Y(y) - 4, color, html.escape(lab)))
    for lab, color, pts in series:
        d = " ".join("%.1f,%.1f" % (X(x), Y(y)) for x, y in pts)
        out.append('<polyline points="%s" fill="none" stroke="%s" '
                   'stroke-width="1.8"/>' % (d, color))
    # 图例
    lx = pad_l + 8
    ly = h - 4
    for lab, color, _pts in series:
        out.append('<rect x="%d" y="%d" width="10" height="10" fill="%s"/>'
                   % (lx, ly - 9, color))
        out.append('<text x="%d" y="%d" fill="#c9d1d9" font-size="11">%s</text>'
                   % (lx + 14, ly, html.escape(lab)))
        lx += 22 + len(lab) * 12
    out.append('</svg>')
    return "".join(out)


def gantt(jobs, rows, cfg, w=860, row_h=22):
    """排期甘特图"""
    names = [r["table"] for r in rows]
    if not names:
        return ""
    h = 40 + row_h * len(names)
    x1 = max(j[2] for j in jobs) / 3600.0
    pad_l = 150

    def X(t_hours):
        return pad_l + t_hours / x1 * (w - pad_l - 20)

    out = ['<svg width="%d" height="%d" xmlns="http://www.w3.org/2000/svg">' % (w, h)]
    out.append('<rect width="%d" height="%d" fill="#111418"/>' % (w, h))
    # 高峰时段阴影
    t = 0
    while t < x1 * 3600:
        hour = (cfg.start_hour + t // 3600) % 24
        if cfg.is_peak(hour):
            out.append('<rect x="%.1f" y="20" width="%.1f" height="%d" '
                       'fill="#3d2b2b" opacity="0.6"/>'
                       % (X(t / 3600), X((t + 3600) / 3600) - X(t / 3600), h - 30))
        t += 3600
    for i, name in enumerate(names):
        y = 24 + i * row_h
        out.append('<text x="%d" y="%d" fill="#c9d1d9" font-size="11" '
                   'text-anchor="end">%s</text>' % (pad_l - 6, y + 11, html.escape(name)))
        out.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="#2a2f36"/>'
                   % (pad_l, y + row_h - 4, w - 20, y + row_h - 4))
    for name, start, end, speed, agg in jobs:
        if name not in names:
            continue
        i = names.index(name)
        y = 24 + i * row_h
        color = "#e6194b" if agg else "#3cb44b"
        out.append('<rect x="%.1f" y="%d" width="%.1f" height="%d" fill="%s">'
                   '<title>%s %.0fMB/s %s</title></rect>'
                   % (X(start / 3600), y + 3, max(1.5, X(end / 3600) - X(start / 3600)),
                      row_h - 8, color, name, speed,
                      "不让步" if agg else "温和"))
    out.append('<text x="%d" y="14" fill="#8b949e" font-size="11">'
               '红=夜间不让步清理 绿=白天温和清理 灰底=业务高峰(不安排)</text>' % pad_l)
    out.append('</svg>')
    return "".join(out)


def _hours(t):
    return [x / 3600.0 for x in t]


def _td(a, b):
    return abs(a - b) / 3600.0


def fmt_eta(t):
    if t is None:
        return "—"
    return "%.1f 小时" % (t / 3600.0)


def build_report(path, cfg, sims, jobs, plan_rows, plan_ok, validation,
                 emergency_info, xid_now):
    s0 = sims["S0"][1]
    s6 = sims["S6"][1]
    rem0 = s0.remaining()
    parts = []
    parts.append("""<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<title>XID 回卷风险推演报告</title><style>
body{background:#0d1117;color:#c9d1d9;font-family:-apple-system,"PingFang SC",sans-serif;
margin:0;padding:24px;max-width:920px}
h1{font-size:22px}h2{font-size:17px;margin-top:36px;border-left:4px solid #4363d8;
padding-left:8px}
table{border-collapse:collapse;margin:12px 0;font-size:13px}
td,th{border:1px solid #30363d;padding:5px 10px;text-align:right}
th{background:#161b22}td.l,th.l{text-align:left}
.bad{color:#e6194b;font-weight:bold}.good{color:#3cb44b;font-weight:bold}
.warn{color:#f58231}.card{display:inline-block;background:#161b22;border:1px solid
#30363d;border-radius:8px;padding:14px 22px;margin:6px 8px 6px 0}
.card .num{font-size:26px;font-weight:bold}.card .lab{font-size:12px;color:#8b949e}
.note{color:#8b949e;font-size:12px}
</style></head><body>""")
    parts.append("<h1>主库事务编号（XID）回卷风险推演报告</h1>")
    parts.append('<p class="note">仿真起点：凌晨 %02d:00 告警，当前 XID=%s，'
                 '整库最老年龄 %.2f 亿，剩余 %.2f 亿个事务编号。</p>'
                 % (cfg.start_hour, format(xid_now, ","),
                    s0.db_age() / 1e8, rem0 / 1e8))

    # ---- 概览卡片 ----
    from .predict import predict_readonly_eta, countdown_text
    eta0 = predict_readonly_eta(cfg, s0.db_age())
    parts.append("<h2>当前状况</h2>")
    parts.append('<div class="card"><div class="num bad">%.2f 亿</div>'
                 '<div class="lab">剩余事务编号</div></div>' % (rem0 / 1e8))
    parts.append('<div class="card"><div class="num bad">%s</div>'
                 '<div class="lab">不做处理，距强制只读</div></div>'
                 % countdown_text(cfg, s0.db_age()))
    parts.append('<div class="card"><div class="num warn">%.2f 亿</div>'
                 '<div class="lab">安全余量红线</div></div>'
                 % (cfg.safety_margin / 1e8))
    parts.append('<div class="card"><div class="num">%d 张</div>'
                 '<div class="lab">年龄超过 %.0f 亿需清理的表</div></div>'
                 % (sum(1 for t in s0.tables.values()
                        if t.age(s0.xid) > cfg.freeze_max_age),
                    cfg.freeze_max_age / 1e8))
    parts.append('<p>必须切换不让步紧急清理的阈值：剩余降至 '
                 '<b class="warn">%.2f 亿</b> 时（按紧急速度 %0.fMB/s×%d 清完剩余 '
                 '%.0fGB 老数据所需时间内的 XID 消耗 + 安全余量推算）。</p>'
                 % (emergency_info["threshold"] / 1e8, cfg.aggressive_mbps,
                    cfg.n_workers, emergency_info["old_mb"] / 1024))

    # ---- 剩余 XID 曲线（所有场景）----
    parts.append("<h2>1. 剩余事务编号曲线：各方案对比</h2>")
    series = []
    for i, (key, (name, sim)) in enumerate(sorted(sims.items())):
        pts = list(zip(_hours(sim.series["t"]), sim.series["remaining"]))
        series.append(("%s %s" % (key, name), COLORS[i % len(COLORS)], pts))
    parts.append(line_chart(
        series, y_label="剩余 XID",
        hlines=[(0, "强制只读", "#e6194b"),
                (cfg.safety_margin, "安全余量 %.1f亿" % (cfg.safety_margin / 1e8),
                 "#f58231")]))

    # ---- 场景对比表 ----
    parts.append("<h2>2. 方案对比</h2><table><tr>"
                 "<th class='l'>方案</th><th>是否只读</th><th>剩余最低点</th>"
                 "<th>恢复安全余量</th><th>白天平均影响</th><th>高峰最大影响</th></tr>")
    for key, (name, sim) in sorted(sims.items()):
        sm = sim.summary()
        ro = ('<span class="bad">是 @%s</span>' % fmt_eta(sm["readonly_at"])
              if sm["readonly_at"] is not None else '<span class="good">否</span>')
        safe = fmt_eta(sm["safe_at"]) if sm["safe_at"] is not None \
            else '<span class="bad">未能恢复</span>'
        parts.append("<tr><td class='l'>%s %s</td><td>%s</td><td>%.2f 亿</td>"
                     "<td>%s</td><td>%.1f%%</td><td>%.1f%%</td></tr>"
                     % (key, name, ro, sm["min_remaining"] / 1e8, safe,
                        sm["impact_day_avg"] * 100, sm["impact_peak_max"] * 100))
    parts.append("</table><p class='note'>影响 = 清理 I/O 占存储带宽比例 × "
                 "时段放大系数（高峰×2.5 白天×1.5 夜间×1.0）。</p>")

    # ---- 每表年龄曲线 ----
    parts.append("<h2>3. 每张表的年龄曲线（基线 vs 推荐排期）</h2>")
    top = sorted(s0.tables.values(), key=lambda t: -t.spec.init_age)[:12]
    for label, sim in (("基线：默认清理", s0), ("推荐排期", s6)):
        series = []
        for i, tbl in enumerate(top):
            nm = tbl.name if tbl.name in sim.series["ages"] else None
            if nm is None:   # 被拆分的大表：画它的第一个分区
                cands = [k for k in sim.series["ages"] if k.startswith(tbl.name + "_p")]
                nm = sorted(cands)[0] if cands else None
            if nm is None:
                continue
            pts = list(zip(_hours(sim.series["t"]), sim.series["ages"][nm]))
            series.append((nm, COLORS[i % len(COLORS)], pts))
        parts.append("<h3>%s</h3>" % label)
        parts.append(line_chart(series, y_label="年龄(XID)",
                                hlines=[(cfg.xid_limit_age, "只读线", "#e6194b"),
                                        (cfg.xid_limit_age - cfg.safety_margin,
                                         "安全线", "#f58231")]))

    # ---- 清理进度 ----
    parts.append("<h2>4. 推荐排期下的清理进度（冻结比例）</h2>")
    series = []
    for i, tbl in enumerate(top[:8]):
        nm = tbl.name if tbl.name in s6.series["frozen"] else None
        if nm is None:
            cands = [k for k in s6.series["frozen"] if k.startswith(tbl.name + "_p")]
            nm = sorted(cands)[0] if cands else None
        if nm is None:
            continue
        pts = list(zip(_hours(s6.series["t"]), s6.series["frozen"][nm]))
        series.append((nm, COLORS[i % len(COLORS)], pts))
    parts.append(line_chart(series, y_fmt=lambda v: "%.0f%%" % (v * 100),
                            y_label="已冻结块比例", y_min=0, y_max=1.0))

    # ---- 业务影响 ----
    parts.append("<h2>5. 清理对业务读写的影响（推荐排期 vs 紧急清理）</h2>")
    series = []
    for i, key in enumerate(("S6", "S5", "S2")):
        name, sim = sims[key]
        pts = list(zip(_hours(sim.series["t"]), sim.series["impact"]))
        series.append(("%s %s" % (key, name), COLORS[i], pts))
    parts.append(line_chart(series, y_fmt=lambda v: "%.0f%%" % (v * 100),
                            y_label="业务读写变慢", y_min=0))

    # ---- 预测 vs 仿真 ----
    parts.append("<h2>6. 解析推演 vs 逐事务逐块仿真（验证）</h2>")
    parts.append("<p class='note'>解析推演直接用速率函数积分，不逐块执行；"
                 "下表为两者对同一方案（推荐排期）的预测对比。</p>")
    parts.append("<table><tr><th class='l'>表</th><th>推演完成时刻(h)</th>"
                 "<th>仿真完成时刻(h)</th><th>偏差</th></tr>")
    for row in validation["tables"]:
        dev = row["dev_h"]
        cls = "good" if dev is not None and dev < 1.0 else "warn"
        parts.append("<tr><td class='l'>%s</td><td>%s</td><td>%s</td>"
                     "<td class='%s'>%s</td></tr>"
                     % (row["table"],
                        "%.1f" % row["pred_h"] if row["pred_h"] is not None else "—",
                        "%.1f" % row["sim_h"] if row["sim_h"] is not None else "—",
                        cls, ("%.2f h" % dev) if dev is not None else "—"))
    parts.append("</table>")
    parts.append("<p>整库剩余 XID 曲线最大偏差：<b class='good'>%.2f 亿（%.1f%%）</b>"
                 "（完成时刻跳变点附近 ±20 分钟不计）；"
                 "完全不管时的只读时刻：推演 %s，仿真 %s。</p>"
                 % (validation["rem_max_dev"] / 1e8, validation["rem_max_dev_pct"],
                    fmt_eta(validation["readonly_pred"]),
                    fmt_eta(validation["readonly_sim"])))
    pts_pred = validation["remaining_pred_curve"]
    pts_sim = list(zip(_hours(s6.series["t"]), s6.series["remaining"]))
    parts.append(line_chart([("解析推演", "#f58231", pts_pred),
                             ("逐块仿真", "#42d4f4", pts_sim)],
                            y_label="剩余 XID",
                            hlines=[(cfg.safety_margin, "安全余量", "#f58231")]))

    # ---- 排期 ----
    parts.append("<h2>7. 推荐排期（业务高峰不安排清理）</h2>")
    parts.append("<p>可行性：<b class='%s'>%s</b>（所有表在撞只读线之前清完；"
                 "安全余量当前已被击穿，目标是尽快恢复到 %.1f 亿以上）</p>"
                 % ("good" if plan_ok else "bad",
                    "可行" if plan_ok else "不可行，需要更多 worker 或更高速度",
                    cfg.safety_margin / 1e8))
    parts.append(gantt(jobs, plan_rows, cfg))
    parts.append("<table><tr><th class='l'>表</th><th>大小</th>"
                 "<th>撞只读线截止</th><th>计划清完</th><th>是否来得及</th></tr>")
    for r in plan_rows:
        parts.append("<tr><td class='l'>%s</td><td>%.0f GB</td><td>%s</td>"
                     "<td>%s</td><td class='%s'>%s</td></tr>"
                     % (r["table"], r["size_gb"], fmt_eta(r["deadline"]),
                        fmt_eta(r["done_at"]),
                        "good" if r["feasible"] else "bad",
                        "✓" if r["feasible"] else "✗"))
    parts.append("</table>")

    # ---- 事件流 ----
    parts.append("<h2>8. 关键事件（推荐排期）</h2><table>"
                 "<tr><th>时刻</th><th class='l'>事件</th></tr>")
    for t, ev in s6.events[:40]:
        parts.append("<tr><td>%s</td><td class='l'>%s</td></tr>"
                     % (_fmt_hour(t / 3600.0), html.escape(ev)))
    parts.append("</table></body></html>")

    with open(path, "w", encoding="utf-8") as f:
        f.write("".join(parts))
