"""DryX 执行引擎与共用市场状态。

旧 DRY 干跑引擎已独立迁移到 E:/bazhuAi/dry；本文件只维护 DryX。
"""
import json
import logging
import math
import os
import time
import urllib.request
from dataclasses import dataclass, field

import config
import forecast
import runtime_params

log = logging.getLogger("bazhuai.engine")

# ---------- 数据包分档（北京时间每 N 小时一份 jsonl） ----------
_JSONL_ACTIVE = {"path": None}

# 预测单独占模式（DRYX_FORECAST_ONLY=1）下可额外放行的规则 → 对应 ENABLED 开关
FORECAST_EXTRA_RULE_FLAGS = {
    "stable": "DRYX_STABLE_ENABLED",
    "edgecross": "DRYX_EDGECROSS_ENABLED",
    "cross100b": "DRYX_CROSS100B_ENABLED",
    "cross20": "DRYX_CROSS20_ENABLED",
}
# 放行额外规则时需要临时静默的其它下单规则开关（走完整流程但只允许放行规则下单）
SILENCED_RULE_FLAGS = (
    "DRYX_LEAD_TAKER_ENABLED", "DRYX_LEAD_MA_REV_ENABLED", "DRYX_LEAD_HEDGE_ENABLED",
    "DRYX_ZERO_CROSS_ENABLED", "DRYX_LATE_TAKE_ENABLED", "DRYX_MANY_CROSS_ENABLED",
    "DRYX_LATE98_ENABLED", "DRYX_ZC_LATE_ENABLED", "DRYX_LEADDROP_ENABLED",
    "DRYX_GSHORT_ENABLED", "DRYX_DUAL25_ENABLED", "DRYX_X25_HEDGE_ENABLED",
    "DRYX_RETRACE_ENABLED", "DRYX_CROSS9_ENABLED", "DRYX_CROSS15_ENABLED",
    "DRYX_JUMP_ENABLED", "DRYX_EDGEJUMP_ENABLED", "DRYX_SPIKERET_ENABLED",
    "DRYX_RECOVER55_ENABLED", "DRYX_HIGHREVOK_ENABLED", "DRYX_FIRSTCROSS_ENABLED",
    "DRYX_NIGHT2159_ENABLED", "DRYX_NIGHT2159_STOP_ENABLED", "DRYX_LATE290_ENABLED",
    "DRYX_QUIET4_ENABLED", "DRYX_CROSS10M_ENABLED", "DRYX_ONECROSS_ENABLED",
    "DRYX_ZC_HEDGE_ENABLED", "DRYX_BREAK05_ENABLED", "DRYX_MA_BREAK_ENABLED",
    "DRYX_MA_BREAK_HEDGE_ENABLED", "DRYX_DIPBUY_ENABLED", "DRYX_DIPBUY_HEDGE_ENABLED",
    "DRYX_EBRK_ENABLED", "DRYX_OBRK_ENABLED", "DRYX_LATE15_ENABLED",
    "DRYX_GAPCROSS_ENABLED", "DRYX_START_EDGE_ENABLED", "DRYX_BURST_ENABLED",
    "DRYX_LOWEDGE_ENABLED", "DRYX_OPEN45_ENABLED", "DRYX_OPEN60_ENABLED",
    "DRYX_OPEN_DN_ENABLED", "DRYX_OPENDN69_ENABLED", "DRYX_EARLY_EDGE_ENABLED",
)
_SILENCED_SAVED = {}


def _restore_silenced_rule_flags():
    if _SILENCED_SAVED:
        for _k, _v in _SILENCED_SAVED.items():
            setattr(config, _k, _v)
        _SILENCED_SAVED.clear()


def _silence_non_extra_rule_flags():
    """预测单独占 + 放行规则模式：仅保留放行的规则开关，其余下单规则临时置 0。"""
    _restore_silenced_rule_flags()
    extra = {str(x).strip().lower()
             for x in (getattr(config, "DRYX_FORECAST_EXTRA_RULES", []) or [])}
    allowed = {flag for name, flag in FORECAST_EXTRA_RULE_FLAGS.items() if name in extra}
    keys = list(SILENCED_RULE_FLAGS) + list(FORECAST_EXTRA_RULE_FLAGS.values())
    for key in keys:
        if key in allowed:
            continue
        val = getattr(config, key, 0)
        if val:
            _SILENCED_SAVED[key] = val
            setattr(config, key, 0)


def _bj_bucket(ts):
    """返回北京时间档位名，如 20261129_16（N 小时一档，默认 8）。"""
    t = time.gmtime(float(ts) + 8 * 3600)
    hours = max(1, int(getattr(config, "JSONL_ROTATE_HOURS", 8)))
    hour = (t.tm_hour // hours) * hours
    return "%04d%02d%02d_%02d" % (t.tm_year, t.tm_mon, t.tm_mday, hour)


def jsonl_path_for_ts(ts):
    """按市场开盘时间决定所属数据文件，例如 data/bazhuai_live_20261129_16.jsonl。"""
    base = config.LOG_PATH
    return base.with_name("%s_%s%s" % (base.stem, _bj_bucket(ts), base.suffix))


def bind_jsonl(slug):
    """新市场开盘时调用：只在新市场切换数据文件，同一场数据始终写同一份。"""
    try:
        ts = float(str(slug).rsplit("-", 1)[1])
    except (ValueError, IndexError):
        ts = time.time()
    path = jsonl_path_for_ts(ts)
    if _JSONL_ACTIVE["path"] != path:
        _JSONL_ACTIVE["path"] = path
    return path


def _jsonl_append(record):
    path = _JSONL_ACTIVE["path"] or config.LOG_PATH
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        with open(config.LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def _other(side):
    return "Down" if side == "Up" else "Up"


@dataclass
class Lock:
    side: str
    price: float
    shares: float
    reason: str
    pair_id: str = None
    pair_role: str = None
    trigger: str = None
    created: float = 0.0


@dataclass
class MarketState:
    slug: str
    tokens: dict
    start_ts: float
    end_ts: float
    up_shares: float = 0.0
    down_shares: float = 0.0
    cost: float = 0.0
    base_up: float = None
    base_down: float = None
    lead: str = None
    p0: float = None
    rev_below_since: float = None    # lead 跌破反转阈值的起始时刻（elapsed）
    rev_elapsed: float = None        # 反转完成时刻（elapsed），用于冷却期
    entered: bool = False
    reversal_done: bool = False
    recovery_done: bool = False
    stopped: bool = False
    stop_peak_mid: float = None      # 停手后重仓腿的峰值 mid（回撤离场用）
    rev_guard_logged: bool = False   # 反转限价拦截只记一次日志
    entry_stopped: bool = False      # 入场后止损已离场
    entry_stop_logged: bool = False  # 入场止损影子日志只写一次
    settled: bool = False
    # 平台维护/行情冻结检测
    frozen_sig: tuple = None          # 上一拍盘口签名（bid/ask/数量）
    frozen_since: float = None        # 签名开始不变的时刻
    frozen_hit: bool = False          # 是否已判定冻结（只记一次）
    invalid: bool = False             # 本场判为无效（不计入统计、不再开仓）
    status_checked: bool = False      # 本场是否已查过 Polymarket 状态页
    global_skip_logged: bool = False  # 全局时段跳过是否已记一次日志
    fc_done: bool = False             # FORECAST150S 是否已完成（成交或重试耗尽，每场一次）
    fc_maker_id: str = None           # FORECAST150S 挂单 order_id（成交轮询/撤单用）
    fc_retry_n: int = 0               # FORECAST150S 已重试次数
    fc_retry_at: float = 0.0          # FORECAST150S 下次允许重试的时刻
    ep_side: str = None               # 早段 FORECAST 信号方向（"Up"/"Down"）
    ep_src: str = None                # 信号来源："trade"（门控 TRADE）/ "agreement"（连续三次 agreement）
    ep_at: float = 0.0                # 早段信号 offset（秒）
    ep_pred: float = None             # 早段信号折算到 300s 的预测价
    ep_retry_n: int = 0               # 早段已重试次数
    ep_retry_at: float = 0.0          # 早段下次允许重试的时刻
    ep_done: bool = False             # 早段尝试是否结束（成交或三次失败）
    ep_filled: bool = False           # 早段是否已 taker 成交
    up_mid: float = None
    grid_adds: int = 0
    trend_pair_seq: int = 0
    last_status: float = 0.0
    locks: list = field(default_factory=list)
    pair_fills: dict = field(default_factory=dict)  # pair_id -> {pair_role: 1}
    # DryX 专属
    last_cross_at: float = None       # 最近一次 Up/Down 交叉的 elapsed
    last_cross_side: str = None       # 最近一次交叉「从底部上穿」的那侧："up" | "down"
    dryx_triggered: bool = False      # DryX 触发标记：一个市场只执行一次（成交/风控拦截后才置位）
    dryx_last_try_at: float = None    # DryX 最近一次下单尝试的 elapsed（失败后冷却重试用）
    dryx_maker_id: str = None         # DryX 挂单 order_id（taker 被拒后改挂 maker）
    dryx_maker_side: str = None       # 挂单方向："Up" | "Down"
    ma_up_sum: float = 0.0            # Up 中价累计和（均线用）
    ma_up_n: int = 0                  # Up 中价采样数
    ma_peak_up: float = 0.0           # Up 均线历史最高值
    ma_dn_sum: float = 0.0            # Down 中价累计和（均线用）
    ma_dn_n: int = 0                  # Down 中价采样数
    ma_peak_dn: float = 0.0           # Down 均线历史最高值
    zero_cross_id: str = None         # 0 交叉 240 秒强趋势挂单 order_id
    zero_cross_side: str = None       # 0 交叉强趋势挂单方向
    zero_cross_done: bool = False     # 本场是否已处理过 0 交叉强趋势单（挂出或终止）
    zero_cross_at: float = None       # 0 交叉强趋势单挂出时的 elapsed
    zero_cross_filled: bool = False   # 0 交叉强趋势单是否已成交
    late_take_done: bool = False      # 末段无建仓补单是否已完成
    late_take_last: float = None      # 末段补单失败时间（冷却重试）
    late98_done: bool = False         # 末段 98% 追击第一段（270s）是否已完成
    late98_2_done: bool = False       # 末段 98% 追击第二段（285s）是否已完成
    late98_last: float = None         # 末段 98% 追击失败时间（冷却重试）
    late98_retry_now: bool = False    # 拒单后是否已安排下一拍用最新 ask 立即重试一次
    # LATE290：290s 起领先方 ask 落在 0.75–0.95 → taker 5 份，持有到结算（一场一次，平注）
    l290_done: bool = False           # 是否已成交
    l290_last: float = None           # 上次尝试 elapsed（失败冷却）
    # QUIET4_REV：开盘 Up 领先、前 60s 零交叉、60–120s 第 4 次交叉 → taker Down 5 份
    q4_seen: bool = False             # 是否已做开盘判定
    q4_skip: str = None               # 命中暂停窗口的标记
    q4_open_lead: str = None          # 首拍领先方（Up/Down）
    q4_quiet: bool = None             # 60s 时是否零交叉（None=未判定）
    q4_prev_crosses: int = None       # 上一拍 crosses（检测第 4 次交叉跨越）
    q4_done: bool = False             # 是否已成交
    fair_strike: float = None         # 窗口开盘基准价（BTC 现货，仅用于公允定价）
    fair_p_up: float = None           # 最近一次计算的 P_up（已做 0.03~0.97 截断）
    l98_hist: list = field(default_factory=list)  # [(elapsed, up_mid, dn_mid)] 每秒一条采样
    l98_filter_at: float = None  # 稳定/尖峰过滤事件写入限频
    # ZC-LATE：0 交叉 + 领先幅度达标 + lead ask 上限，末段 taker 领先方（每场一次）
    zc_late_done: bool = False
    zc_late_last: float = None   # 失败/去重后冷却起点 elapsed
    # STABLE：15s 时落后方在 [15,150] 期间无新交叉 → 150s 后出现新交叉即 taker 该落后方
    stab_crosses: int = None          # 15s 时交叉次数快照（None=尚未快照）
    stab_lag_side: str = None         # 15s 时的落后方（"Up"|"Down"）
    stab_valid: bool = False          # [15,240) 期间是否始终没有新交叉
    stab_done: bool = False           # 本场是否已触发
    stab_last: float = None           # 上次尝试 elapsed（失败冷却）
    # LEADDROP：某一侧 15s 内从滚动高点崩跌 ≥ 阈值 → taker 反向
    ld_hist: list = field(default_factory=list)   # [(elapsed, up_mid, dn_mid)] 滚动窗口采样
    ld_done: bool = False             # 本场是否已触发
    ld_last: float = None             # 上次尝试 elapsed（失败冷却）
    # G-SHORT：倒V冲高失败反手做空
    gs_hist: list = field(default_factory=list)   # [(elapsed, up_mid, dn_mid)] 滚动窗口采样
    gs_done: bool = False             # 本场是否已触发
    gs_last: float = None             # 上次尝试 elapsed（失败冷却）
    many_cross_done: bool = False     # 多次交叉末段 taker 是否已完成
    many_cross_last: float = None     # 多次交叉末段 taker 失败时间（冷却重试）
    # DUAL25：135s 内任意 25s 窗口 ≥5 次交叉 → Up/Down 同时挂 maker 0.18 ×5（一侧成交后另一侧改挂 0.75 对冲）
    cross_hist: list = field(default_factory=list)   # 交叉 elapsed 时间戳（滚动窗口统计）
    x25_up_placed: bool = False       # Up 侧 maker 是否已挂出
    x25_dn_placed: bool = False       # Down 侧 maker 是否已挂出
    x25_up_id: str = None             # Up 侧挂单 order_id
    x25_dn_id: str = None             # Down 侧挂单 order_id
    x25_last: float = None            # 上次挂单尝试 elapsed（失败冷却）
    x25_placed_at: float = None       # 本场 DUAL25 首次挂出时刻（触发交叉点，限时撤单计时起点）
    x25_hedge_id: str = None          # 对冲切换后的高价 maker order_id
    x25_hedge_side: str = None        # 对冲侧方向（与先成交侧相反）
    x25_hedge_done: bool = False      # 对冲单是否已成交
    # RETRACE：开盘 N 秒后 0 交叉，lead ask 跌破开盘前5拍最低 → maker 反向
    open_lead_asks: list = field(default_factory=list)  # 开盘前 5 拍 lead ask 采样（用于基准）
    open_lead_ask_min: float = None   # 前 5 拍最低 lead ask（跌破基准）
    retrace_done: bool = False        # 是否已挂出（一局一次）
    retrace_last: float = None        # 上次尝试 elapsed（失败冷却）
    retrace_id: str = None            # 挂单 order_id
    retrace_side: str = None          # 挂单方向（lead 的反方向 "Up"|"Down"）
    retrace_price: float = None       # 挂单价
    # EDGECROSS：开盘前3拍最高 edge≥阈值 + 35s 内首次交叉 → taker 开盘落后方
    ec_edges: list = field(default_factory=list)  # 开盘前 3 拍 edge 采样（|up_mid-0.5|）
    ec_edge_max: float = None         # 前 3 拍最高 edge（≥门槛才激活本场）
    ec_done: bool = False             # 是否已成交（一局一次）
    ec_last: float = None             # 上次尝试 elapsed（失败冷却）
    ec_pause_logged: bool = False     # 20:00-21:00 开盘暂停是否已记录
    # BURST：开盘密集交叉→归拢沉寂→突破前高三段式（武装/就绪/触发）
    burst_armed: bool = False         # 一阶段武装（ARM_SECONDS 内 crosses ≥ ARM_CROSSES）
    burst_arm_at: float = None        # 武装时刻 elapsed
    burst_arm_crosses: int = 0        # 武装时刻 crosses 值（二阶段对比用：crosses 维持该值即武装后无新交叉）
    burst_level_up: float = 0.0       # 武装时刻 Up 侧 ma_peak 快照（突破基线）
    burst_level_dn: float = 0.0       # 武装时刻 Down 侧 ma_peak 快照（突破基线）
    burst_ready: bool = False         # 二阶段就绪（elapsed ≥ SETTLE_SECONDS 且武装后 0 新交叉）
    burst_break_count: int = 0        # 连续突破拍数计数器
    burst_done: bool = False          # 是否已成交（一局一次）
    burst_last: float = None          # 上次尝试 elapsed（失败冷却）
    # JUMP：180–238s 内连续两拍 |ΔUp mid| ≥ 0.10 → 突发方向 ask≤0.60 则 taker 5 份（一场一次）
    jump_done: bool = False           # 是否已成交
    jump_last: float = None           # 上次尝试 elapsed（失败冷却）
    jump_prev_up_mid: float = None    # 上一拍 Up mid（算 Δmid）
    jump_prev_delta_up: float = None  # 上一拍 ΔUp mid（判连续两拍）
    # EDGEJUMP：210–240s 内相邻两拍 |Δedge| ≥ 0.35 → 当时 lead ask≤0.95 则 taker 5 份（一场一次）
    ej_done: bool = False             # 是否已成交
    ej_last: float = None             # 上次尝试 elapsed（失败冷却）
    ej_prev_edge: float = None        # 上一拍 edge=|up_mid-0.5|（算 Δedge）
    ej_seen: bool = False             # 是否已做过开盘暂停判定
    sr_state: int = 0                 # SPIKERET 状态 0=待尖刺 1=待回落 2=待翻转 -1=结束
    sr_side: str = None               # 尖刺侧（原领先方）
    sr_peak: float = 0.0              # 尖刺峰值 |up_mid-dn_mid|
    sr_spike_at: float = 0.0
    sr_hist: list = field(default_factory=list)   # [(elapsed, |diff|)] 近 5s 样本
    sr_done: bool = False
    # RECOVER55：30–240s 内某侧 mid 跌到 ≤0.20 → 30s 内回升到 ≥0.55，首次触及那拍按该侧 ask taker 5 份（一场一次）
    rb_low_up: float = None           # Up 侧最近一次 mid≤0.20 的 elapsed
    rb_low_dn: float = None           # Down 侧最近一次 mid≤0.20 的 elapsed
    rb_done: bool = False             # 是否已成交（一局一次）
    rb_last: float = None             # 上次下单尝试 elapsed（失败冷却）
    rb_side: str = None               # 成交方向 "Up" | "Down"
    # HIGHREVOK 规则已移除，以下字段仅为兼容旧状态文件保留
    hr_up_peak: float = 0.0           # 保留字段（HIGHREVOK 规则已移除，兼容旧状态文件）
    hr_dn_peak: float = 0.0           # 保留字段（同上）
    hr_done: bool = False             # 保留字段（同上）
    hr_last: float = None             # 保留字段（同上）
    hr_side: str = None               # 保留字段（同上）
    # FIRSTCROSS：60–90s 首次交叉（开盘温和、EDGECROSS 未激活）→ 新领先方 mid 首次≥0.65 买 ask 5 份，240s 前
    fc_done: bool = False             # 是否已成交（一局一次）
    fc_last: float = None             # 上次下单尝试 elapsed（失败冷却）
    fc_side: str = None               # 成交方向 "Up" | "Down"
    fc_abort_logged: bool = False     # 二次交叉放弃是否已记录
    # NIGHT2159：仅 21:00–21:59 开盘；60s 后首次 |up-down|≥0.35 → taker 落后方 5 份
    n2159_done: bool = False          # 是否已成交（一局一次）
    n2159_last: float | None = None   # 上次下单尝试 elapsed（失败冷却）
    ej_skip: str = None               # 命中暂停窗口时的标记（如 beijing_09_10）
    # LATE15：230s 时交叉≥15 且最高均线峰≤0.65 → 其后新 lead ask 连续 N 拍高于该峰 → taker 5（该侧0仓）
    l15_checked: bool = False         # 是否已做过 230s 判定/快照
    l15_armed: bool = False           # 是否武装
    l15_arm_at: float = None          # 武装时刻（新交叉须晚于它）
    l15_level: float = None           # 快照的旧均线峰（两侧峰的最大值）
    l15_side: str = None              # 当前观察方向 "Up"|"Down"
    l15_count: int = 0                # 连续高于峰值的拍数
    l15_done: bool = False            # 是否已成交
    l15_last: float = None            # 上次尝试 elapsed（失败冷却）
    max_ask: float = 0.0              # 本场两侧 ask 的历史最高值
    max_ask_before: float = 0.0       # 本拍更新前的 ask 历史最高值（CROSS10M 判“创新高”用）
    max_ask_side: str = None          # 最高 ask 出现在哪一侧
    ask_peak_up: float = 0.0          # Up 侧 ask 历史最高值（LEAD-MA-REV 判带参考）
    ask_peak_dn: float = 0.0          # Down 侧 ask 历史最高值（LEAD-MA-REV 判带参考）
    zero_lead_low_ask: float = None   # 0 交叉期间 lead 方出现过的最低 ask（交叉>0 后冻结，供后续 0 交叉订单逻辑用）
    zero_lead_low_side: str = None    # 该最低 ask 所在方向 "Up" | "Down"
    zero_lead_low_at: float = None    # 出现最低 ask 时的 elapsed
    crosses: int = 0                  # 本场交叉次数
    mc9_done: bool = False            # 交叉>9 + 突破均线前高：领先方 taker 是否已执行
    mc9_side: str = None              # 该 taker 的方向（"Up" | "Down"）
    mc9_price: float = None           # 该 taker 的成交均价
    mc9_at: float = None              # 上次 taker 尝试 elapsed（冷却）
    mc9_hedge_id: str = None          # 反向对冲 maker 的 order_id
    mc9_hedge_side: str = None        # 对冲方向
    mc9_hedge_price: float = None     # 对冲挂单价
    mc9_hedge_shares: float = 0.0     # 对冲份数
    cross15_done: bool = False        # 交叉≥15 破旧 lead 均线峰 taker 是否已成交（一局一次）
    rev_done: bool = False            # LEAD-MA-REV 是否已成交（结算计连输用）
    cross15_last: float = None        # 上次尝试 elapsed（失败冷却重试用）
    # CROSS20：第20次交叉那一拍锁定 lead，失败后仍按该方向每2秒重试
    cross20_side: str = None          # 第20次交叉时的领先方（"Up" | "Down"）
    cross20_at: float = None          # 第20次交叉的 elapsed
    cross20_done: bool = False        # 是否已成交（一局一次）
    cross20_last: float = None        # 上次下单尝试 elapsed（失败冷却）
    mc9_hedge_done: bool = False      # 对冲单是否已成交
    mc9_hedge_last: float = None      # 上次对冲挂单尝试 elapsed（冷却）
    zch_entry: float = None           # 无交叉 120s 建仓的成交均价（触发反向对冲用）
    zch_side: str = None              # 该建仓方向（"Up" | "Down"）
    zch_id: str = None                # 反向对冲 maker 的 order_id
    zch_price: float = None           # 对冲挂单价
    zch_shares: float = 0.0           # 对冲份数
    zch_done: bool = False            # 对冲是否已成交
    zch_last: float = None            # 上次对冲挂单尝试 elapsed（冷却）
    lead_entry_side: str = None       # 120s 领先建仓方向（"Up" | "Down"）
    lead_entry_price: float = None    # 120s 领先建仓均价
    lead_entry_low_ask: float = None  # 建仓时快照的“领先方最低 ask”（跌破即反向扫单的动态阈值）
    lead_hedge_id: str = None         # 120s 追买后的反向便宜对冲挂单 id
    lead_hedge_side: str = None       # 对冲方向
    lead_hedge_price: float = None    # 对冲挂单价
    lead_hedge_shares: float = 0.0    # 对冲份数
    lead_hedge_done: bool = False     # 对冲是否已挂/已成交
    brk_done: bool = False            # 领先跌破阈值后的反向 taker 是否已执行
    brk_at: float = None              # 上次尝试 elapsed（冷却）
    ma_break_at: float = None         # 上次尝试 elapsed（冷却）
    ma_break_last_cross_at: float = None  # 上次 MA-BREAK 成交对应的交叉 elapsed；下次触发需 last_cross_at 严格大于它（新交叉门控）
    ma_break_seq: int = 0             # 本场 MA-BREAK 已成交笔数（可重复触发，便于观测）
    ma_break_side: str = None         # MA-BREAK 最近成交方向（"Up" | "Down"）
    ma_break_side_count: int = 0      # 该方向 MA-BREAK 已成交笔数（同侧上限用）
    ma_break_side_shares: float = 0.0  # 该方向累计成交份数（同侧上限用）
    ma_break_side_cost: float = 0.0   # 该方向累计成交成本（含费，算均价用）
    mab_hedge_id: str = None          # MA_BREAK 建仓后的反向便宜对冲挂单 id
    mab_hedge_done: bool = False      # 对冲是否已挂/已成交（每场一次）
    mab_hedge_side: str = None        # 对冲方向
    mab_hedge_price: float = None     # 对冲挂单价
    mab_hedge_shares: float = 0.0     # 对冲份数
    gap_hedge_id: str = None          # 长间隔上穿后反向 maker（0.08）的 order_id
    gap_taker_at: float = None        # 上次长间隔上穿 taker 的 elapsed（记录用）
    gap_retry_side: str = None        # FAK 被拒后的待重试方向（None=无待重试）
    gap_retry_n: int = 0              # 已重试次数
    gap_retry_at: float = None        # 上次重试 elapsed（冷却）
    # CROSS100B：≥100s 不交叉区间（旧 lead ask 全程<0.85）+ 交叉 → taker 新 lead 5 份（平注）
    c100b_last_cross_e: float = 0.0   # 上一次交叉 elapsed（首次交叉前为 0，即开盘）
    c100b_lead: str = None            # 区间内领先方（"Up"|"Down"），用于跟踪其最高有效 ask
    c100b_lead_max_ask: float = None  # 区间内该侧最高有效 ask（<0.99 才计入）
    c100b_over_since: float = None    # 旧 lead ask 连续超阈的起点（单点摸高不算破坏）
    c100b_breach_bad: bool = False    # 区间内是否曾连续超阈 ≥ BREACH_SECONDS
    c100b_done: bool = False          # 本场是否已成交（一局一次）
    c100b_pause_logged: bool = False  # 本场暂停时段（9-10/11-12点）是否已记录
    c100b_retry_side: str = None      # FAK 被拒后的待重试方向（None=无待重试）
    c100b_retry_n: int = 0            # 已重试次数
    c100b_retry_at: float = None      # 上次重试 elapsed（冷却）
    # GAPCROSS 执行兜底：FAK 被拒 → 立即改挂 maker（限时未成交则撤），或重试抬价
    gcmaker_id: str = None
    gcmaker_side: str = None
    gcmaker_at: float = None
    gcmaker_done: bool = False
    # LEAD 低吸：不再追高 taker，改在 lead 侧挂便宜 maker（等假摔砸下来成交）
    lead_low_id: str = None
    lead_low_side: str = None
    lead_low_at: float = None
    warmup: bool = False              # 启动保护：半场启动的市场只观察不下单
    last_status_sec: int = -1         # 已写入数据包的第几秒状态（每秒一条，供看板画轨迹）
    start_edge_done: bool = False     # 开盘高偏离 taker 是否已成交（一局一次）
    start_edge_at: float = None       # 上次尝试 elapsed（失败冷却重试用）
    edge0: float = None               # 开盘第一拍的 |mid-0.5|（低初始偏离规则用）
    init_up_mid: float = None         # 开盘第一拍 Up mid（OPEN45 均线斜率分母）
    init_dn_mid: float = None         # 开盘第一拍 Down mid（OPEN45 均线斜率分母）
    open45_done: bool = False         # OPEN45 是否已成交（一局一次）
    open45_last: float = None         # 上次尝试 elapsed（失败冷却重试用）
    # OPEN60：开盘5秒首拍快照，60–65s窗口确认；一场最多一笔，不补仓/不对冲
    open60_checked: bool = False      # 首个有效 tick 是否已处理（含超时/早盘/持平作废）
    open60_valid: bool = False        # 开盘快照是否有效
    open60_at: float = None           # 开盘快照 elapsed
    open60_up_mid: float = None       # 开盘首拍 Up mid
    open60_dn_mid: float = None       # 开盘首拍 Down mid
    open60_lead: str = None           # 开盘首拍 lead（"Up"|"Down"）
    open60_edge: float = None         # 开盘首拍 |up_mid-0.5|
    open60_done: bool = False         # 入场窗口是否已关闭（下单/拒单/超过65s）
    open60_filled: bool = False       # 本场是否真实成交（仅成交场计入自身连输）
    # OPEN-DN20：开盘20s内第一拍 down 领先且 ask≥0.55 → taker 买 down，一局一次
    dn20_seen: bool = False           # 首个有效 tick 是否已判定（含跳过）
    dn20_done: bool = False           # 本场是否已下单成交
    dn20_add_placed: bool = False     # 倍投场是否已补挂 0.10 一笔 Down maker
    dn20_add_ids: list = field(default_factory=list)   # 补挂 maker 单 order_id
    dn69_done: bool = False           # 本场是否已挂出 Down maker
    dn69_id: str = None               # Down 0.48 maker order_id
    dn69_at: float | None = None      # Down maker 挂单时刻（超时撤单用）
    dn69_filled: bool = False         # 本场 Down maker 是否已成交（结算计连输/暂停用）
    dn69_hedge_id: str = None         # 历史版本 Up 对冲 maker order_id（保留兼容）
    # EARLY-EDGE：开盘20s内 lead 方首触 edge≥0.2 → taker 买 lead，独立倍投
    eedge_seen: bool = False          # 本场是否已做过开盘时段判定
    eedge_skip: str = ""              # 非空表示本场暂停（如 beijing_08_12）
    eedge_side: str = ""              # 触发时锁定的 lead 方向
    eedge_triggered_at: float | None = None
    eedge_last_try: float = 0.0
    eedge_done: bool = False          # 本场是否已成交（结算计连输用）
    lowedge_done: bool = False        # 低初始偏离→后期偏离 taker 是否已成交（一局一次）
    lowedge_last: float = None        # 上次尝试 elapsed（失败冷却重试用）
    dipbuy_id: str = None             # 低吸 maker 挂单 order_id
    dipbuy_side: str = None           # 低吸方向（初始落后方 "Up"|"Down"）
    dipbuy_placed: bool = False       # 本场是否已挂出（每场一次，撤单/到期不补挂）
    dipbuy_done: bool = False         # 低吸 maker 是否已成交
    dipbuy_last: float = None         # 上次挂单尝试 elapsed（失败冷却）
    dipbuy_hedge_id: str = None       # v62_34 低吸成交后的反向对冲 maker order_id
    dipbuy_hedge_done: bool = False   # 低吸反向对冲是否已成交
    dipbuy_hedge_placed: bool = False # 本场是否已挂出低吸对冲（每场一次）
    # v62_37 同向去重：{side: 最近一次 taker 成交的 elapsed}，防止多规则同时押同一方向
    side_buy_at: dict = field(default_factory=dict)
    # 跨规则同侧禁加仓：{side: 该侧首笔成交的规则名}
    side_first_reason: dict = field(default_factory=dict)
    # 手工单持仓（同向加仓/去重拦截时剔除，manual 不限制规则下单）
    manual_up_shares: float = 0.0
    manual_up_cost: float = 0.0
    manual_down_shares: float = 0.0
    manual_down_cost: float = 0.0
    # v62_38 分侧成本与最新 mid（禁止向下摊平用）
    up_cost: float = 0.0
    down_cost: float = 0.0
    up_mid_now: float = None
    dn_mid_now: float = None
    dipbuy_armed: bool = False        # 激活门控：开盘前 CROSS_WINDOW 秒内出现过交叉
    dipbuy_arm_at: float = None       # 武装时的交叉 elapsed
    lead_flat_side: str = None        # 横盘监测当前方向（"Up"|"Down"）
    lead_flat_price: float = None     # 横盘监测当前 ask 价
    lead_flat_count: int = 0          # lead 方 ask 连续同价拍数
    lead_flat_last_hit: float = None  # 上次写横盘事件的 elapsed（10s 心跳）
    init_lead_side: str = None        # 开盘第一拍领先的一方（"Up"|"Down"）
    ebrk_done: bool = False           # EBRK 是否已成交（一场一次，成交后不再循环）
    ebrk_last: float = None           # 上次 EBRK 尝试 elapsed（失败冷却）
    ebrk_side: str = None             # EBRK 突破观察方向（"Up"|"Down"）
    ebrk_level: float = None          # EBRK 突破观察价位（突破时的均线峰快照）
    ebrk_count: int = 0               # EBRK 突破后连续不破拍数
    obrk_done: bool = False           # OBRK 是否已成交（一场一次，成交后不再循环）
    obrk_last: float = None           # 上次 OBRK 尝试 elapsed（失败冷却）
    obrk_side: str = None             # OBRK 突破观察方向（"Up"|"Down"）
    obrk_level: float = None          # OBRK 突破观察价位（突破时的均线峰快照）
    obrk_count: int = 0               # OBRK 突破后连续不破拍数
    # CROSS10M：交叉>10 + ask 历史高点≤阈值 + lead ask 创新高 → lead 均线峰 maker，成交后反向 0.08 对冲
    c10m_id: str = None               # maker 挂单 order_id
    c10m_side: str = None             # 挂单方向 "Up"|"Down"
    c10m_price: float = None          # 挂单价（= lead 均线历史最高）
    c10m_shares: float = 0.0          # 挂单份数
    c10m_placed: bool = False         # 本场是否已挂出（撤单/失败不再补挂）
    c10m_at: float = None             # 挂出时 elapsed（超时撤单用）
    c10m_done: bool = False           # maker 是否已成交
    c10m_last: float = None           # 上次挂单尝试 elapsed（失败冷却）
    c10m_hedge_id: str = None         # 反向对冲 maker order_id
    c10m_hedge_done: bool = False     # 反向对冲是否已成交
    c10m_hedge_last: float = None     # 上次对冲挂单尝试 elapsed（冷却）
    # ONECROSS 规则已移除，以下字段仅为兼容旧状态文件保留
    oncross_checked: bool = False     # 保留字段（ONECROSS 规则已移除，兼容旧状态文件）
    oncross_armed: bool = False       # 保留字段（同上）
    oncross_arm_at: float = None      # 保留字段（同上）
    oncross_cross_at: float = None    # 保留字段（同上）
    oncross_side: str = None          # 保留字段（同上）
    oncross_level: float = None       # 保留字段（同上）
    oncross_count: int = 0            # 保留字段（同上）
    oncross_done: bool = False        # 保留字段（同上）
    oncross_last: float = None        # 保留字段（同上）
    oncross_pause_logged: bool = False  # 保留字段（同上）
    init_behind_side: str = None      # 开盘第一拍落后的一方（"Up"|"Down"，持平为 None）
    lead_hold_skip_side: str = None   # 120s 追买因 lead 方已有仓位被跳过（记录已告警侧，换侧重告警）
    manual_ids: list = field(default_factory=list)  # 手工 maker 挂单 order_id（成交/撤单后清理）
    manual_hedge: dict = field(default_factory=dict)  # M5冲5：order_id -> 成交后需反手挂单


# ==============================================================================
# DryXRiskGuard — 每日风控闸门（DryX 专属）
# ==============================================================================
# 规则：单笔 target = $1，每日累计 cost 达到 target * 10 = $10 即触发停手
# 持久化：data/dryx_risk.json
#   {"date": "2026-11-25", "target_usd": 1.0, "limit_usd": 10.0,
#    "today_cost": 3.42, "trades": 3, "tripped": false,
#    "tripped_at": null, "last_updated": 1732480000}
# 新的一天自动清零（检查 date 字段）。
# ==============================================================================

from datetime import date as _date_class


class DryXRiskGuard:
    """DryX 每日风控：当日已实现亏损达到限额 → 停止开仓，仅观测（$20）。"""

    TARGET_USD = config.DRYX_TARGET_USD   # 单笔目标
    TRIGGER_MULTIPLIER = 10   # 限额 = TARGET * 倍数
    LIMIT_USD = config.DRYX_DAILY_LOSS_LIMIT   # 每日已实现亏损上限
    RISK_FILE = config.DATA_DIR / "dryx_risk.json"            # 纸面账本
    RISK_FILE_LIVE = config.DATA_DIR / "dryx_risk_live.json"  # 实盘账本（与纸面分离）
    RULE_LOSS_STREAK_KEYS = {
        "dryx_burst": "burst_loss_streak",
        "dryx_edgecross": "edgecross_loss_streak",
        "dryx_cross20": "cross20_loss_streak",
        "dryx_stable": "stable_loss_streak",
        "dryx_open60": "open60_loss_streak",
        "dryx_late15": "late15_loss_streak",
        "dryx_cross15": "cross15_loss_streak",
        "dryx_jump": "jump_loss_streak",
        "dryx_lead_ma_rev": "leadmarev_loss_streak",
        "dryx_early_edge": "earlyedge_loss_streak",
        "dryx_open_dn20": "opendn20_loss_streak",
        "dryx_open_dn69": "dn69_loss_streak",
        "dryx_g_short": "gshort_loss_streak",
    }
    # 独立倍投的起倍前宽限：BURST/EDGECROSS 输1场即起倍；
    # LEAD_MA_REV/CROSS20/OPEN60/LATE15/CROSS15/JUMP/OPEN-DN20 输满2场才起倍；STABLE 输满3场才起倍
    RULE_MART_AFTER = {"dryx_cross20": 1, "dryx_stable": 2, "dryx_open60": 1,
                       "dryx_late15": 1, "dryx_cross15": 1, "dryx_jump": 1,
                       "dryx_open_dn20": 1, "dryx_lead_ma_rev": 1}

    def __init__(self):
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        # 实盘与纸面分开记账：实盘不受纸面当日盈亏影响
        self.risk_file = self.RISK_FILE if config.DRY_RUN else self.RISK_FILE_LIVE
        self._state = self._load()
        self._save()   # 落盘当前口径（如调整后的每日限额）

    # ---------- 持久化 ----------

    def _load(self):
        today = _date_class.today().isoformat()
        default = {
            "date": today, "target_usd": self.TARGET_USD,
            "limit_usd": self.LIMIT_USD,
            "today_cost": 0.0, "today_pnl": 0.0, "trades": 0, "tripped": False,
            "tripped_at": None, "burst_loss_streak": 0, "edgecross_loss_streak": 0,
            "last_updated": int(time.time()),
        }
        if not self.risk_file.exists():
            return default
        try:
            # utf-8-sig 自动剥 BOM（Windows PowerShell Out-File 会带 BOM）
            raw = self.risk_file.read_text(encoding="utf-8-sig")
            data = json.loads(raw)
            # 新的一天 → 自动清零
            if data.get("date") != today:
                log.info("DryXRisk 跨日重置: %s → %s (昨日cost=%.4f，连输计数保留)",
                         data.get("date"), today, data.get("today_cost", 0))
                # 连输计数跨日保留，不能因日期变化被清零
                for k, v in data.items():
                    if k.endswith("_loss_streak"):
                        default[k] = v
                return default
            # 补默认字段（兼容旧版本）
            for k, v in default.items():
                data.setdefault(k, v)
            # 风控口径以当前配置为准（调高限额后自动解除误触发）
            data["target_usd"] = self.TARGET_USD
            data["limit_usd"] = self.LIMIT_USD
            if data.get("tripped") and data.get("today_pnl", 0.0) > -self.LIMIT_USD:
                data["tripped"] = False
                data["tripped_at"] = None
            return data
        except (json.JSONDecodeError, OSError):
            return default

    def _save(self):
        self._state["last_updated"] = int(time.time())
        try:
            self.risk_file.write_text(
                json.dumps(self._state, ensure_ascii=False, indent=2),
                encoding="utf-8")
        except OSError:
            pass

    def _roll_day(self):
        """跨日重置当日额度/盈亏；各规则连输计数跨日保留。返回是否发生了重置。"""
        today = _date_class.today().isoformat()
        if self._state.get("date") == today:
            return False
        log.info("DryXRisk 跨日重置: %s → %s (昨日cost=%.4f pnl=%.4f tripped=%s，连输计数保留)",
                 self._state.get("date"), today,
                 self._state.get("today_cost", 0.0),
                 self._state.get("today_pnl", 0.0),
                 self._state.get("tripped", False))
        self._state.update({
            "date": today, "target_usd": self.TARGET_USD,
            "limit_usd": self.LIMIT_USD,
            "today_cost": 0.0, "today_pnl": 0.0, "trades": 0,
            "tripped": False, "tripped_at": None,
        })
        return True

    # ---------- 风控闸门 ----------

    @property
    def tripped(self):
        """是否已触发（对外只读）。"""
        return self._state.get("tripped", False)

    @property
    def today_cost(self):
        return self._state.get("today_cost", 0.0)

    @property
    def limit(self):
        return self.LIMIT_USD

    @property
    def trades(self):
        return self._state.get("trades", 0)

    @property
    def today_pnl(self):
        return self._state.get("today_pnl", 0.0)

    def rule_loss_streak(self, rule):
        """独立倍投规则的自身连输场次；其他规则场次不改变该值。"""
        return int(self._state.get(self.RULE_LOSS_STREAK_KEYS[rule], 0))

    def ensure_rule_loss_streak(self, rule, initial):
        """从历史回补连输计数：连输跨日不清零，取持久化值与历史值的较大者。"""
        key = self.RULE_LOSS_STREAK_KEYS[rule]
        cur = int(self._state.get(key, 0) or 0)
        want = max(cur, max(0, int(initial)))
        if want != cur or key not in self._state:
            self._state[key] = want
            self._save()

    @property
    def remaining(self):
        """距离亏损停手线还剩多少美元。"""
        return max(0.0, self.LIMIT_USD + min(0.0, self.today_pnl))

    def allow(self, cost=0.0):
        """是否允许开新仓：只看当日已实现亏损是否达到停手线。"""
        return not self.tripped

    def record(self, cost):
        """成功下单后记账（买入额，仅统计展示，不作为停手依据）。"""
        self._roll_day()
        self._state["today_cost"] = round(self.today_cost + cost, 6)
        self._state["trades"] = self._state.get("trades", 0) + 1
        self._save()

    def record_pnl(self, pnl):
        """结算后累计当日已实现盈亏；亏损达到限额 → 停止开仓，仅观测。"""
        self._roll_day()
        self._state["today_pnl"] = round(self.today_pnl + pnl, 6)
        if not self._state["tripped"] and self.today_pnl <= -self.LIMIT_USD + 1e-9:
            self._state["tripped"] = True
            self._state["tripped_at"] = round(time.time(), 1)
            log.critical("DryXRisk ⛔ TRIP! 今日已实现亏损 $%.2f ≥ 限额 $%.2f · 停止开仓，仅观测",
                         -self.today_pnl, self.LIMIT_USD)
        self._save()

    def record_rule_result(self, rule, pnl):
        """只在独立倍投规则实际成交场结算后调用：输则连输+1，赢/平归零。"""
        self._roll_day()
        streak = self.rule_loss_streak(rule) + 1 if pnl < 0 else 0
        self._state[self.RULE_LOSS_STREAK_KEYS[rule]] = streak
        self._save()
        return streak

    def rule_paused_today(self, rule):
        """该规则是否已被标记为「当天停用」（跨日自动失效）。"""
        return self._state.get("%s_pause_date" % rule) == _date_class.today().isoformat()

    def mark_rule_paused_today(self, rule):
        """连输达到阈值后，标记该规则当天剩余场次不再开仓。"""
        self._state["%s_pause_date" % rule] = _date_class.today().isoformat()
        self._save()

    def gshort_paused(self):
        """G-SHORT 是否处于暂停状态（连输触发的小时级暂停）。"""
        return time.time() < float(self._state.get("gshort_pause_until", 0))

    def set_gshort_pause(self, hours):
        """设置 G-SHORT 暂停截止时间戳。"""
        self._state["gshort_pause_until"] = time.time() + hours * 3600
        self._save()

    def status(self):
        """Dashboard 显示用。"""
        if self._roll_day():
            self._save()
        return dict(self._state)

    def roll(self):
        """引擎每拍调用：跨日清零并落盘（无跨日时零开销）。"""
        if self._roll_day():
            self._save()


# ==============================================================================
# DryXEngine — 交叉触发策略（纯模拟，不上实盘 · 带风控）
# ==============================================================================
# 规则：
#   1. 每 tick 监测 Up/Down 交叉点，记录「谁从底部上穿」(last_cross_side)
#   2. 领先方判定：
#      - 有交叉 → 取最后一次交叉后的领先方（last_cross_side），锚点=该交叉时刻
#      - 无交叉但一侧始终领先 → 取当前领先方，锚点=开盘
#   3. 距锚点 >= DRYX_MIN_SECONDS(120s)，且领先方 ask >= DRYX_ASK_MIN(0.88)
#      → 直接 take DRYX_SHARES(5) 份
#      - 追买前检查（DRYX_LEAD_HOLD_GUARD=1）：lead 方已有仓位则不动作（防高位加仓）；
#        仓位清零后条件仍满足则按原逻辑追买
#   4. 一个市场仅触发一次（dryx_triggered 标记）
#   5. 执行后仍跟随结算（winner 命中侧份数 - cost）
# 风控：
#   DryXRiskGuard — 累计 $10 即 tripped，后续所有触发条件都跳过
# ==============================================================================


class DryXEngine:
    def __init__(self, executor=None):
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        runtime_params.ensure()
        runtime_params.refresh()
        self.exec = executor  # None=纸面记账；LiveExec 实例=真实下单
        self._fair = None
        if config.DRYX_FAIR_ENABLED:
            try:
                from fair import FairPricer
                self._fair = FairPricer(
                    config.DATA_DIR, config.DRYX_FAIR_SIGMA_MINUTES,
                    sigma_method=config.DRYX_FAIR_SIGMA_METHOD,
                    garch_alpha=config.DRYX_FAIR_GARCH_ALPHA,
                    garch_beta=config.DRYX_FAIR_GARCH_BETA,
                    garch_omega_win=config.DRYX_FAIR_GARCH_OMEGA_WIN)
            except Exception as exc:
                log.warning("DryX 公允定价初始化失败: %s", exc)
        self.state = None
        self._prev_diff = None  # 上一 tick 的非零 (up_mid - dn_mid)，用于判交叉（持平拍不写入）
        self._risk = DryXRiskGuard()
        self._filter_log = {}   # (slug, tag) -> 上次价差/深度过滤日志时间，避免刷屏
        self._spread_hist = []  # [(elapsed, spread)] 近几秒盘口价差，供 v62_33 持续过滤使用
        self.loss_streak = self._load_loss_streak()  # 重启后从 settle 事件回溯连输场次
        # 独立倍投规则首次启用时，从当日实际成交/结算记录回补当前连输数（避免重启清零）
        self._risk.ensure_rule_loss_streak(
            "dryx_edgecross", self._load_loss_streak("dryx_edgecross"))
        self._risk.ensure_rule_loss_streak(
            "dryx_burst", self._load_loss_streak("dryx_burst"))
        self._risk.ensure_rule_loss_streak(
            "dryx_cross20", self._load_loss_streak("dryx_cross20"))
        self._risk.ensure_rule_loss_streak(
            "dryx_stable", self._load_loss_streak("dryx_stable"))
        self._risk.ensure_rule_loss_streak(
            "dryx_open60", self._load_loss_streak("dryx_open60"))
        self._risk.ensure_rule_loss_streak(
            "dryx_late15", self._load_loss_streak("dryx_late15"))
        self._risk.ensure_rule_loss_streak(
            "dryx_cross15", self._load_loss_streak("dryx_cross15"))
        self._risk.ensure_rule_loss_streak(
            "dryx_jump", self._load_loss_streak("dryx_jump"))
        self._risk.ensure_rule_loss_streak(
            "dryx_lead_ma_rev", self._load_loss_streak("dryx_lead_ma_rev"))
        self._risk.ensure_rule_loss_streak(
            "dryx_early_edge", self._load_loss_streak("dryx_early_edge"))
        self._risk.ensure_rule_loss_streak(
            "dryx_open_dn20", self._load_loss_streak("dryx_open_dn20"))
        self._risk.ensure_rule_loss_streak(
            "dryx_open_dn69", self._load_loss_streak("dryx_open_dn69"))
        # 重启后清理上一进程遗留的 DryX 挂单，避免裸挂
        if self.exec is not None:
            for o in list(self.exec.pending()):
                if o.reason in ("dryx_lead", "dryx_zero_cross",
                                "dryx_lead_hedge", "dryx_ma_break_hedge",
                                "dryx_gapcross_hedge", "dryx_dipbuy",
                                "dryx_dipbuy_hedge", "manual_maker"):
                    self.exec.cancel(o, "orphan_on_start")
        # 启动时打印风控状态
        rs = self._risk.status()
        log.info("DryXRisk init · date=%s · today_pnl=%.4f · 亏损限额=%.2f · trades=%d · tripped=%s",
                 rs["date"], rs.get("today_pnl", 0.0), rs["limit_usd"],
                 rs["trades"], rs["tripped"])

    @staticmethod
    def _hour_paused(st, start_hour, end_hour):
        """该场开盘时刻（北京时间）是否落在 [start_hour, end_hour) 的暂停区间。"""
        open_hour = time.gmtime(st.start_ts + 8 * 3600).tm_hour
        return start_hour <= open_hour < end_hour

    def _book_ok(self, book, st, elapsed, tag):
        """价差/深度闸门：不允许则记一条 dryx_filtered（同一场同类 30s 内只记一次）。"""
        if config.DRYX_SPREAD_MAX <= 0 and config.DRYX_DEPTH_MIN <= 0:
            return True
        bid, ask = book.get("bid"), book.get("ask")
        if bid is None or ask is None:
            return False
        spread = max(0.0, float(ask) - float(bid))
        depth = book.get("ask_sz")
        too_wide = config.DRYX_SPREAD_MAX > 0 and spread > config.DRYX_SPREAD_MAX + 1e-9
        too_thin = (config.DRYX_DEPTH_MIN > 0 and depth is not None
                    and float(depth) < config.DRYX_DEPTH_MIN - 1e-9)
        if not (too_wide or too_thin):
            return True
        key = (st.slug, tag)
        if time.time() - self._filter_log.get(key, 0.0) >= 30:
            self._filter_log[key] = time.time()
            log.info("DryX ⏭ %s 过滤 · spread=%.3f(限%.2f) depth=%s(限%.0f)",
                     tag, spread, config.DRYX_SPREAD_MAX, depth, config.DRYX_DEPTH_MIN)
            self._write({
                "event": "dryx_filtered", "ts": round(time.time(), 3),
                "slug": st.slug, "tag": tag, "elapsed_s": round(elapsed, 1),
                "spread": round(spread, 4),
                "depth": None if depth is None else round(float(depth), 2),
            })
        return False

    @staticmethod
    def _side_recently_bought(st, side, elapsed):
        """同向去重预检：该侧在去重窗口内已有成交 → 本规则让路。

        用于同拍撞车：_taker_buy 内部去重会把第二笔判为“未成交”，
        调用方若据此重试，去重窗口过后仍会重复下单，故规则层需先让路。
        """
        if config.DRYX_SIDE_DEDUP_SECONDS <= 0:
            return False
        last_at = st.side_buy_at.get(side)
        return last_at is not None and (elapsed - last_at) < config.DRYX_SIDE_DEDUP_SECONDS

    def _taker_cutoff_blocked(self, st, reason, elapsed):
        """v62_33 A：末段禁开仓。elapsed 超过截止后，DryX 规则不再开新 taker 仓。

        仅作用于 dryx_* 规则单（含反向对冲 taker），maker 挂单不受影响。
        每 (场次, 规则) 30s 内只记一次日志/事件，避免逐拍刷屏。
        """
        cut = config.DRYX_TAKER_CUTOFF_SECONDS
        if cut <= 0 or not str(reason).startswith("dryx_"):
            return False
        # 预测单允许在 290s 前触发 agreement/TRADE，按配置豁免 240s 末段禁开仓
        if (reason == "dryx_forecast150s"
                and getattr(config, "DRYX_FORECAST150S_IGNORE_CUTOFF", 1)):
            return False
        # LATE15 属于晚段规则，按配置豁免末段禁开仓
        if (reason == "dryx_late15" and config.DRYX_LATE15_IGNORE_CUTOFF):
            return False
        # LATE98 同属晚段追击规则（270s 起），按配置豁免末段禁开仓
        if (reason == "dryx_late98" and config.DRYX_LATE98_IGNORE_CUTOFF):
            return False
        # ZC-LATE 属末段规则（210-270s），按配置豁免末段禁开仓
        if (reason == "dryx_zc_late" and config.DRYX_ZC_LATE_IGNORE_CUTOFF):
            return False
        # LATE290 属末段规则（290s 起），按配置豁免末段禁开仓
        if (reason == "dryx_late290" and config.DRYX_LATE290_IGNORE_CUTOFF):
            return False
        # STABLE 现为 150s 触发，默认不再豁免末段禁开仓（T≥240 的交叉不开仓）
        if (reason == "dryx_stable" and config.DRYX_STABLE_IGNORE_CUTOFF):
            return False
        # LEADDROP 的崩跌常发生在末段（240s 后），按配置豁免末段禁开仓
        if (reason == "dryx_leaddrop" and config.DRYX_LEADDROP_IGNORE_CUTOFF):
            return False
        # LATE-TAKE / MANY-CROSS 本身就在 285s/290s 触发，按配置豁免末段禁开仓
        if (reason == "dryx_late_take" and config.DRYX_LATE_TAKE_IGNORE_CUTOFF):
            return False
        if (reason == "dryx_many_cross" and config.DRYX_MANY_CROSS_IGNORE_CUTOFF):
            return False
        if elapsed < cut - 1e-9:
            return False
        key = (st.slug, "cutoff:" + str(reason))
        if time.time() - self._filter_log.get(key, 0.0) >= 30:
            self._filter_log[key] = time.time()
            log.info("DryX ⏭ 末段禁开仓 %s · elapsed=%.1fs ≥ %.0fs", reason, elapsed, cut)
            self._write({
                "event": "dryx_cutoff", "ts": round(time.time(), 3),
                "slug": st.slug, "reason": str(reason),
                "elapsed_s": round(elapsed, 2), "cutoff": round(cut, 1),
            })
        return True

    def _spread_sustain_ok(self, st, elapsed, tag):
        """v62_33 B：价差持续过滤。成交前 N 秒内每一拍价差都必须 ≤ 阈值。"""
        win = config.DRYX_MA_BREAK_SPREAD_SECONDS
        lim = config.DRYX_MA_BREAK_SPREAD_MAX
        if win <= 0 or lim <= 0:
            return True
        pts = [(e, s) for e, s in self._spread_hist if elapsed - e <= win + 1e-9]
        if not pts:
            return False
        worst = max(s for _, s in pts)
        if worst <= lim + 1e-9:
            return True
        key = (st.slug, tag)
        if time.time() - self._filter_log.get(key, 0.0) >= 30:
            self._filter_log[key] = time.time()
            log.info("DryX ⏭ %s 过滤 · 近%.0fs 最差价差=%.3f(限%.2f) 样本%d拍",
                     tag, win, worst, lim, len(pts))
            self._write({
                "event": "dryx_filtered", "ts": round(time.time(), 3),
                "slug": st.slug, "tag": tag, "elapsed_s": round(elapsed, 1),
                "spread": round(worst, 4), "window_s": round(win, 1),
                "samples": len(pts),
            })
        return False

    def _place_dipbuy_hedge(self, st, fill, elapsed):
        """v62_34：DIPBUY maker 成交后挂反方向 maker（默认 0.65×5）做对冲，每场一次。

        挂上即标记 placed（即使中途被撤或超时不成交也不补挂）；无 executor 时不动作。
        """
        if (not config.DRYX_DIPBUY_HEDGE_ENABLED or self.exec is None
                or st.dipbuy_hedge_placed):
            return
        hedge_side = "Down" if fill.side == "Up" else "Up"
        st.dipbuy_hedge_placed = True
        order = self._maker(
            st.tokens[hedge_side], hedge_side, config.DRYX_DIPBUY_HEDGE_PRICE,
            config.DRYX_DIPBUY_HEDGE_SHARES, "dryx_dipbuy_hedge",
            st.slug, st.end_ts)
        if order is None:
            log.error("DryX ❌ DIPBUY HEDGE 挂单失败 %s %s @%.2f x%.0f",
                      st.slug, hedge_side, config.DRYX_DIPBUY_HEDGE_PRICE,
                      config.DRYX_DIPBUY_HEDGE_SHARES)
            return
        st.dipbuy_hedge_id = order.order_id
        log.warning("DryX 🧷 DIPBUY HEDGE %s %s @%.2f x%.0f · 低吸%.2f份@%.2f 反向对冲 (order=%s)",
                    st.slug, hedge_side, config.DRYX_DIPBUY_HEDGE_PRICE,
                    config.DRYX_DIPBUY_HEDGE_SHARES, fill.shares, fill.price,
                    order.order_id)
        self._write({
            "event": "dryx_dipbuy_hedge_placed", "ts": round(time.time(), 3),
            "slug": st.slug, "side": hedge_side,
            "price": config.DRYX_DIPBUY_HEDGE_PRICE,
            "shares": config.DRYX_DIPBUY_HEDGE_SHARES,
            "dip_side": fill.side, "dip_shares": round(fill.shares, 4),
            "dip_price": round(fill.price, 4),
            "elapsed_s": round(elapsed, 2), "order_id": order.order_id,
        })

    def on_tick(self, feed):
        _restore_silenced_rule_flags()
        runtime_params.refresh()
        self._risk.roll()   # 跨日清零：长时间不重启也按自然日重置已实现亏损与停手状态
        market = feed.market
        if not market:
            return
        if self.exec is not None:
            update_books = getattr(self.exec, "update_books", None)
            if update_books is not None:
                update_books(feed.books)

        # 换市场了 → 初始化
        if self.state is None or self.state.slug != market["slug"]:
            # v62_39：新市场边界提交看板暂存的参数（保证每场参数恒定、无需重启）
            _applied = runtime_params.commit()
            if _applied:
                log.warning("DryX ⚙ PARAMS 本场生效 %s", ", ".join(_applied))
            # 换市场：撤掉上一场残留挂单（含预测单 maker），避免跨场裸挂
            if self.exec is not None:
                _new_slug = market["slug"]
                for o in self.exec.pending():
                    if getattr(o, "slug", "") and o.slug != _new_slug:
                        self.exec.cancel(o, "market_change")
            if self.state and not self.state.settled:
                self._settle(forced=True)
            bind_jsonl(market["slug"])   # 新市场：按北京时间档位切换数据包
            self.state = MarketState(
                slug=market["slug"], tokens=market["tokens"],
                start_ts=market["start_ts"], end_ts=market["end_ts"])
            self._prev_diff = None
            self._filter_log.clear()
            self._spread_hist = []
            # 启动保护：进程在某市场进行中启动时，交叉/前高等状态已缺失，
            # 本场只观察不下单，避免 0 交叉、破前高等规则误判。
            warm_elapsed = time.time() - float(market["start_ts"])
            if warm_elapsed > config.DRYX_WARMUP_SKIP_SECONDS:
                self.state.warmup = True
                log.warning("DryX 启动保护 %s · 半场启动 elapsed=%.1fs > %.0fs，"
                            "本场只观察不下单",
                            market["slug"], warm_elapsed,
                            config.DRYX_WARMUP_SKIP_SECONDS)
                self._write({
                    "event": "dryx_warmup_skip", "ts": round(time.time(), 3),
                    "slug": market["slug"],
                    "elapsed_s": round(warm_elapsed, 2),
                    "threshold": config.DRYX_WARMUP_SKIP_SECONDS,
                })
            log.info("DryX init %s", market["slug"])

        st = self.state
        if st.settled:   # 已结算：本场不再执行任何规则（等下一场切换）
            return
        now = time.time()
        up_book = feed.books.get(st.tokens["Up"]) or {}
        dn_book = feed.books.get(st.tokens["Down"]) or {}
        if now - float(up_book.get("ts") or 0) > config.STALE_SECONDS:
            return
        if now - float(dn_book.get("ts") or 0) > config.STALE_SECONDS:
            return
        up_bid, up_ask = up_book.get("bid"), up_book.get("ask")
        dn_bid, dn_ask = dn_book.get("bid"), dn_book.get("ask")
        if None in (up_bid, up_ask, dn_bid, dn_ask):
            return

        up_mid = (up_bid + up_ask) / 2
        dn_mid = (dn_bid + dn_ask) / 2
        st.up_mid = up_mid
        elapsed = now - st.start_ts
        up_spread = max(0.0, up_ask - up_bid)
        dn_spread = max(0.0, dn_ask - dn_bid)

        # ---------- 平台维护查询：每场查一次状态页，维护中整场不开仓、不计数 ----------
        if config.DRYX_STATUS_CHECK and not st.status_checked:
            st.status_checked = True
            if self._pm_maintenance():
                st.invalid = True
                log.warning("DryX %s Polymarket 状态页显示维护中 → 本场不交易，结果不计入统计", st.slug)
                self._write({
                    "event": "dryx_platform_maintenance", "ts": round(now, 3), "slug": st.slug,
                    "elapsed_s": round(elapsed, 2), "source": "status.polymarket.com",
                })

        # ---------- 平台维护/行情冻结检测：盘口两侧价格与数量长时间完全静止 → 判无效 ----------
        if config.DRYX_FROZEN_GUARD:
            _sig = (round(float(up_bid), 4), round(float(up_ask), 4),
                    round(float(dn_bid), 4), round(float(dn_ask), 4),
                    up_book.get("ask_sz"), up_book.get("bid_sz"),
                    dn_book.get("ask_sz"), dn_book.get("bid_sz"))
            if _sig == st.frozen_sig:
                if st.frozen_since is None:
                    st.frozen_since = now
            else:
                st.frozen_sig = _sig
                st.frozen_since = None
            if (not st.frozen_hit and st.frozen_since is not None
                    and now - st.frozen_since >= config.DRYX_FROZEN_MAX_SECONDS):
                st.frozen_hit = True
                st.invalid = True
                log.warning("DryX %s 行情冻结 %.0fs（疑似平台维护）→ 本场停止开仓，结果不计入统计",
                            st.slug, now - st.frozen_since)
                self._write({
                    "event": "dryx_market_frozen", "ts": round(now, 3), "slug": st.slug,
                    "elapsed_s": round(elapsed, 2),
                    "frozen_s": round(now - st.frozen_since, 1),
                    "threshold_s": config.DRYX_FROZEN_MAX_SECONDS,
                    "up_mid": round(up_mid, 4), "down_mid": round(dn_mid, 4),
                })

        # v62_33 B：维护近几秒价差序列（MA_BREAK 持续过滤用；二元盘口两侧价差镜像，取较大者）
        _keep_from = elapsed - max(config.DRYX_MA_BREAK_SPREAD_SECONDS, 4.0) - 1.0
        self._spread_hist = [p for p in self._spread_hist if p[0] >= _keep_from]
        self._spread_hist.append((elapsed, max(up_spread, dn_spread)))

        # ---------- 每秒一条状态：看板浮窗直接读数据包，不再扫巨型日志 ----------
        _sec = int(elapsed)
        if _sec != st.last_status_sec and 0 <= _sec <= 320:
            st.last_status_sec = _sec
            _fs = _fsig = _fpu = None
            if self._fair is not None:
                self._fair.update()
                _fs = self._fair.spot()
                _fsig = self._fair.sigma()
                if st.fair_strike is None and _fs:
                    st.fair_strike = _fs
                _fpu = self._fair.p_up(st.fair_strike, now, st.end_ts)
                st.fair_p_up = _fpu
            self._write({
                "event": "status", "ts": round(now, 3), "slug": st.slug,
                "elapsed_s": _sec,
                "up": round(up_mid, 4), "down": round(dn_mid, 4),
                "up_ask": round(float(up_ask), 4), "down_ask": round(float(dn_ask), 4),
                "spot": round(_fs, 2) if _fs else None,
                "strike": round(st.fair_strike, 2) if st.fair_strike else None,
                "sigma": round(_fsig, 4) if _fsig else None,
                "p_up": round(_fpu, 4) if _fpu is not None else None,
            })

        # 市场已结束：先结算并结束本 tick，结算后不再执行任何下单规则
        if now >= st.end_ts:
            self._settle()
            return

        # 已判定平台维护（行情冻结）：本场只写状态，不再执行任何下单规则
        if st.invalid:
            return

        # 全局时段跳过：这些北京开盘小时回测整体净亏（01/07/17/18/20 合计 -49.15），整场不交易
        # 例外：预测单 dryx_forecast150s 不受此限制
        _g_skip = False
        if config.DRYX_GLOBAL_SKIP_HOURS:
            _g_hour = time.gmtime(st.start_ts + 8 * 3600).tm_hour
            if _g_hour in config.DRYX_GLOBAL_SKIP_HOURS:
                _g_skip = True
                if not st.global_skip_logged:
                    st.global_skip_logged = True
                    log.info("DryX ⏭ 全局时段 %s · 开盘北京%02d时，其它规则整场不交易（预测单照常）",
                             st.slug, _g_hour)
                    self._write({"event": "dryx_global_skip", "ts": round(now, 3),
                                 "slug": st.slug, "open_hour": _g_hour,
                                 "elapsed_s": round(elapsed, 2),
                                 "forecast_exempt": True,
                                 "skip_hours": list(config.DRYX_GLOBAL_SKIP_HOURS)})

        # ---------- 手工指令（看板盘口按钮：maker 5 份 / taker $1）----------
        # 手工单不受全局禁行限制，也不受规则级拦截（反向拦截/同侧禁加仓/去重/末段/日限额/滑点）
        self._handle_manual_cmd(st, up_mid, dn_mid, up_ask, dn_ask, elapsed)

        # ---------- 预测单模式：dryx_forecast150s 为主，其它规则默认静默 ----------
        # 预测单不受全局禁行限制；挂单成交与逐秒状态仍要维护，否则看板持仓/待成交订单会停在旧值
        if config.DRYX_FORECAST_ONLY:
            self._poll_forecast_maker(st, elapsed)
            try:
                self._rule_forecast_early(st, up_mid, dn_mid, up_ask, dn_ask, elapsed, now)
            except Exception:
                log.exception("DryX 预测单异常 %s @%.1fs（本场跳过，不影响其它逻辑）", st.slug, elapsed)
                st.ep_done = True
            _extra_rules = getattr(config, "DRYX_FORECAST_EXTRA_RULES", None) or []
            if not _extra_rules:
                self._log_status(st, up_mid, dn_mid, elapsed)
                try:
                    self._track_cross_only(st, up_mid, dn_mid, elapsed, now)
                except Exception:
                    log.exception("DryX 交叉统计异常 %s @%.1fs（不影响下单）", st.slug, elapsed)
                return
            # 放行额外规则（stable / edgecross / cross100b / cross20）：临时静默其它规则开关后走完整流程，
            # 仍受全局禁行与各规则自身暂停时段约束
            _silence_non_extra_rule_flags()
            if _g_skip:
                _restore_silenced_rule_flags()
                self._log_status(st, up_mid, dn_mid, elapsed)
                return

        if _g_skip:
            return

        # ---------- 0.05 记录两侧 ask 历史最高（谁高记谁，只在创新高时落一条） ----------
        st.ask_peak_up = max(st.ask_peak_up, float(up_ask))
        st.ask_peak_dn = max(st.ask_peak_dn, float(dn_ask))
        ask_side, ask_val = ("Up", up_ask) if up_ask >= dn_ask else ("Down", dn_ask)
        st.max_ask_before = st.max_ask   # 保留更新前高点，供 CROSS10M 判“ask 创新高”
        if ask_val > st.max_ask:
            st.max_ask = ask_val
            st.max_ask_side = ask_side
            hi_book = up_book if ask_side == "Up" else dn_book
            hi_depth = hi_book.get("ask_sz")
            self._write({
                "event": "ask_high", "ts": round(time.time(), 3),
                "slug": st.slug, "side": ask_side,
                "ask": round(ask_val, 4), "elapsed_s": round(elapsed, 1),
                "spread": round(up_spread if ask_side == "Up" else dn_spread, 4),
                "depth": None if hi_depth is None else round(float(hi_depth), 2),
            })

        # ---------- 0. 轮询 maker 委托成交（taker 被拒后的 0.95 挂单） ----------
        tracked = {}
        if st.dryx_maker_id:
            tracked[st.dryx_maker_id] = "dryx"
        if st.zero_cross_id:
            tracked[st.zero_cross_id] = "zero_cross"
        if st.mc9_hedge_id:
            tracked[st.mc9_hedge_id] = "cross9"
        if st.zch_id:
            tracked[st.zch_id] = "zch"
        if st.lead_hedge_id:
            tracked[st.lead_hedge_id] = "leadhedge"
        if st.gap_hedge_id:
            tracked[st.gap_hedge_id] = "gaphedge"
        if st.gcmaker_id:
            tracked[st.gcmaker_id] = "gcmaker"
        if st.lead_low_id:
            tracked[st.lead_low_id] = "leadlow"
        if st.mab_hedge_id:
            tracked[st.mab_hedge_id] = "mabhedge"
        if st.dipbuy_id:
            tracked[st.dipbuy_id] = "dipbuy"
        if st.dipbuy_hedge_id:
            tracked[st.dipbuy_hedge_id] = "diphedge"
        if st.c10m_id:
            tracked[st.c10m_id] = "cross10m"
        if st.c10m_hedge_id:
            tracked[st.c10m_hedge_id] = "cross10mhdg"
        if st.x25_up_id:
            tracked[st.x25_up_id] = "x25"
        if st.x25_dn_id:
            tracked[st.x25_dn_id] = "x25"
        if st.x25_hedge_id:
            tracked[st.x25_hedge_id] = "x25hedge"
        if st.retrace_id:
            tracked[st.retrace_id] = "retrace"
        for _moid in st.manual_ids:
            tracked[_moid] = "manual"
        for _moid in st.dn20_add_ids:
            if _moid:
                tracked[_moid] = "dn20add"
        if st.dn69_id:
            tracked[st.dn69_id] = "opendn69"
        if st.dn69_hedge_id:
            tracked[st.dn69_hedge_id] = "opendn69hedge"
        x25_filled_sides = set()   # 本批 poll 中 DUAL25 0.18 成交的方向（用于对冲切换判断）
        if tracked and self.exec is not None:
            for fill in self.exec.poll_makers():
                kind = tracked.get(fill.order_id)
                if kind is None:
                    continue
                add = fill.shares * fill.price + fill.fee
                st.cost += add
                if fill.side == "Up":
                    st.up_shares += fill.shares
                    st.up_cost += add
                else:
                    st.down_shares += fill.shares
                    st.down_cost += add
                # 手工单单独记账：不参与规则同向加仓/去重拦截
                _fill_reason = getattr(fill, "reason", None) or kind or "maker"
                _is_manual_fill = (kind == "manual"
                                   or str(_fill_reason).startswith("manual"))
                if _is_manual_fill:
                    if fill.side == "Up":
                        st.manual_up_shares += fill.shares
                        st.manual_up_cost += add
                    else:
                        st.manual_down_shares += fill.shares
                        st.manual_down_cost += add
                else:
                    # 成交即写归属：供跨规则同侧禁加仓判断（忽略手工记录）
                    _cur_fr = st.side_first_reason.get(fill.side)
                    if not _cur_fr or str(_cur_fr).startswith("manual"):
                        st.side_first_reason[fill.side] = _fill_reason
                if kind == "zero_cross":
                    st.zero_cross_filled = True
                elif kind == "cross9":
                    st.mc9_hedge_done = True
                elif kind == "zch":
                    st.zch_done = True
                elif kind == "leadhedge":
                    st.lead_hedge_done = True
                elif kind == "mabhedge":
                    st.mab_hedge_done = True
                elif kind == "dipbuy":
                    st.dipbuy_done = True
                    self._place_dipbuy_hedge(st, fill, elapsed)
                elif kind == "diphedge":
                    st.dipbuy_hedge_done = True
                elif kind == "cross10m":
                    st.c10m_done = True
                elif kind == "cross10mhdg":
                    st.c10m_hedge_done = True
                elif kind == "gaphedge":
                    pass
                elif kind == "gcmaker":
                    # GAPCROSS 兜底 maker 成交：视为本次反转单已建仓，停止重试
                    st.gcmaker_done = True
                    st.gap_taker_at = elapsed
                    st.gap_retry_side = None
                elif kind == "leadlow":
                    # LEAD 低吸 maker 成交（假摔砸到挂单价）
                    st.dryx_triggered = True
                elif kind == "retrace":
                    st.retrace_done = True
                elif kind == "x25":
                    x25_filled_sides.add(fill.side)
                elif kind == "x25hedge":
                    st.x25_hedge_done = True
                elif kind == "dn20add":
                    # OPEN-DN20 倍投补挂单：成交仅记账，不改变规则状态（挂单一直保留）
                    pass
                elif kind == "opendn69":
                    # OPEN-DN69 Down maker 成交：标记已成交（结算计连输/暂停用）
                    st.dn69_filled = True
                    st.dn69_id = None
                elif kind == "opendn69hedge":
                    # 历史版本 Up 对冲 maker 成交（现已不再挂出）
                    pass
                elif kind == "dryx" and st.crosses == 0 and st.zch_entry is None:
                    # 无交叉 120s 建仓走 maker 成交时，同样视为建仓成功
                    st.zch_entry = fill.price
                    st.zch_side = fill.side
                if kind == "dryx" and st.lead_entry_side is None:
                    # 记录 120s 领先建仓（供“领先跌破阈值反向扫单”使用）
                    st.lead_entry_side = fill.side
                    st.lead_entry_price = fill.price
                    # 快照建仓时的领先方最低 ask（仅同向时），作为跌破反向扫单阈值
                    if (st.zero_lead_low_ask is not None
                            and st.zero_lead_low_side == fill.side):
                        st.lead_entry_low_ask = st.zero_lead_low_ask
                self._risk.record(add)
                log.warning("DryX ✅ %s FILL %s %s @%.2f x%.0f cost=$%.4f 今日累计$%.4f",
                            kind.upper(), st.slug, fill.side, fill.price,
                            fill.shares, add, self._risk.today_cost)
                self._write({
                    "event": {"dryx": "dryx_maker_fill",
                              "zero_cross": "dryx_zero_cross_fill",
                              "cross9": "dryx_cross9_hedge_fill",
                              "zch": "dryx_zc_hedge_fill",
                              "leadhedge": "dryx_lead_hedge_fill",
                              "mabhedge": "dryx_ma_break_hedge_fill",
                              "dipbuy": "dryx_dipbuy_fill",
                              "diphedge": "dryx_dipbuy_hedge_fill",
                              "cross10m": "dryx_cross10m_fill",
                              "cross10mhdg": "dryx_cross10m_hedge_fill",
                              "gaphedge": "dryx_gapcross_hedge_fill",
                              "gcmaker": "dryx_gapcross_fill",
                              "leadlow": "dryx_lead_low_fill",
                              "x25": "dryx_x25_fill",
                              "x25hedge": "dryx_x25_hedge_fill",
                              "manual": "manual_fill",
                              "dn20add": "dryx_open_dn20_add_fill",
                              "opendn69": "dryx_open_dn69_fill",
                              "opendn69hedge": "dryx_open_dn69_hedge_fill",
                              "retrace": "dryx_retrace_fill"}[kind],
                    "ts": round(time.time(), 3),
                    "slug": st.slug, "side": fill.side,
                    "price": round(fill.price, 4), "shares": fill.shares,
                    "cost": round(add, 4), "order_id": fill.order_id,
                })
                if fill.order_id in st.manual_hedge:
                    st.manual_hedge.pop(fill.order_id, None)
                    self._place_manual_hedge(st, fill, elapsed)
            alive_ids = {o.order_id for o in self.exec.pending()}
            if st.manual_ids:
                st.manual_ids = [i for i in st.manual_ids if i in alive_ids]
            if st.dryx_maker_id and st.dryx_maker_id not in alive_ids:
                st.dryx_maker_id = None
            if st.zero_cross_id and st.zero_cross_id not in alive_ids:
                st.zero_cross_id = None
            if st.mc9_hedge_id and st.mc9_hedge_id not in alive_ids:
                st.mc9_hedge_id = None
            if st.zch_id and st.zch_id not in alive_ids:
                st.zch_id = None
            if st.lead_hedge_id and st.lead_hedge_id not in alive_ids:
                st.lead_hedge_id = None
            if st.gap_hedge_id and st.gap_hedge_id not in alive_ids:
                st.gap_hedge_id = None
            if st.gcmaker_id and st.gcmaker_id not in alive_ids:
                st.gcmaker_id = None
            if st.lead_low_id and st.lead_low_id not in alive_ids:
                st.lead_low_id = None
            if st.mab_hedge_id and st.mab_hedge_id not in alive_ids:
                st.mab_hedge_id = None
            if st.dipbuy_id and st.dipbuy_id not in alive_ids:
                st.dipbuy_id = None
            if st.dipbuy_hedge_id and st.dipbuy_hedge_id not in alive_ids:
                st.dipbuy_hedge_id = None
            if st.c10m_id and st.c10m_id not in alive_ids:
                st.c10m_id = None
            if st.c10m_hedge_id and st.c10m_hedge_id not in alive_ids:
                st.c10m_hedge_id = None
            if st.x25_up_id and st.x25_up_id not in alive_ids:
                st.x25_up_id = None
            if st.x25_dn_id and st.x25_dn_id not in alive_ids:
                st.x25_dn_id = None
            if st.x25_hedge_id and st.x25_hedge_id not in alive_ids:
                st.x25_hedge_id = None
            if st.retrace_id and st.retrace_id not in alive_ids:
                st.retrace_id = None

            # DUAL25 限时撤单：从满足「窗口内 N 次交叉」的那个交叉点起算，
            # DRYX_DUAL25_CANCEL_SECONDS（默认 60s）内仍未成交的 0.18 挂单直接撤掉（本场不再补挂）
            if (config.DRYX_DUAL25_CANCEL_SECONDS > 0 and st.x25_placed_at is not None
                    and elapsed - st.x25_placed_at
                    >= config.DRYX_DUAL25_CANCEL_SECONDS - 1e-9):
                for x25_name, x25_attr in (("Up", "x25_up_id"), ("Down", "x25_dn_id")):
                    x25_oid = getattr(st, x25_attr)
                    if not x25_oid or x25_name in x25_filled_sides:
                        continue          # 已成交 / 已被对冲切换接管 → 不撤
                    x25_target = next((o for o in self.exec.pending()
                                       if o.order_id == x25_oid), None)
                    if x25_target is not None:
                        self.exec.cancel(x25_target, "x25_no_fill_timeout")
                    setattr(st, x25_attr, None)
                    log.warning("DryX ✂ DUAL25 未成交撤单 %s %s @%.2f · 触发交叉后 %.0fs "
                                "仍无成交（限 %.0fs）",
                                st.slug, x25_name, config.DRYX_DUAL25_PRICE,
                                elapsed - st.x25_placed_at,
                                config.DRYX_DUAL25_CANCEL_SECONDS)
                    self._write({
                        "event": "dryx_x25_cancel", "ts": round(now, 3),
                        "slug": st.slug, "side": x25_name,
                        "price": config.DRYX_DUAL25_PRICE,
                        "reason": "no_fill_timeout",
                        "since_cross_s": round(elapsed - st.x25_placed_at, 2),
                        "elapsed_s": round(elapsed, 2),
                    })

            # DUAL25 对冲切换：一侧 0.18 成交后，撤掉另一侧 0.18 挂单，改挂 0.75 完成对冲
            # 成本 0.18+0.75=0.93 → 结算必回 1.00，每份锁 0.07；若两侧都已成交则已自然对冲，无需再挂
            if (config.DRYX_X25_HEDGE_ENABLED and x25_filled_sides
                    and not st.x25_hedge_id and not st.x25_hedge_done
                    and len(x25_filled_sides) == 1):
                hedge_side = "Down" if "Up" in x25_filled_sides else "Up"
                hedge_pending_id = (st.x25_dn_id if hedge_side == "Down"
                                    else st.x25_up_id)
                hedge_target = (next((o for o in self.exec.pending()
                                      if o.order_id == hedge_pending_id), None)
                                if hedge_pending_id else None)
                if hedge_target is not None:
                    self.exec.cancel(hedge_target, "x25_hedge_switch")
                    if hedge_side == "Down":
                        st.x25_dn_id = None
                    else:
                        st.x25_up_id = None
                    order_hg = self._maker(
                        st.tokens[hedge_side], hedge_side,
                        float(config.DRYX_X25_HEDGE_PRICE),
                        float(config.DRYX_X25_HEDGE_SHARES), "dryx_x25hedge",
                        st.slug, st.end_ts)
                    if order_hg is not None:
                        st.x25_hedge_id = order_hg.order_id
                        st.x25_hedge_side = hedge_side
                        log.warning("DryX 🔁 DUAL25 对冲切换 %s · %s@%.2f 已成交 → "
                                    "撤 %s@%.2f 改挂 %s@%.2f x%.0f（锁 %.2f/份）",
                                    st.slug, next(iter(x25_filled_sides)),
                                    config.DRYX_DUAL25_PRICE, hedge_side,
                                    config.DRYX_DUAL25_PRICE, hedge_side,
                                    config.DRYX_X25_HEDGE_PRICE,
                                    float(order_hg.shares),
                                    1.0 - config.DRYX_DUAL25_PRICE
                                    - config.DRYX_X25_HEDGE_PRICE)
                        self._write({
                            "event": "dryx_x25_hedge_place", "ts": round(now, 3),
                            "slug": st.slug, "side": hedge_side,
                            "price": round(float(config.DRYX_X25_HEDGE_PRICE), 4),
                            "shares": float(order_hg.shares),
                            "filled_side": next(iter(x25_filled_sides)),
                            "elapsed_s": round(elapsed, 2),
                            "order_id": order_hg.order_id,
                        })
                    else:
                        log.error("DryX ❌ DUAL25 对冲挂单失败 %s %s @%.2f",
                                  st.slug, hedge_side, config.DRYX_X25_HEDGE_PRICE)

            # 低吸 DIPBUY：限时保留，市场进行到 DRYX_DIPBUY_CANCEL_SECONDS 仍未成交则撤单
            # （含部分成交时撤掉剩余部分）；撤后本场不再补挂。
            # 提前撤：反向（初始领先方）ask 已跌破 DRYX_DIPBUY_EARLY_CANCEL_ASK → 盘面剧烈反转，
            # 此时低吸单若成交属于「接飞刀」，直接撤掉。
            dp_rev_ask = None
            if st.dipbuy_side is not None:
                dp_rev_ask = dn_ask if st.dipbuy_side == "Up" else up_ask
            dp_early_cancel = (config.DRYX_DIPBUY_EARLY_CANCEL_ASK > 0
                               and dp_rev_ask is not None
                               and float(dp_rev_ask)
                               < config.DRYX_DIPBUY_EARLY_CANCEL_ASK - 1e-9)
            if (st.dipbuy_id and not st.dipbuy_done
                    and (elapsed >= config.DRYX_DIPBUY_CANCEL_SECONDS
                         or dp_early_cancel)):
                target = next((o for o in self.exec.pending()
                               if o.order_id == st.dipbuy_id), None)
                if target is not None:
                    self.exec.cancel(target, "dipbuy_lead_collapse" if dp_early_cancel
                                     else "dipbuy_hold_timeout")
                if dp_early_cancel:
                    log.warning("DryX ✂ DIPBUY 提前撤单 %s · 反向ask %.3f < %.3f，"
                                "盘面反转放弃低吸（%.0fs）",
                                st.slug, float(dp_rev_ask),
                                config.DRYX_DIPBUY_EARLY_CANCEL_ASK, elapsed)
                else:
                    log.info("DryX DIPBUY 超时撤单 %s · 挂单到 %.0fs 未成交，本场停止低吸",
                             st.slug, elapsed)
                self._write({
                    "event": "dryx_dipbuy_cancel", "ts": round(now, 3),
                    "slug": st.slug, "side": st.dipbuy_side,
                    "price": config.DRYX_DIPBUY_PRICE,
                    "reason": ("lead_collapse" if dp_early_cancel
                               else "hold_timeout"),
                    "rev_ask": (round(float(dp_rev_ask), 4)
                                if dp_rev_ask is not None else None),
                    "elapsed_s": round(elapsed, 2),
                })
                st.dipbuy_id = None

            # 0 交叉强趋势单：限时保留，超时仍未建仓则撤单并终止本场尝试
            if (st.zero_cross_id and not st.zero_cross_filled
                    and st.zero_cross_at is not None
                    and elapsed - st.zero_cross_at >= config.DRYX_ZERO_CROSS_HOLD_SECONDS):
                target = next((o for o in self.exec.pending()
                               if o.order_id == st.zero_cross_id), None)
                if target is not None:
                    self.exec.cancel(target, "zero_cross_hold_timeout")
                log.info("DryX ZERO-CROSS 未建仓撤单 %s · 保留 %.0fs 未成交，本场停止",
                         st.slug, elapsed - st.zero_cross_at)
                self._write({
                    "event": "dryx_zero_cross_cancel", "ts": round(now, 3),
                    "slug": st.slug, "side": st.zero_cross_side,
                    "price": getattr(target, "price", config.DRYX_ZERO_CROSS_PRICE),
                    "elapsed_s": round(elapsed, 2),
                    "hold_s": round(elapsed - st.zero_cross_at, 1),
                })
                st.zero_cross_id = None

            # CROSS10M：限时保留，超时未成交则撤单（本场不再补挂）
            if (st.c10m_id and not st.c10m_done and st.c10m_at is not None
                    and elapsed - st.c10m_at >= config.DRYX_CROSS10M_CANCEL_SECONDS):
                target = next((o for o in self.exec.pending()
                               if o.order_id == st.c10m_id), None)
                if target is not None:
                    self.exec.cancel(target, "cross10m_hold_timeout")
                log.info("DryX CROSS10M 超时撤单 %s · 保留 %.0fs 未成交，本场停止",
                         st.slug, elapsed - st.c10m_at)
                self._write({
                    "event": "dryx_cross10m_cancel", "ts": round(now, 3),
                    "slug": st.slug, "side": st.c10m_side,
                    "price": getattr(target, "price", st.c10m_price),
                    "elapsed_s": round(elapsed, 2),
                    "hold_s": round(elapsed - st.c10m_at, 1),
                })
                st.c10m_id = None

            # GAPCROSS 兜底 maker：限时未成交则撤单，避免残留在盘口
            if (st.gcmaker_id and st.gcmaker_at is not None
                    and elapsed - st.gcmaker_at >= config.DRYX_GAPCROSS_MAKER_HOLD):
                target = next((o for o in self.exec.pending()
                               if o.order_id == st.gcmaker_id), None)
                if target is not None:
                    self.exec.cancel(target, "gapcross_maker_timeout")
                log.info("DryX GAPCROSS 兜底 maker 超时撤单 %s %s · 保留 %.0fs",
                         st.slug, st.gcmaker_side, elapsed - st.gcmaker_at)
                self._write({
                    "event": "dryx_gapcross_maker_cancel", "ts": round(now, 3),
                    "slug": st.slug, "side": st.gcmaker_side,
                    "elapsed_s": round(elapsed, 2),
                    "hold_s": round(elapsed - st.gcmaker_at, 1),
                })
                st.gcmaker_id = None

        # ---------- 1. 监测交叉 ----------
        diff = up_mid - dn_mid
        if st.edge0 is None:          # 开盘第一拍的偏离度 |mid-0.5|（低初始偏离规则用）
            st.edge0 = abs(up_mid - 0.5)
            st.init_up_mid = up_mid
            st.init_dn_mid = dn_mid
            st.init_behind_side = ("Up" if up_mid < dn_mid
                                   else ("Down" if up_mid > dn_mid else None))
            st.init_lead_side = ("Up" if up_mid > dn_mid
                                 else ("Down" if up_mid < dn_mid else None))

        # ---------- 1.05 OPEN-DN20：开盘20s内第一拍 down 领先且 down ask≥0.55 → taker 买 down 5 份 ----------
        # 北京 08:00-11:59、19:00-20:59 开盘跳过；20s 后才接入只观察；一局一次，不补仓不对冲
        if config.DRYX_OPEN_DN_ENABLED and not st.dn20_seen:
            st.dn20_seen = True
            dn20_open = time.gmtime(st.start_ts + 8 * 3600)
            dn20_minute = dn20_open.tm_hour * 60 + dn20_open.tm_min
            dn20_skip = None
            if 6 * 60 <= dn20_minute < 13 * 60:
                dn20_skip = "beijing_06_13"
            elif 18 * 60 <= dn20_minute < 21 * 60:
                dn20_skip = "beijing_18_21"
            elif st.warmup:
                dn20_skip = "warmup"
            elif elapsed > config.DRYX_OPEN_DN_SECONDS + 1e-9:
                dn20_skip = "late_join"
            elif self._risk.tripped:
                dn20_skip = "risk_tripped"
            elif diff >= 0:
                dn20_skip = "not_down_lead"
            elif dn_ask is None or float(dn_ask) + 1e-9 < config.DRYX_OPEN_DN_MIN_ASK:
                dn20_skip = "ask_below"
            elif self.exec is None or not self._book_ok(dn_book, st, elapsed, "open_dn20"):
                dn20_skip = "book_gate"
            if dn20_skip is not None:
                log.info("DryX ⏭ OPEN-DN20 %s · 本场不执行（%s，开盘北京%02d:%02d，elapsed=%.1fs）",
                         st.slug, dn20_skip, dn20_open.tm_hour, dn20_open.tm_min, elapsed)
                self._write({
                    "event": "dryx_open_dn20_skip", "ts": round(now, 3),
                    "slug": st.slug, "reason": dn20_skip,
                    "open_hour": dn20_open.tm_hour, "open_minute": dn20_open.tm_min,
                    "elapsed_s": round(elapsed, 2),
                    "up_mid": round(up_mid, 4), "down_mid": round(dn_mid, 4),
                    "down_ask": round(float(dn_ask), 4) if dn_ask is not None else None,
                })
            else:
                dn20_price = max(float(dn_ask), config.MIN_BUY_PRICE)
                dn20_min = self._min_taker_shares(dn20_price)
                dn20_size = max(dn20_min, float(config.DRYX_OPEN_DN_SHARES))
                dn20_prev = st.cost
                dn20_ok = self._taker_buy(st, "Down", dn20_price, "dryx_open_dn20",
                                          elapsed, size=dn20_size, min_shares=dn20_min)
                dn20_cost = st.cost - dn20_prev
                if dn20_ok:
                    st.dn20_done = True
                    self._risk.record(dn20_cost)
                    log.warning("DryX ✅ OPEN-DN20 %s @%.1fs · 开盘首拍Down领先 ask=%.3f "
                                "→ taker 买 Down x%.2f cost=$%.4f",
                                st.slug, elapsed, dn20_price, dn20_size, dn20_cost)
                    self._write({
                        "event": "dryx_open_dn20", "ts": round(now, 3),
                        "slug": st.slug, "side": "Down",
                        "price": round(dn20_price, 4),
                        "shares": round(dn20_size, 2),
                        "up_mid": round(up_mid, 4), "down_mid": round(dn_mid, 4),
                        "elapsed_s": round(elapsed, 2),
                        "cost": round(dn20_cost, 4),
                    })
                    # 倍投场（>1 倍）：首笔成交后补挂 Down 0.10 共 5 份，成交与否都保留
                    if (self._size_mult("dryx_open_dn20") > 1.0
                            and not st.dn20_add_placed):
                        st.dn20_add_placed = True
                        for _add_px in (0.10,):
                            if self._reverse_blocked("Down", "dryx_open_dn20_add", st, elapsed):
                                continue
                            _add_od = self.exec.place_maker(
                                st.tokens.get("Down"), "Down", _add_px,
                                config.MIN_ORDER_SHARES, "dryx_open_dn20_add",
                                st.slug, int(st.end_ts))
                            if _add_od is None:
                                log.warning("DryX ⚠ OPEN-DN20 倍投补挂失败 %s Down @%.2f x%.2f",
                                            st.slug, _add_px, config.MIN_ORDER_SHARES)
                                continue
                            st.dn20_add_ids.append(getattr(_add_od, "order_id", None))
                            log.warning("DryX 🧷 OPEN-DN20 倍投补挂 %s Down @%.2f x%.2f",
                                        st.slug, _add_px, config.MIN_ORDER_SHARES)
                            self._write({
                                "event": "dryx_open_dn20_add", "ts": round(now, 3),
                                "slug": st.slug, "side": "Down",
                                "price": _add_px,
                                "shares": float(config.MIN_ORDER_SHARES),
                                "order_id": getattr(_add_od, "order_id", None),
                                "elapsed_s": round(elapsed, 2),
                            })
                else:
                    log.error("DryX ❌ OPEN-DN20 未成交 %s @%.1fs · 本场不再重试",
                              st.slug, elapsed)
        # ---------- 1.05b OPEN-DN69：开盘15s内 Down 领先、edge≥0.20、Down ask>0.70 → 挂 Down 0.48 x5 maker（20s 未成交撤单；连输2场当天停用） ----------
        if (config.DRYX_OPENDN69_ENABLED and not st.dn69_done
                and not st.warmup and not self._risk.tripped
                and not self._risk.rule_paused_today("dryx_open_dn69")
                and elapsed <= config.DRYX_OPENDN69_WINDOW_SECONDS + 1e-9):
            if (diff < 0
                    and abs(up_mid - 0.5) + 1e-9 >= config.DRYX_OPENDN69_MIN_EDGE
                    and dn_ask is not None
                    and float(dn_ask) > config.DRYX_OPENDN69_MIN_ASK + 1e-9
                    and self.exec is not None
                    and st.tokens.get("Down")):
                if self._reverse_blocked("Down", "dryx_open_dn69", st, elapsed):
                    st.dn69_done = True  # 反向拦截：本场不再尝试 OPEN-DN69
                else:
                    o69_sh = float(config.DRYX_OPENDN69_SHARES)
                    o69_dn = self.exec.place_maker(
                        st.tokens.get("Down"), "Down",
                        float(config.DRYX_OPENDN69_PRICE), o69_sh,
                        "dryx_open_dn69", st.slug, int(st.end_ts))
                    st.dn69_id = getattr(o69_dn, "order_id", None)
                    st.dn69_at = elapsed
                    st.dn69_done = bool(st.dn69_id)
                    log.warning("DryX 🧷 OPEN-DN69 %s @%.1fs · Down领先 edge=%.3f ask=%.3f "
                                "→ 挂 Down @%.2f x%.0f（%.0fs 未成交撤单）",
                                st.slug, elapsed, abs(up_mid - 0.5), float(dn_ask),
                                float(config.DRYX_OPENDN69_PRICE), o69_sh,
                                float(config.DRYX_OPENDN69_CANCEL_SECONDS))
                    self._write({
                        "event": "dryx_open_dn69", "ts": round(now, 3),
                        "slug": st.slug,
                        "up_mid": round(up_mid, 4), "down_mid": round(dn_mid, 4),
                        "down_ask": round(float(dn_ask), 4),
                        "elapsed_s": round(elapsed, 2),
                        "down_price": float(config.DRYX_OPENDN69_PRICE),
                        "shares": o69_sh,
                        "down_order_id": st.dn69_id,
                    })
        # OPEN-DN69 maker 超时撤单：挂出后 20s 内未成交则撤，避免残留在盘口
        if (self.exec is not None and st.dn69_id and st.dn69_at is not None
                and not st.dn69_filled
                and elapsed - st.dn69_at >= config.DRYX_OPENDN69_CANCEL_SECONDS - 1e-9):
            target = next((o for o in self.exec.pending()
                           if o.order_id == st.dn69_id), None)
            if target is not None:
                self.exec.cancel(target, "dn69_no_fill_timeout")
                log.info("DryX ⏱ OPEN-DN69 超时撤单 %s Down @%.2f · 保留 %.1fs",
                         st.slug, float(config.DRYX_OPENDN69_PRICE),
                         elapsed - st.dn69_at)
                self._write({
                    "event": "dryx_open_dn69_cancel", "ts": round(now, 3),
                    "slug": st.slug, "side": "Down",
                    "price": float(config.DRYX_OPENDN69_PRICE),
                    "hold_s": round(elapsed - st.dn69_at, 2),
                    "elapsed_s": round(elapsed, 2),
                })
            st.dn69_id = None
        # ---------- 1.06 EARLY-EDGE：开盘20s内 lead 方先摸到 edge≥0.20 → taker 买 lead 5 份 ----------
        # 北京 00:00-00:59 / 08:00-11:59 / 17:00-17:59 / 22:00-22:59 开盘暂停；触发即锁方向，拒单按 2s 冷却重试；一局一次，不补仓
        if config.DRYX_EARLY_EDGE_ENABLED and not st.eedge_done:
            if not st.eedge_seen:
                st.eedge_seen = True
                eedge_open = time.gmtime(st.start_ts + 8 * 3600)
                eedge_minute = eedge_open.tm_hour * 60 + eedge_open.tm_min
                eedge_pause_win = ""
                for _ws, _we in ((0, 60), (3 * 60, 4 * 60), (8 * 60, 12 * 60),
                                 (17 * 60, 18 * 60), (22 * 60, 23 * 60)):
                    if _ws <= eedge_minute < _we:
                        eedge_pause_win = "beijing_%02d_%02d" % (_ws // 60, _we // 60)
                        break
                if eedge_pause_win:
                    st.eedge_skip = eedge_pause_win
                    log.info("DryX ⏭ EARLY-EDGE %s · 本场暂停（%s，开盘北京%02d:%02d）",
                             st.slug, st.eedge_skip,
                             eedge_open.tm_hour, eedge_open.tm_min)
                    self._write({"event": "dryx_early_edge_skip", "ts": round(now, 3),
                                 "slug": st.slug, "reason": st.eedge_skip,
                                 "open_hour": eedge_open.tm_hour,
                                 "open_minute": eedge_open.tm_min})
            if not st.eedge_skip:
                if (st.eedge_triggered_at is None
                        and elapsed <= config.DRYX_EARLY_EDGE_SECONDS + 1e-9):
                    eedge_lead_mid = max(up_mid, dn_mid)
                    if eedge_lead_mid - 0.5 + 1e-9 >= config.DRYX_EARLY_EDGE_EDGE:
                        st.eedge_side = "Up" if up_mid > dn_mid else "Down"
                        st.eedge_triggered_at = now
                        log.info("DryX 🎯 EARLY-EDGE %s @%.1fs · %s 首触 edge=%.3f（mid=%.3f）",
                                 st.slug, elapsed, st.eedge_side,
                                 eedge_lead_mid - 0.5, eedge_lead_mid)
                if (st.eedge_triggered_at is not None
                        and now - st.eedge_last_try
                        >= config.DRYX_RETRY_SECONDS - 1e-9):
                    st.eedge_last_try = now
                    eedge_side = st.eedge_side or ("Up" if diff > 0 else "Down")
                    eedge_price = up_ask if eedge_side == "Up" else dn_ask
                    eedge_book = up_book if eedge_side == "Up" else dn_book
                    if self._risk.tripped:
                        log.info("DryX ⏭ EARLY-EDGE %s · 风控已触发，本场不执行", st.slug)
                    elif eedge_price is None:
                        log.info("DryX ⏭ EARLY-EDGE %s · %s ask 缺失，下拍再试",
                                 st.slug, eedge_side)
                    elif self.exec is None or not self._book_ok(
                            eedge_book, st, elapsed, "early_edge"):
                        log.info("DryX ⏭ EARLY-EDGE %s · 盘口闸门未通过（%s），下拍再试",
                                 st.slug, eedge_side)
                    else:
                        eedge_price = max(float(eedge_price), config.MIN_BUY_PRICE)
                        eedge_min = self._min_taker_shares(eedge_price)
                        eedge_size = max(eedge_min, float(config.DRYX_EARLY_EDGE_SHARES))
                        eedge_prev = st.cost
                        eedge_ok = self._taker_buy(st, eedge_side, eedge_price,
                                                   "dryx_early_edge", elapsed,
                                                   size=eedge_size,
                                                   min_shares=eedge_min)
                        eedge_cost = st.cost - eedge_prev
                        if eedge_ok:
                            st.eedge_done = True
                            self._risk.record(eedge_cost)
                            log.warning("DryX ✅ EARLY-EDGE %s @%.1fs · %s 首触edge≥%.2f "
                                        "ask=%.3f → taker 买 %s x%.2f cost=$%.4f",
                                        st.slug, elapsed, eedge_side,
                                        config.DRYX_EARLY_EDGE_EDGE, eedge_price,
                                        eedge_side, eedge_size, eedge_cost)
                            self._write({"event": "dryx_early_edge", "ts": round(now, 3),
                                         "slug": st.slug, "side": eedge_side,
                                         "price": round(eedge_price, 4),
                                         "shares": round(eedge_size, 2),
                                         "up_mid": round(up_mid, 4),
                                         "down_mid": round(dn_mid, 4),
                                         "elapsed_s": round(elapsed, 2),
                                         "cost": round(eedge_cost, 4)})
                        else:
                            log.error("DryX ❌ EARLY-EDGE 未成交 %s @%.1fs · %.0fs 后重试",
                                      st.slug, elapsed, config.DRYX_RETRY_SECONDS)
        # RETRACE：收集开盘前 5 拍 lead ask，取最低作「跌破基准」（ask 缺失则跳过该拍）
        if len(st.open_lead_asks) < 5:
            _la = up_ask if diff > 0 else dn_ask
            if _la is not None:
                st.open_lead_asks.append(float(_la))
                st.open_lead_ask_min = min(st.open_lead_asks)
        # EDGECROSS：收集开盘前 3 拍 edge（=|up_mid-0.5|），取最高作「高偏离基准」
        if len(st.ec_edges) < 3:
            st.ec_edges.append(abs(up_mid - 0.5))
            st.ec_edge_max = max(st.ec_edges)
        # 均线跟踪（每拍累计，记录各侧累计均值的最高值，供无交叉 120s 比价用）
        st.ma_up_sum += up_mid
        st.ma_up_n += 1
        st.ma_peak_up = max(st.ma_peak_up, st.ma_up_sum / st.ma_up_n)
        st.ma_dn_sum += dn_mid
        st.ma_dn_n += 1
        st.ma_peak_dn = max(st.ma_peak_dn, st.ma_dn_sum / st.ma_dn_n)
        st.up_mid_now = up_mid
        st.dn_mid_now = dn_mid
        # ---------- 1.5 领先方横盘监测：lead 方 ask 连续 DRYX_LEAD_FLAT_TICKS 拍维持同一价 → 写事件（只观察不下单） ----------
        # lead 方 = 当前 mid 较高一侧；同侧 ask 精确同价连续达阈值拍数（0.25s/拍）判为“横盘”。
        # 首次达标写事件，同一横盘段持续期间每 10s 心跳补写一次（ticks 持续累计）。
        flat_side = "Up" if diff > 0 else ("Down" if diff < 0 else None)
        flat_ask = (up_ask if flat_side == "Up"
                    else (dn_ask if flat_side == "Down" else None))
        if flat_side is None or flat_ask is None:
            st.lead_flat_count = 0
        elif (flat_side == st.lead_flat_side
              and flat_ask == st.lead_flat_price):
            st.lead_flat_count += 1
        else:
            st.lead_flat_side = flat_side
            st.lead_flat_price = flat_ask
            st.lead_flat_count = 1
        if (st.lead_flat_count >= config.DRYX_LEAD_FLAT_TICKS
                and (st.lead_flat_last_hit is None
                     or (elapsed - st.lead_flat_last_hit) >= 10.0)):
            st.lead_flat_last_hit = elapsed
            log.info("DryX LEAD-FLAT %s %s ask=%.3f 连续%d拍同价横盘",
                     st.slug, flat_side, flat_ask, st.lead_flat_count)
            self._write({
                "event": "dryx_lead_flat", "ts": round(now, 3),
                "slug": st.slug, "side": flat_side,
                "price": round(float(flat_ask), 4),
                "ticks": st.lead_flat_count,
                "up": round(up_mid, 4), "down": round(dn_mid, 4),
                "elapsed_s": round(elapsed, 2),
            })
        # CROSS100B：逐拍跟踪「区间内旧 lead 侧」的最高有效 ask（ask≥0.99 视为空盘口，忽略）
        # 北京 08:00-08:59、15:00-15:59 开盘整场暂停（回测：15时 -7.2、08时 -5.9 为最差两档）
        if (config.DRYX_CROSS100B_ENABLED and not st.c100b_done
                and not st.c100b_pause_logged
                and (self._hour_paused(st, 8, 9) or self._hour_paused(st, 15, 16))):
            st.c100b_pause_logged = True
            _c100_ph = "08-09" if self._hour_paused(st, 8, 9) else "15-16"
            log.info("DryX ⏭ CROSS100B %s · 本场暂停（北京%s点开盘）", st.slug, _c100_ph)
            self._write({"event": "dryx_cross100b_skip", "ts": round(now, 3),
                         "slug": st.slug, "reason": "beijing_hour_%s" % _c100_ph,
                         "elapsed_s": round(elapsed, 2)})
        if (config.DRYX_CROSS100B_ENABLED and not st.warmup and diff != 0
                and not self._hour_paused(st, 8, 9)
                and not self._hour_paused(st, 15, 16)):
            _c100_cur = "Up" if diff > 0 else "Down"
            if st.c100b_lead is None:
                st.c100b_lead = _c100_cur
            if _c100_cur == st.c100b_lead:
                _c100_ask = up_ask if _c100_cur == "Up" else dn_ask
                if _c100_ask is not None:
                    _c100_v = float(_c100_ask)
                    if (0 < _c100_v < 0.99
                            and (st.c100b_lead_max_ask is None
                                 or _c100_v > st.c100b_lead_max_ask)):
                        st.c100b_lead_max_ask = _c100_v
                    # 宽容单点摸高：ask ≥ 阈值只有「连续」超阈 ≥ BREACH_SECONDS 才否决本区间
                    if _c100_v >= config.DRYX_CROSS100B_OLD_LEAD_MAX_ASK - 1e-9:
                        if st.c100b_over_since is None:
                            st.c100b_over_since = elapsed
                        elif (elapsed - st.c100b_over_since
                              >= config.DRYX_CROSS100B_OLD_LEAD_BREACH_SECONDS - 1e-9):
                            st.c100b_breach_bad = True
                    else:
                        st.c100b_over_since = None
        if self._prev_diff is not None:
            # 严格反向穿越才算交叉：diff==0（两侧 mid 完全持平）是「无人领先」，不是交叉，
            # 也不覆盖符号状态（否则真正的穿越经过 0 时会被漏判）。
            # 1796020200 教训：t=20.9s 持平拍被误记成 Down 上穿，leader 永久锁在 Down 侧，
            # 导致 120s 追买恒判 dn_ask≈0.11 << 0.88，整场不激活。
            pd = 1 if self._prev_diff > 0 else -1
            cd = 1 if diff > 0 else (-1 if diff < 0 else 0)
            if cd and pd != cd:
                # prev>0 表示此前 Up 在上，现在 Down 追上来 → Down 从底部上穿
                # prev<0 表示此前 Down 在上，现在 Up 追上来 → Up 从底部上穿
                side = "down" if pd > 0 else "up"
                prev_cross_at = st.last_cross_at
                st.last_cross_at = elapsed
                st.last_cross_side = side
                st.crosses += 1
                # DUAL25 滚动窗口：记录交叉时刻（保留最近 32 个即可覆盖 25s 窗口）
                st.cross_hist.append(elapsed)
                if len(st.cross_hist) > 32:
                    del st.cross_hist[:-32]
                # DIPBUY 武装：交叉发生在窗口内（默认开盘前40s）才激活本场的低吸挂单；
                # 窗口内始终未交叉则 armed 保持 False，本场永不激活
                if elapsed <= config.DRYX_DIPBUY_CROSS_WINDOW:
                    st.dipbuy_armed = True
                    st.dipbuy_arm_at = elapsed
                log.info("DryX CROSS %s @%.1fs · 上穿=%s  up=%.3f down=%.3f",
                         st.slug, elapsed, side.upper(), up_mid, dn_mid)
                self._write({
                    "event": "dryx_cross", "ts": round(now, 3),
                    "slug": st.slug, "elapsed_s": round(elapsed, 2),
                    "up_mid": round(up_mid, 4), "down_mid": round(dn_mid, 4),
                    "cross_side": side,
                })
                # ---------- CROSS100B：≥GAP 秒不交叉（区间内旧 lead ask 全程<阈值）→ taker 新 lead 5 份（平注） ----------
                # 新交叉出现 → 之前未完成的重试意图失效（避免用过期的方向追单）
                if config.DRYX_CROSS100B_ENABLED and st.c100b_retry_side:
                    st.c100b_retry_side = None
                if (config.DRYX_CROSS100B_ENABLED and not st.warmup
                        and not self._hour_paused(st, 8, 9)
                        and not self._hour_paused(st, 15, 16)
                        and not st.c100b_done and not self._risk.tripped):
                    c100_t1 = st.c100b_last_cross_e
                    c100_gap = elapsed - c100_t1
                    if (c100_gap >= config.DRYX_CROSS100B_GAP_SECONDS - 1e-9
                            and c100_t1 <= config.DRYX_CROSS100B_T1_MAX_SECONDS + 1e-9
                            and elapsed < config.DRYX_TAKER_CUTOFF_SECONDS
                            and st.c100b_lead_max_ask is not None
                            and not st.c100b_breach_bad):
                        c100_side = "Up" if side == "up" else "Down"
                        c100_ask = up_ask if c100_side == "Up" else dn_ask
                        c100_book = up_book if c100_side == "Up" else dn_book
                        if (c100_ask is not None
                                and float(c100_ask) <= config.DRYX_CROSS100B_ENTRY_MAX_ASK + 1e-9
                                and self._book_ok(c100_book, st, elapsed, "cross100b")):
                            c100_price = max(float(c100_ask), config.MIN_BUY_PRICE)
                            c100_min = self._min_taker_shares(c100_price)
                            c100_size = max(c100_min, float(config.DRYX_CROSS100B_SHARES))
                            prev_cost = st.cost
                            ok_c100 = self._taker_buy(st, c100_side, c100_price,
                                                      "dryx_cross100b", elapsed,
                                                      size=c100_size,
                                                      min_shares=c100_min,
                                                      apply_mult=False)
                            add_c100 = st.cost - prev_cost
                            if ok_c100:
                                st.c100b_done = True
                                self._risk.record(add_c100)
                                log.warning(
                                    "DryX ✅ CROSS100B %s %s @%.3f x%.2f cost=$%.4f · "
                                    "间隔%.0fs 旧lead最高ask=%.3f",
                                    st.slug, c100_side, c100_price, c100_size, add_c100,
                                    c100_gap, st.c100b_lead_max_ask)
                                self._write({
                                    "event": "dryx_cross100b", "ts": round(now, 3),
                                    "slug": st.slug, "side": c100_side,
                                    "price": round(c100_price, 4),
                                    "shares": round(c100_size, 2),
                                    "t1_s": round(c100_t1, 2),
                                    "gap_s": round(c100_gap, 2),
                                    "old_lead_max_ask": round(st.c100b_lead_max_ask, 4),
                                    "elapsed_s": round(elapsed, 2),
                                    "cost": round(add_c100, 4),
                                })
                            else:
                                if config.DRYX_CROSS100B_RETRY_MAX > 0:
                                    st.c100b_retry_side = c100_side
                                    st.c100b_retry_at = elapsed
                                    log.info("DryX 🔁 CROSS100B 待重试 %s %s @%.1fs "
                                             "（最多%d次 · 间隔%.1fs · 抬价%.2f）",
                                             st.slug, c100_side, elapsed,
                                             config.DRYX_CROSS100B_RETRY_MAX,
                                             config.DRYX_CROSS100B_RETRY_SECONDS,
                                             config.DRYX_CROSS100B_RETRY_BUMP)
                                else:
                                    log.error("DryX ❌ CROSS100B 未成交/让路 %s @%.1fs · 本场不再追",
                                              st.slug, elapsed)
                        elif (c100_ask is not None
                              and float(c100_ask) <= config.DRYX_CROSS100B_ENTRY_MAX_ASK + 1e-9
                              and config.DRYX_CROSS100B_RETRY_MAX > 0):
                            # 交叉瞬间点差/深度常临时变宽 → 进入延迟重试，等盘口收敛再吃
                            st.c100b_retry_side = c100_side
                            st.c100b_retry_at = elapsed
                            log.info("DryX 🔁 CROSS100B 闸门未过待重试 %s %s @%.1fs "
                                     "（点差/深度，%.1fs 后再试）",
                                     st.slug, c100_side, elapsed,
                                     config.DRYX_CROSS100B_RETRY_SECONDS)
                # 交叉后重置 tracker：新区间起点=本次交叉，新 lead=交叉后方向
                if config.DRYX_CROSS100B_ENABLED:
                    st.c100b_last_cross_e = elapsed
                    st.c100b_lead = "Up" if side == "up" else "Down"
                    st.c100b_lead_max_ask = None
                    st.c100b_over_since = None
                    st.c100b_breach_bad = False
                    _c100_reset_ask = up_ask if st.c100b_lead == "Up" else dn_ask
                    if _c100_reset_ask is not None and float(_c100_reset_ask) < 0.99:
                        st.c100b_lead_max_ask = float(_c100_reset_ask)
                # ---------- 长间隔上穿：距上次交叉 >N 秒（首次看开盘→首交叉）→ 立刻 taker 新 lead 5 份，
                # 随后在反方向挂 maker 0.08×5。即使交叉后新 lead 立刻回落，也照买不误。
                gc_gap = (elapsed if prev_cross_at is None else (elapsed - prev_cross_at))
                if (config.DRYX_GAPCROSS_ENABLED and not self._risk.tripped
                        and st.crosses >= config.DRYX_GAPCROSS_MIN_CROSSES
                        and gc_gap > config.DRYX_GAPCROSS_SECONDS
                        and elapsed <= config.DRYX_GAPCROSS_MAX_ELAPSED):
                    gc_side = "Up" if side == "up" else "Down"
                    gc_ask = up_ask if gc_side == "Up" else dn_ask
                    if gc_ask is not None:
                        gc_price = max(gc_ask, config.MIN_BUY_PRICE)
                        prev_cost = st.cost
                        ok_gc = self._taker_buy(st, gc_side, gc_price, "dryx_gapcross",
                                                elapsed,
                                                size=config.DRYX_GAPCROSS_SHARES)
                        actual_gc = st.cost - prev_cost
                        if ok_gc:
                            st.gap_taker_at = elapsed
                            st.gap_retry_side = None   # 已成交：清掉待重试标记
                            self._risk.record(actual_gc)
                            log.warning("DryX ✅ GAP-CROSS TAKER %s %s @%.3f x%.2f "
                                        "cost=$%.4f · 间隔%.0fs (>%.0fs)",
                                        st.slug, gc_side, gc_price,
                                        config.DRYX_GAPCROSS_SHARES, actual_gc,
                                        gc_gap, config.DRYX_GAPCROSS_SECONDS)
                            self._write({
                                "event": "dryx_gapcross", "ts": round(now, 3),
                                "slug": st.slug, "side": gc_side,
                                "price": round(gc_price, 4),
                                "shares": config.DRYX_GAPCROSS_SHARES,
                                "gap_s": round(gc_gap, 1),
                                "cost": round(actual_gc, 4),
                                "elapsed_s": round(elapsed, 2),
                                "crosses": st.crosses,
                            })
                            gc_opp = "Down" if gc_side == "Up" else "Up"
                            if self.exec is not None and st.gap_hedge_id is None:
                                order_gc = self._maker(
                                    st.tokens[gc_opp], gc_opp,
                                    config.DRYX_GAPCROSS_HEDGE_PRICE,
                                    config.DRYX_GAPCROSS_HEDGE_SHARES,
                                    "dryx_gapcross_hedge", st.slug, st.end_ts)
                                if order_gc is not None:
                                    st.gap_hedge_id = order_gc.order_id
                                    log.warning("DryX 🧷 GAP-CROSS HEDGE %s %s @%.2f x%.0f "
                                                "(order=%s)", st.slug, gc_opp,
                                                config.DRYX_GAPCROSS_HEDGE_PRICE,
                                                config.DRYX_GAPCROSS_HEDGE_SHARES,
                                                order_gc.order_id)
                                    self._write({
                                        "event": "dryx_gapcross_hedge_placed",
                                        "ts": round(now, 3),
                                        "slug": st.slug, "side": gc_opp,
                                        "price": config.DRYX_GAPCROSS_HEDGE_PRICE,
                                        "shares": config.DRYX_GAPCROSS_HEDGE_SHARES,
                                        "lead_side": gc_side,
                                        "elapsed_s": round(elapsed, 2),
                                        "order_id": order_gc.order_id,
                                    })
                        else:
                            # FAK 被拒（盘口无深度）：先改挂 maker 兜底（等成交，限时撤），
                            # 若未启用兜底再走「按最新 ask 重试」老路径。
                            gc_fallback = False
                            if (config.DRYX_GAPCROSS_MAKER_FALLBACK and self.exec is not None
                                    and st.gcmaker_id is None and st.gap_taker_at is None):
                                mk_price = max(config.MIN_BUY_PRICE,
                                               round(float(gc_ask) - config.DRYX_GAPCROSS_MAKER_OFFSET, 2))
                                order_mk = self._maker(
                                    st.tokens[gc_side], gc_side, mk_price,
                                    config.DRYX_GAPCROSS_SHARES,
                                    "dryx_gapcross_maker", st.slug, st.end_ts)
                                if order_mk is not None:
                                    gc_fallback = True
                                    st.gcmaker_id = order_mk.order_id
                                    st.gcmaker_side = gc_side
                                    st.gcmaker_at = elapsed
                                    log.warning("DryX 🧷 GAP-CROSS MAKER 兜底 %s %s @%.2f x%.0f "
                                                "· FAK 无深度，改挂单等成交（保留 %.0fs）",
                                                st.slug, gc_side, mk_price,
                                                config.DRYX_GAPCROSS_SHARES,
                                                config.DRYX_GAPCROSS_MAKER_HOLD)
                                    self._write({
                                        "event": "dryx_gapcross_maker_placed",
                                        "ts": round(now, 3),
                                        "slug": st.slug, "side": gc_side,
                                        "price": round(mk_price, 4),
                                        "shares": config.DRYX_GAPCROSS_SHARES,
                                        "ask": round(float(gc_ask), 4),
                                        "elapsed_s": round(elapsed, 2),
                                        "order_id": order_mk.order_id,
                                    })
                            if (not gc_fallback
                                    and config.DRYX_GAPCROSS_RETRY_MAX > 0
                                    and st.gap_retry_n < config.DRYX_GAPCROSS_RETRY_MAX):
                                st.gap_retry_side = gc_side
                                st.gap_retry_at = elapsed
                                log.warning("DryX 🔁 GAP-CROSS 未成交 %s %s · 登记重试 0/%d"
                                            "（%.0fs 后按最新 ask 重试）",
                                            st.slug, gc_side,
                                            config.DRYX_GAPCROSS_RETRY_MAX,
                                            config.DRYX_GAPCROSS_RETRY_SECONDS)
                                self._write({
                                    "event": "dryx_gapcross_retry",
                                    "ts": round(now, 3),
                                    "slug": st.slug, "side": gc_side,
                                    "ask": round(float(gc_ask), 4),
                                    "retry_n": st.gap_retry_n,
                                    "elapsed_s": round(elapsed, 2),
                                })
                            elif not gc_fallback:
                                log.error("DryX ❌ GAP-CROSS TAKER 未成交 %s · 重试已用尽",
                                          st.slug)
        if diff != 0:          # 只保留最后一个非零符号：持平拍不覆盖，避免穿越被 0 吞掉
            self._prev_diff = diff

        # ---------- 0.1 0 交叉期间记录 lead 方最低 ask（交叉>0 后冻结，供 0 交叉订单逻辑与看板展示） ----------
        # 仅在 crosses==0 时更新：一旦出现第一次交叉（crosses>=1）就永久冻结，不再记录。
        if st.crosses == 0:
            zl_leader = "up" if diff > 0 else ("down" if diff < 0 else None)
            if zl_leader is not None:
                zl_ask = up_ask if zl_leader == "up" else dn_ask
                if (zl_ask is not None
                        and (st.zero_lead_low_ask is None or zl_ask < st.zero_lead_low_ask)):
                    st.zero_lead_low_ask = zl_ask
                    st.zero_lead_low_side = "Up" if zl_leader == "up" else "Down"
                    st.zero_lead_low_at = elapsed
                    self._write({
                        "event": "ask_low", "ts": round(now, 3),
                        "slug": st.slug,
                        "side": st.zero_lead_low_side,
                        "ask": round(zl_ask, 4),
                        "elapsed_s": round(elapsed, 1),
                    })

        # ---------- 0.2 开盘高偏离：edge≥0.4 → 领先方 taker 5 份（一局一次） ----------
        # edge = |up_mid - 0.5|（与看板同口径）；只在开盘后 DRYX_START_EDGE_SECONDS 内判断，
        # 成交即停手本规则，未成交按 DRYX_RETRY_SECONDS 冷却重试直到窗口结束。
        se_edge = abs(up_mid - 0.5)
        se_retry_ok = (st.start_edge_at is None
                       or (elapsed - st.start_edge_at) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_START_EDGE_ENABLED and not st.start_edge_done
                and not st.warmup and not self._risk.tripped
                and elapsed <= config.DRYX_START_EDGE_SECONDS
                and se_edge >= config.DRYX_START_EDGE_MIN - 1e-9
                and se_retry_ok):
            se_side = "Up" if diff > 0 else ("Down" if diff < 0 else None)
            if se_side is not None:
                se_ask = up_ask if se_side == "Up" else dn_ask
                se_book = up_book if se_side == "Up" else dn_book
                if se_ask is not None and self._book_ok(se_book, st, elapsed, "start_edge"):
                    se_price = max(float(se_ask), config.MIN_BUY_PRICE)
                    se_shares = float(config.DRYX_START_EDGE_SHARES)
                    st.start_edge_at = elapsed
                    prev_cost = st.cost
                    ok_se = self._taker_buy(st, se_side, se_price, "dryx_start_edge",
                                            elapsed, size=se_shares)
                    actual_se = st.cost - prev_cost
                    if ok_se:
                        st.start_edge_done = True
                        self._risk.record(actual_se)
                        log.warning("DryX ✅ START-EDGE TAKER %s %s @%.3f x%.2f "
                                    "cost=$%.4f · edge=%.3f %.1fs",
                                    st.slug, se_side, se_price, se_shares,
                                    actual_se, se_edge, elapsed)
                        self._write({
                            "event": "dryx_start_edge", "ts": round(now, 3),
                            "slug": st.slug, "side": se_side,
                            "price": round(se_price, 4),
                            "shares": round(se_shares, 2),
                            "edge": round(se_edge, 4),
                            "elapsed_s": round(elapsed, 2),
                            "cost": round(actual_se, 4),
                        })
                    else:
                        log.error("DryX ❌ START-EDGE TAKER 未成交 %s · %.0fs 后重试",
                                  st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 0.2b EDGECROSS：开盘前3拍最高 edge≥阈值 + 35s 内首次交叉 → taker 开盘落后方 5 份 ----------
        # 与 START_EDGE 独立运行。开盘落后方（init_behind_side）在首次交叉后变为领先方，
        # 用交叉时刻该方 ask 市价 taker，赌动量延续。仅首次交叉（crosses==1）且发生在 SECONDS 内才激活，
        # 失败按 DRYX_RETRY_SECONDS 冷却重试到窗口末，成交即本场 done。
        # 北京 20:00-20:59 开盘整场暂停
        if (config.DRYX_EDGECROSS_ENABLED and not st.ec_done
                and not st.ec_pause_logged and self._hour_paused(st, 20, 21)):
            st.ec_pause_logged = True
            log.info("DryX ⏭ EDGECROSS %s · 本场暂停（北京20:00-21:00开盘）", st.slug)
            self._write({"event": "dryx_edgecross_skip", "ts": round(now, 3),
                         "slug": st.slug, "reason": "beijing_20_21",
                         "elapsed_s": round(elapsed, 2)})
        if (config.DRYX_EDGECROSS_ENABLED and not st.ec_done
                and not self._hour_paused(st, 20, 21)
                and not st.warmup and not self._risk.tripped
                and st.ec_edge_max is not None
                and st.ec_edge_max >= config.DRYX_EDGECROSS_MIN_EDGE - 1e-9
                and st.init_behind_side is not None
                and st.crosses == 1
                and st.last_cross_at is not None
                and st.last_cross_at <= config.DRYX_EDGECROSS_SECONDS
                and elapsed <= config.DRYX_EDGECROSS_SECONDS
                and (st.ec_last is None
                     or (elapsed - st.ec_last) >= config.DRYX_RETRY_SECONDS)):
            ec_side = st.init_behind_side
            ec_ask = up_ask if ec_side == "Up" else dn_ask
            ec_book = up_book if ec_side == "Up" else dn_book
            if ec_ask is not None and self._book_ok(ec_book, st, elapsed, "edgecross"):
                ec_price = max(float(ec_ask), config.MIN_BUY_PRICE)
                ec_shares = float(config.DRYX_EDGECROSS_SHARES)
                st.ec_last = elapsed
                prev_cost = st.cost
                ok_ec = self._taker_buy(st, ec_side, ec_price, "dryx_edgecross",
                                        elapsed, size=ec_shares)
                actual_ec = st.cost - prev_cost
                if ok_ec:
                    st.ec_done = True
                    self._risk.record(actual_ec)
                    log.warning("DryX ✅ EDGECROSS TAKER %s %s @%.3f x%.2f "
                                "cost=$%.4f · open_edge_max=%.3f cross@%.1fs %.1fs",
                                st.slug, ec_side, ec_price, ec_shares, actual_ec,
                                st.ec_edge_max, st.last_cross_at, elapsed)
                    self._write({
                        "event": "dryx_edgecross", "ts": round(now, 3),
                        "slug": st.slug, "side": ec_side,
                        "price": round(ec_price, 4),
                        "shares": round(ec_shares, 2),
                        "open_edge_max": round(st.ec_edge_max, 4),
                        "cross_at": round(st.last_cross_at, 2),
                        "elapsed_s": round(elapsed, 2),
                        "cost": round(actual_ec, 4),
                    })
                else:
                    log.error("DryX ❌ EDGECROSS TAKER 未成交 %s · %.0fs 后重试",
                              st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 0.3 低初始偏离 → 74s 后仍未交叉却突然偏离：taker $1（每场一次） ----------
        # 条件：开盘第一拍 edge0 ≤ 0.05、elapsed ≥ 74s、交叉次数仍为 0、当前 edge ≥ 0.4
        lowedge_retry_ok = (st.lowedge_last is None
                            or (elapsed - st.lowedge_last) >= config.DRYX_RETRY_SECONDS)
        lowedge_edge = abs(up_mid - 0.5)
        if (config.DRYX_LOWEDGE_ENABLED and self.exec is not None
                and not st.warmup and not st.lowedge_done
                and st.crosses == 0
                and st.edge0 is not None
                and st.edge0 <= config.DRYX_LOWEDGE_INIT_MAX
                and elapsed >= config.DRYX_LOWEDGE_SECONDS
                and lowedge_edge >= config.DRYX_LOWEDGE_EDGE
                and lowedge_retry_ok and not self._risk.tripped):
            le_side = "up" if diff > 0 else "down"
            le_ask = up_ask if le_side == "up" else dn_ask
            le_book = up_book if le_side == "up" else dn_book
            if le_ask is not None and float(le_ask) > config.DRYX_LOWEDGE_MAX_ASK + 1e-9:
                # ask 过高 → 不追（避免高价接回落后全损）
                key = (st.slug, "lowedge_maxask")
                if time.time() - self._filter_log.get(key, 0.0) >= 30:
                    self._filter_log[key] = time.time()
                    log.info("DryX ⏭ lowedge 过滤 %s · 领先ask%.3f > 上限%.2f",
                             st.slug, float(le_ask), config.DRYX_LOWEDGE_MAX_ASK)
            elif le_ask is not None and self._book_ok(le_book, st, elapsed, "lowedge"):
                le_name = "Up" if le_side == "up" else "Down"
                le_price = max(float(le_ask), config.MIN_BUY_PRICE)
                le_min = self._min_taker_shares(le_price)
                le_size = max(le_min, 5.0)
                prev_cost = st.cost
                st.lowedge_last = elapsed
                ok_le = self._taker_buy(st, le_name, le_price, "dryx_lowedge",
                                        elapsed, size=le_size, min_shares=le_min)
                add_le = st.cost - prev_cost
                if ok_le:
                    st.lowedge_done = True
                    self._risk.record(add_le)
                    log.warning("DryX ✅ LOW-EDGE %s %s @%.3f x%.2f cost=$%.4f · "
                                "开盘edge%.3f ≤%.2f，%.0fs 后 edge%.3f，交叉0次",
                                st.slug, le_name, le_price, le_size, add_le,
                                st.edge0, config.DRYX_LOWEDGE_INIT_MAX,
                                elapsed, lowedge_edge)
                    self._write({
                        "event": "dryx_lowedge", "ts": round(now, 3),
                        "slug": st.slug, "side": le_name,
                        "price": round(le_price, 4),
                        "shares": round(le_size, 2),
                        "edge0": round(st.edge0, 4),
                        "edge": round(lowedge_edge, 4),
                        "crosses": st.crosses,
                        "elapsed_s": round(elapsed, 2),
                        "cost": round(add_le, 4),
                    })
                else:
                    log.error("DryX ❌ LOW-EDGE TAKER 未成交 %s · %.0fs 后重试",
                              st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 0.32 RETRACE：开盘 N 秒后 0 交叉，lead ask 跌破开盘前5拍最低 → maker 反向 ----------
        # 条件：0 交叉、elapsed ≥ SECONDS、当前 lead ask 严格低于「开盘前 5 拍最低 lead ask」
        # 动作：在 lead 的反方向挂 maker（价 = 1 - lead_ask - OFFSET）× SHARES，一局一次，失败冷却重试
        retrace_retry_ok = (st.retrace_last is None
                            or (elapsed - st.retrace_last) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_RETRACE_ENABLED and self.exec is not None
                and not st.warmup and not st.retrace_done
                and st.crosses == 0
                and st.open_lead_ask_min is not None
                and elapsed >= config.DRYX_RETRACE_SECONDS
                and retrace_retry_ok and not self._risk.tripped):
            rt_side = "up" if diff > 0 else "down"
            rt_ask = up_ask if rt_side == "up" else dn_ask
            _rt_drop = st.open_lead_ask_min - float(rt_ask) if rt_ask is not None else 0.0
            if (rt_ask is not None
                    and float(rt_ask) < st.open_lead_ask_min - 1e-9
                    and _rt_drop >= config.DRYX_RETRACE_MIN_DROP - 1e-9):
                rt_drop = _rt_drop
                opp = "Down" if rt_side == "up" else "Up"
                rt_price = round(1.0 - float(rt_ask) - config.DRYX_RETRACE_OFFSET, 4)
                rt_price = max(rt_price, config.MIN_BUY_PRICE)
                rt_shares = config.DRYX_RETRACE_SHARES
                st.retrace_last = elapsed
                rid = self._maker(st.tokens[opp], opp, rt_price,
                                            rt_shares, "dryx_retrace",
                                            st.slug, st.end_ts)
                if rid:
                    st.retrace_id = rid.order_id   # 取字符串 id（对齐 x25），否则 tracked/alive_ids 匹配不上且 _write 序列化报错
                    st.retrace_side = opp
                    st.retrace_price = rt_price
                    st.retrace_done = True
                    log.warning("DryX ✅ RETRACE %s %s @%.3f x%.0f · "
                                "lead %s ask %.3f 跌破开盘前5拍最低 %.3f drop=%.3f（0交叉，%.0fs）",
                                st.slug, opp, rt_price, rt_shares,
                                rt_side.upper(), float(rt_ask),
                                st.open_lead_ask_min, rt_drop, elapsed)
                    self._write({
                        "event": "dryx_retrace_place", "ts": round(now, 3),
                        "slug": st.slug, "side": opp,
                        "price": round(rt_price, 4),
                        "shares": rt_shares,
                        "lead_side": rt_side,
                        "lead_ask": round(float(rt_ask), 4),
                        "open_lead_ask_min": round(st.open_lead_ask_min, 4),
                        "drop": round(rt_drop, 4),
                        "crosses": st.crosses,
                        "elapsed_s": round(elapsed, 2),
                        "order_id": rid.order_id,
                    })
                else:
                    log.error("DryX ❌ RETRACE 挂单失败 %s · %.0fs 后重试",
                              st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 0.35 开盘窄幅偏离 + 0 交叉 45s 强斜率：领先方 taker 5 份（每场一次） ----------
        # 条件：开盘第一拍 edge0 ∈ [LO, HI]、0 交叉且 elapsed ≥ 45s、
        #       领先方累计均线 / 该侧开盘首拍 mid ≥ 斜率门槛（0 交叉时累计均线即本段均线）
        open45_retry_ok = (st.open45_last is None
                           or (elapsed - st.open45_last) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_OPEN45_ENABLED and self.exec is not None
                and not st.warmup and not st.open45_done
                and st.crosses == 0
                and st.edge0 is not None
                and config.DRYX_OPEN45_EDGE_LO <= st.edge0 <= config.DRYX_OPEN45_EDGE_HI
                and elapsed >= config.DRYX_OPEN45_SECONDS
                and open45_retry_ok and not self._risk.tripped):
            o45_side = "up" if diff > 0 else ("down" if diff < 0 else None)
            if o45_side is not None:
                o45_init = st.init_up_mid if o45_side == "up" else st.init_dn_mid
                o45_ma = ((st.ma_up_sum / st.ma_up_n) if o45_side == "up"
                          else (st.ma_dn_sum / st.ma_dn_n))
                o45_slope = (o45_ma / o45_init) if (o45_init and o45_init > 0) else None
                if o45_slope is not None and o45_slope >= config.DRYX_OPEN45_SLOPE_MIN:
                    o45_name = "Up" if o45_side == "up" else "Down"
                    o45_ask = up_ask if o45_side == "up" else dn_ask
                    o45_book = up_book if o45_side == "up" else dn_book
                    if (o45_ask is not None
                            and float(o45_ask) <= config.DRYX_OPEN45_MAX_ASK + 1e-9
                            and self._book_ok(o45_book, st, elapsed, "open45")):
                        o45_price = max(float(o45_ask), config.MIN_BUY_PRICE)
                        o45_min = self._min_taker_shares(o45_price)
                        o45_size = max(o45_min, float(config.DRYX_OPEN45_SHARES))
                        prev_cost = st.cost
                        st.open45_last = elapsed
                        ok_o45 = self._taker_buy(st, o45_name, o45_price, "dryx_open45",
                                                 elapsed, size=o45_size, min_shares=o45_min)
                        add_o45 = st.cost - prev_cost
                        if ok_o45:
                            st.open45_done = True
                            self._risk.record(add_o45)
                            log.warning("DryX ✅ OPEN45 %s %s @%.3f x%.2f cost=$%.4f · "
                                        "开盘edge%.3f∈[%.2f,%.2f] 0交叉%.0fs 均线斜率%.3f",
                                        st.slug, o45_name, o45_price, o45_size, add_o45,
                                        st.edge0, config.DRYX_OPEN45_EDGE_LO,
                                        config.DRYX_OPEN45_EDGE_HI, elapsed, o45_slope)
                            self._write({
                                "event": "dryx_open45", "ts": round(now, 3),
                                "slug": st.slug, "side": o45_name,
                                "price": round(o45_price, 4),
                                "shares": round(o45_size, 2),
                                "edge0": round(st.edge0, 4),
                                "slope": round(o45_slope, 4),
                                "ma": round(o45_ma, 4),
                                "ma_init": round(o45_init, 4),
                                "crosses": st.crosses,
                                "elapsed_s": round(elapsed, 2),
                                "cost": round(add_o45, 4),
                            })
                        else:
                            log.error("DryX ❌ OPEN45 TAKER 未成交 %s · %.0fs 后重试",
                                      st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 0.36 OPEN60：开盘5秒edge快照，60–65s确认 lead，固定$1 ----------
        # 北京08:00-11:59开盘直接跳过；超过5秒才接入只观察。窗口内等待条件满足，超过65s放弃。
        if config.DRYX_OPEN60_ENABLED and not st.open60_checked:
            st.open60_checked = True
            o60_open_hour = time.gmtime(st.start_ts + 8 * 3600).tm_hour
            o60_skip = None
            if 8 <= o60_open_hour < 12:
                o60_skip = "beijing_08_12"
            elif st.warmup:
                o60_skip = "warmup"
            elif elapsed > config.DRYX_OPEN60_SNAPSHOT_SECONDS + 1e-9:
                o60_skip = "late_snapshot"
            elif diff == 0:
                o60_skip = "open_tie"
            elif abs(up_mid - 0.5) + 1e-9 < config.DRYX_OPEN60_MIN_EDGE:
                o60_skip = "edge_below"
            if o60_skip is not None:
                log.info("DryX ⏭ OPEN60 %s · 本场只观察（%s，开盘北京%02d时，elapsed=%.1fs）",
                         st.slug, o60_skip, o60_open_hour, elapsed)
                self._write({
                    "event": "dryx_open60_skip", "ts": round(now, 3),
                    "slug": st.slug, "stage": "snapshot", "reason": o60_skip,
                    "open_hour": o60_open_hour, "elapsed_s": round(elapsed, 2),
                    "up_mid": round(up_mid, 4), "down_mid": round(dn_mid, 4),
                    "edge": round(abs(up_mid - 0.5), 4),
                })
            else:
                st.open60_valid = True
                st.open60_at = elapsed
                st.open60_up_mid = up_mid
                st.open60_dn_mid = dn_mid
                st.open60_lead = "Up" if diff > 0 else "Down"
                st.open60_edge = abs(up_mid - 0.5)
                o60_open_mid = up_mid if st.open60_lead == "Up" else dn_mid
                log.info("DryX OPEN60 快照 %s · %.1fs lead=%s mid=%.3f edge=%.3f",
                         st.slug, elapsed, st.open60_lead, o60_open_mid,
                         st.open60_edge)
                self._write({
                    "event": "dryx_open60_snap", "ts": round(now, 3),
                    "slug": st.slug, "side": st.open60_lead,
                    "up_mid": round(up_mid, 4), "down_mid": round(dn_mid, 4),
                    "lead_mid": round(o60_open_mid, 4),
                    "edge": round(st.open60_edge, 4),
                    "elapsed_s": round(elapsed, 2),
                })

        if (config.DRYX_OPEN60_ENABLED and self.exec is not None
                and st.open60_valid and not st.open60_done
                and not st.warmup and not self._risk.tripped
                and elapsed >= config.DRYX_OPEN60_SECONDS):
            o60_side = st.open60_lead
            o60_mid = up_mid if o60_side == "Up" else dn_mid
            o60_ask = up_ask if o60_side == "Up" else dn_ask
            o60_book = up_book if o60_side == "Up" else dn_book
            o60_current_lead = "Up" if diff > 0 else ("Down" if diff < 0 else None)
            if elapsed > config.DRYX_OPEN60_ENTRY_DEADLINE + 1e-9:
                st.open60_done = True
                log.info("DryX ⏭ OPEN60 入场截止 %s · 超过%.1fs未下单，本场放弃",
                         st.slug, config.DRYX_OPEN60_ENTRY_DEADLINE)
                self._write({
                    "event": "dryx_open60_skip", "ts": round(now, 3),
                    "slug": st.slug, "stage": "confirm", "reason": "entry_deadline",
                    "side": o60_side, "current_lead": o60_current_lead,
                    "mid": round(o60_mid, 4), "ask": round(float(o60_ask), 4),
                    "elapsed_s": round(elapsed, 2),
                })
            elif self._book_ok(o60_book, st, elapsed, "open60"):
                o60_skip = None
                if o60_current_lead != o60_side:
                    o60_skip = "lead_changed"
                elif o60_mid + 1e-9 < config.DRYX_OPEN60_MIN_MID:
                    o60_skip = "mid_below"
                elif float(o60_ask) >= config.DRYX_OPEN60_MAX_ASK:
                    o60_skip = "ask_high"
                elif st.up_shares > 1e-9 or st.down_shares > 1e-9:
                    o60_skip = "position_exists"
                if o60_skip is not None:
                    log.info("DryX ⏳ OPEN60 窗口等待 %s · %s lead=%s mid=%.3f ask=%.3f",
                             st.slug, o60_skip, o60_side, o60_mid, float(o60_ask))
                    self._write({
                        "event": "dryx_open60_skip", "ts": round(now, 3),
                        "slug": st.slug, "stage": "confirm", "reason": o60_skip,
                        "side": o60_side, "current_lead": o60_current_lead,
                        "mid": round(o60_mid, 4), "ask": round(float(o60_ask), 4),
                        "elapsed_s": round(elapsed, 2),
                    })
                else:
                    st.open60_done = True
                    o60_price = max(float(o60_ask), config.MIN_BUY_PRICE)
                    o60_min = self._min_taker_shares(o60_price)
                    o60_size = max(o60_min, float(config.DRYX_OPEN60_USD) / o60_price)
                    o60_mult = self._size_mult("dryx_open60")
                    prev_cost = st.cost
                    ok_o60 = self._taker_buy(
                        st, o60_side, o60_price, "dryx_open60", elapsed,
                        size=o60_size, min_shares=o60_min)
                    add_o60 = st.cost - prev_cost
                    if ok_o60:
                        st.open60_filled = True
                        o60_shares = (st.up_shares if o60_side == "Up"
                                      else st.down_shares)
                        self._risk.record(add_o60)
                        log.warning("DryX ✅ OPEN60 %s %s @%.3f x%.2f cost=$%.4f · "
                                    "开盘%.1fs lead=%s，窗口确认mid=%.3f ask=%.3f，倍率x%.1f",
                                    st.slug, o60_side, o60_price, o60_shares, add_o60,
                                    st.open60_at, st.open60_lead, o60_mid,
                                    float(o60_ask), o60_mult)
                        self._write({
                            "event": "dryx_open60", "ts": round(now, 3),
                            "slug": st.slug, "side": o60_side,
                            "price": round(o60_price, 4),
                            "shares": round(o60_shares, 2),
                            "mult": round(o60_mult, 2),
                            "usd": round(float(config.DRYX_OPEN60_USD) * o60_mult, 4),
                            "open_up_mid": round(st.open60_up_mid, 4),
                            "open_dn_mid": round(st.open60_dn_mid, 4),
                            "open_lead": st.open60_lead,
                            "open_edge": round(st.open60_edge, 4),
                            "open_elapsed_s": round(st.open60_at, 2),
                            "mid": round(o60_mid, 4), "ask": round(float(o60_ask), 4),
                            "elapsed_s": round(elapsed, 2),
                            "cost": round(add_o60, 4),
                        })
                    else:
                        log.error("DryX ❌ OPEN60 未成交 %s · 本场不再追单", st.slug)

        # ---------- 1.4 无交叉强趋势：240s 后前高>0.95，领先方下单 ----------
        # 仅当前 240s 内没建过仓时触发：0.95 能作为 maker 挂出 → 挂 maker；否则 taker 5 份。
        zero_retry_ok = (st.zero_cross_at is None
                         or (elapsed - st.zero_cross_at) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_ZERO_CROSS_ENABLED and self.exec is not None
                and not st.zero_cross_done and st.crosses == 0
                and elapsed >= config.DRYX_ZERO_CROSS_SECONDS
                and st.max_ask > config.DRYX_ZERO_CROSS_HIGH_ASK
                and st.up_shares <= 0 and st.down_shares <= 0
                and zero_retry_ok and not self._risk.tripped and not st.warmup):
            zero_side = "Up" if diff > 0 else ("Down" if diff < 0 else None)
            if zero_side is not None:
                zero_book = up_book if zero_side == "Up" else dn_book
                if self._book_ok(zero_book, st, elapsed, "zero_cross"):
                    zero_ask_now = zero_book.get("ask")
                    can_maker = (zero_ask_now is not None
                                 and float(zero_ask_now) > config.DRYX_ZERO_CROSS_PRICE + 1e-9)
                    order = None
                    if can_maker:
                        order = self._maker(
                            st.tokens[zero_side], zero_side,
                            config.DRYX_ZERO_CROSS_PRICE, config.DRYX_ZERO_CROSS_SHARES,
                            "dryx_zero_cross", st.slug, st.end_ts)
                    if order is not None:
                        st.zero_cross_id = order.order_id
                        st.zero_cross_side = zero_side
                        st.zero_cross_done = True
                        st.zero_cross_at = elapsed
                        log.warning("DryX ZERO-CROSS MAKER %s %s @%.2f x%.0f "
                                    "· 0交叉 %.1fs 前高%.3f (order=%s, 限时%.0fs)",
                                    st.slug, zero_side, config.DRYX_ZERO_CROSS_PRICE,
                                    config.DRYX_ZERO_CROSS_SHARES, elapsed,
                                    st.max_ask, order.order_id,
                                    config.DRYX_ZERO_CROSS_HOLD_SECONDS)
                        self._write({
                            "event": "dryx_zero_cross_placed", "ts": round(now, 3),
                            "slug": st.slug, "side": zero_side,
                            "price": config.DRYX_ZERO_CROSS_PRICE,
                            "shares": config.DRYX_ZERO_CROSS_SHARES,
                            "elapsed_s": round(elapsed, 2), "crosses": st.crosses,
                            "max_ask": round(st.max_ask, 4),
                            "max_ask_side": st.max_ask_side,
                            "hold_s": config.DRYX_ZERO_CROSS_HOLD_SECONDS,
                            "spread": round(max(0.0, (zero_book.get("ask") or 0)
                                                - (zero_book.get("bid") or 0)), 4),
                            "depth": (None if zero_book.get("ask_sz") is None
                                      else round(float(zero_book["ask_sz"]), 2)),
                            "order_id": order.order_id,
                        })
                    else:
                        # 0.95 无法作为 maker 挂出（穿价/被拒）→ 直接 taker
                        st.zero_cross_at = elapsed
                        price_z = max(float(zero_ask_now or config.DRYX_ZERO_CROSS_PRICE),
                                      config.MIN_BUY_PRICE)
                        prev_cost = st.cost
                        ok_z = self._taker_buy(
                            st, zero_side, price_z, "dryx_zero_cross", elapsed,
                            size=float(config.DRYX_ZERO_CROSS_SHARES))
                        actual_z = st.cost - prev_cost
                        if ok_z:
                            st.zero_cross_done = True
                            st.zero_cross_side = zero_side
                            self._risk.record(actual_z)
                            log.warning("DryX ✅ ZERO-CROSS TAKER %s %s @%.3f "
                                        "· 0交叉 %.1fs 前高%.3f cost=$%.4f",
                                        st.slug, zero_side, price_z, elapsed,
                                        st.max_ask, actual_z)
                            self._write({
                                "event": "dryx_zero_cross_take", "ts": round(now, 3),
                                "slug": st.slug, "side": zero_side,
                                "price": round(price_z, 4),
                                "shares": round(float(config.DRYX_ZERO_CROSS_SHARES), 2),
                                "ask": round(float(zero_ask_now or 0), 4),
                                "elapsed_s": round(elapsed, 2), "crosses": st.crosses,
                                "max_ask": round(st.max_ask, 4),
                                "cost": round(actual_z, 4),
                            })
                        else:
                            log.error("DryX ❌ ZERO-CROSS TAKER 未成交 %s · %.0fs 后重试",
                                      st.slug, config.DRYX_RETRY_SECONDS)

        # 规则3/4/5（破前高挂单、反向便宜挂单、双单成交后追单）长期关闭，已整段删除；
        # 相关 config / 状态字段 / 挂单跟踪 / 事件映射 / 看板参数同步清理。

        # ---------- 2. 触发条件 ----------
        # 领先方：有交叉→末次交叉的领先方（锚点=交叉时刻）；无交叉→一直领先的一侧（锚点=开盘）
        if st.last_cross_side is not None:
            leader = st.last_cross_side
            since = st.last_cross_at if st.last_cross_at is not None else 0.0
            anchor_desc = f"cross@{since:.1f}s"
        else:
            leader = "up" if diff > 0 else ("down" if diff < 0 else None)
            since = 0.0
            anchor_desc = "open(no cross)"
        leader_ask = up_ask if leader == "up" else (dn_ask if leader == "down" else None)
        leader_mid = up_mid if leader == "up" else dn_mid
        # 无交叉场：用该侧均线历史最高值做比价
        #   ask ≥ 均线峰值 且 < 0.88 → taker 5 份（提前按均值以上的价格接）
        #   ask ≥ 0.88            → 改挂 maker，价格 = 均线峰值
        no_cross = st.crosses == 0
        ma_peak = (st.ma_peak_up if leader == "up"
                   else (st.ma_peak_dn if leader == "down" else 0.0))
        ma_taker_ready = (no_cross and leader_ask is not None
                          and ma_peak > 0
                          and leader_ask >= ma_peak
                          and leader_ask < config.DRYX_ASK_MIN)
        ready = (leader is not None
                 and (elapsed - since) >= config.DRYX_MIN_SECONDS
                 and leader_ask is not None
                 and (leader_ask >= config.DRYX_ASK_MIN or ma_taker_ready))

        # 高位加仓保护：锚点满 120s 且 lead 方已有仓位 → 不动作（仓位清零后按原逻辑）
        # 手工单持仓不参与判断：存在 manual 时规则仍可正常下单
        leader_shares = ((st.up_shares if leader == "up" else st.down_shares)
                         if leader is not None else 0.0)
        if leader is not None:
            _leader_manual = (st.manual_up_shares if leader == "up"
                              else st.manual_down_shares)
            leader_shares = max(0.0, leader_shares - _leader_manual)
        hold_skip = bool(config.DRYX_LEAD_HOLD_GUARD) and leader_shares > 1e-9
        if (hold_skip and ready
                and st.lead_hold_skip_side != leader):
            st.lead_hold_skip_side = leader
            log.warning("DryX ⏸ HOLD-SKIP %s @%.1fs · %s 已有 %.2f 份仓位，120s 追买不动作（防高位加仓）",
                        st.slug, elapsed, leader.upper(), leader_shares)
            self._write({
                "event": "dryx_lead_hold_skip", "ts": round(now, 3),
                "slug": st.slug,
                "side": ("Up" if leader == "up" else "Down"),
                "shares": round(leader_shares, 2),
                "ask": round(leader_ask, 4),
                "elapsed_s": round(elapsed, 2),
                "anchor": anchor_desc,
            })

        retry_ok = (st.dryx_last_try_at is None
                    or (elapsed - st.dryx_last_try_at) >= config.DRYX_RETRY_SECONDS)
        lead_book = up_book if leader == "up" else dn_book

        # ---------- 2.1 LEAD-MA-REV：0 交叉 + 锚点后满 120s + lead 方 ask 峰值落在 0.70–0.76
        #             → taker 买 lead 方（每场一次，基础份数 DRYX_SHARES=5）
        #             注：参考对象是 lead 方 ask 峰值（非均线峰值），故不要求当前 ask≥0.85
        if (config.DRYX_LEAD_MA_REV_ENABLED and no_cross and leader is not None
                and (elapsed - since) >= config.DRYX_MIN_SECONDS
                and not st.dryx_triggered and retry_ok and not self._risk.tripped
                and not st.warmup and not hold_skip):
            rev_peak = st.ask_peak_up if leader == "up" else st.ask_peak_dn
            rev_price = (math.floor(rev_peak * 100) / 100) if rev_peak > 0 else None
            if (rev_price is not None and rev_price >= config.MIN_BUY_PRICE
                    and config.DRYX_LEAD_MA_REV_MIN - 1e-9 <= rev_price
                    <= config.DRYX_LEAD_MA_REV_MAX + 1e-9):
                rev_side = "Up" if leader == "up" else "Down"
                if (leader_ask is not None
                        and self._book_ok(lead_book, st, elapsed, "lead_ma_rev")
                        and not self._taker_cutoff_blocked(st, "dryx_lead_ma_rev", elapsed)):
                    # 入场价必须贴近峰值带：峰值是历史值，现价可能已崩，偏离则不接飞刀
                    _tol = float(config.DRYX_LEAD_MA_REV_PRICE_TOL)
                    if abs(float(leader_ask) - rev_price) > _tol + 1e-9:
                        log.info("DryX ⏭ LEAD-MA-REV %s @%.1fs · 现价%.3f 偏离峰值带%.2f±%.2f → 放弃",
                                 st.slug, elapsed, leader_ask, rev_price, _tol)
                        self._write({
                            "event": "dryx_lead_ma_rev_skip", "ts": round(time.time(), 3),
                            "slug": st.slug, "side": rev_side,
                            "reason": "price_off_peak", "ask": round(float(leader_ask), 4),
                            "peak_price": rev_price, "tol": _tol,
                            "elapsed_s": round(elapsed, 2),
                        })
                    else:
                        shares = float(config.DRYX_SHARES)
                        est_price = max(float(leader_ask), config.MIN_BUY_PRICE)
                        est_shares = max(shares, self._minimum_shares(est_price))
                        est_fee = est_shares * config.TAKER_FEE_RATE * est_price * (1 - est_price)
                        est_cost = est_shares * est_price + est_fee
                        if not self._risk.allow(est_cost):
                            st.dryx_triggered = True
                            log.warning("DryX BLOCKED %s @%.1fs · LEAD-MA-REV 风控 tripped (今日亏损 $%.2f)",
                                        st.slug, elapsed, -self._risk.today_pnl)
                        else:
                            prev_cost = st.cost
                            ok = self._taker_buy(st, rev_side, leader_ask, "dryx_lead_ma_rev",
                                                 elapsed, size=shares,
                                                 slip=config.DRYX_LEAD_MA_REV_SLIP)
                            actual_cost = st.cost - prev_cost
                            if ok:
                                st.dryx_triggered = True
                                st.rev_done = True
                                self._risk.record(actual_cost)
                                log.warning("DryX ✅ LEAD-MA-REV %s @%.1fs · lead=%s ask峰值%.2f → taker 买 lead %s ask=%.3f "
                                            "cost=$%.4f 今日累计$%.4f",
                                            st.slug, elapsed, leader.upper(), rev_price, rev_side,
                                            leader_ask, actual_cost, self._risk.today_cost)
                            else:
                                st.dryx_last_try_at = elapsed
                                log.error("DryX ❌ LEAD-MA-REV 未成交 %s @%.1fs · 冷却 %.0fs 后重试",
                                          st.slug, elapsed, config.DRYX_RETRY_SECONDS)

        if (not st.dryx_triggered and ready and retry_ok and not self._risk.tripped
                and not st.warmup and not hold_skip
                and self._book_ok(lead_book, st, elapsed, "lead")):
            shares = float(config.DRYX_SHARES)
            side_name = "Up" if leader == "up" else "Down"
            # ask≥0.85：以均线峰值为基准改挂 maker（低于 ask）
            # 交叉场（末次交叉后满 120s）：直接按 lead 均线峰值挂单，不受 0.80–0.85 价格带限制
            ma_price = None
            ma_suppressed = False
            if leader_ask >= config.DRYX_ASK_MIN and ma_peak > 0:
                ma_price = math.floor(ma_peak * 100) / 100
                if ma_price >= leader_ask - 1e-9:
                    ma_price = math.floor((leader_ask - 0.01) * 100) / 100
                if ma_price < config.MIN_BUY_PRICE:
                    ma_price = None
            # 0 交叉场：挂价只保留实测正期望的 0.80–0.85 价格带；带外不挂、也不回退 taker
            if (no_cross and ma_price is not None and not (
                    config.DRYX_LEAD_MA_MAKER_MIN - 1e-9 <= ma_price
                    <= config.DRYX_LEAD_MA_MAKER_MAX + 1e-9)):
                key = (st.slug, "lead_ma_price")
                if time.time() - self._filter_log.get(key, 0.0) >= 30:
                    self._filter_log[key] = time.time()
                    log.info("DryX ⏭ LEAD-MA MAKER 过滤 %s · 挂价 %.2f 不在 [%.2f,%.2f] 正期望带",
                             st.slug, ma_price, config.DRYX_LEAD_MA_MAKER_MIN,
                             config.DRYX_LEAD_MA_MAKER_MAX)
                    self._write({
                        "event": "dryx_filtered", "ts": round(time.time(), 3),
                        "slug": st.slug, "tag": "lead_ma_price",
                        "elapsed_s": round(elapsed, 1),
                        "price": round(ma_price, 4),
                        "ask": round(leader_ask, 4),
                    })
                ma_price = None
                ma_suppressed = no_cross
            if ma_price is not None:
                if not self._risk.allow(shares * ma_price):
                    st.dryx_triggered = True
                    log.warning("DryX BLOCKED %s @%.1fs · 风控 tripped (今日亏损 $%.2f ≥ $%.2f)",
                                st.slug, elapsed, -self._risk.today_pnl, self._risk.limit)
                elif self.exec is None:
                    st.dryx_triggered = True
                else:
                    order = self._maker(
                        st.tokens[side_name], side_name, ma_price, shares,
                        "dryx_lead_ma", st.slug, st.end_ts)
                    if order is not None:
                        st.dryx_maker_id = order.order_id
                        st.dryx_maker_side = side_name
                        st.dryx_triggered = True
                        log.warning("DryX 🧷 LEAD-MA MAKER %s %s @%.2f x%.0f "
                                    "· 锚点=%s ask=%.3f 均线峰=%.3f (order=%s)",
                                    st.slug, side_name, ma_price, shares,
                                    anchor_desc, leader_ask, ma_peak, order.order_id)
                        self._write({
                            "event": "dryx_lead_ma_maker", "ts": round(now, 3),
                            "slug": st.slug, "side": side_name,
                            "price": round(ma_price, 4), "shares": shares,
                            "ask": round(leader_ask, 4),
                            "ma_peak": round(ma_peak, 4),
                            "anchor": anchor_desc,
                            "elapsed_s": round(elapsed, 2),
                            "crosses": st.crosses,
                            "order_id": order.order_id,
                        })
                    else:
                        st.dryx_last_try_at = elapsed
                        log.error("DryX ❌ LEAD-MA MAKER 挂单失败 %s · %.0fs 后重试",
                                  st.slug, config.DRYX_RETRY_SECONDS)
            # 低吸假摔：不追高 taker，改在 lead 侧挂便宜 maker（默认 0.55 × 5），
            # 只有当价格被砸到挂单价（假摔）才成交；未成交随窗口到期失效。
            low_maker_on = bool(config.DRYX_LEAD_LOW_MAKER) and self.exec is not None
            if (low_maker_on and ma_price is None and not ma_suppressed
                    and st.lead_low_id is None and not st.dryx_triggered):
                low_price = min(float(config.DRYX_LEAD_LOW_PRICE),
                                round(float(leader_ask) - 0.01, 2))
                low_price = max(config.MIN_BUY_PRICE, low_price)
                order_low = self._maker(
                    st.tokens[side_name], side_name, low_price,
                    float(config.DRYX_LEAD_LOW_SHARES),
                    "dryx_lead_low", st.slug, st.end_ts)
                if order_low is not None:
                    st.lead_low_id = order_low.order_id
                    st.lead_low_side = side_name
                    st.lead_low_at = elapsed
                    st.dryx_triggered = True
                    log.warning("DryX 🧷 LEAD 低吸 MAKER %s %s @%.2f x%.0f "
                                "· 不追高(ask %.3f)，等假摔砸价成交",
                                st.slug, side_name, low_price,
                                config.DRYX_LEAD_LOW_SHARES, leader_ask)
                    self._write({
                        "event": "dryx_lead_low_placed", "ts": round(now, 3),
                        "slug": st.slug, "side": side_name,
                        "price": round(low_price, 4),
                        "shares": config.DRYX_LEAD_LOW_SHARES,
                        "ask": round(leader_ask, 4),
                        "elapsed_s": round(elapsed, 2),
                        "order_id": order_low.order_id,
                    })
                else:
                    st.dryx_last_try_at = elapsed
                    log.error("DryX ❌ LEAD 低吸 maker 挂单失败 %s · %.0fs 后重试",
                              st.slug, config.DRYX_RETRY_SECONDS)
            taker_floor_ok = (config.DRYX_LEAD_TAKER_MIN_ASK <= 0
                              or leader_ask >= config.DRYX_LEAD_TAKER_MIN_ASK - 1e-9)
            if (config.DRYX_LEAD_TAKER_ENABLED and not low_maker_on
                    and ma_price is None and taker_floor_ok and not ma_suppressed):
                # 预估这笔 cost（含 taker fee）
                est_price = max(leader_ask, config.MIN_BUY_PRICE)
                est_shares = max(shares, self._minimum_shares(est_price))
                est_fee = est_shares * config.TAKER_FEE_RATE * est_price * (1 - est_price)
                est_cost = est_shares * est_price + est_fee
                # 风控闸门
                if not self._risk.allow(est_cost):
                    st.dryx_triggered = True  # 标记已尝试，避免反复 log
                    log.warning("DryX BLOCKED %s @%.1fs · 风控 tripped (今日亏损 $%.2f ≥ $%.2f)",
                                st.slug, elapsed, -self._risk.today_pnl, self._risk.limit)
                    self._write({
                        "event": "dryx_blocked", "ts": round(time.time(), 3),
                        "slug": st.slug, "reason": "risk_tripped",
                        "today_cost": round(self._risk.today_cost, 4),
                        "limit": self._risk.limit,
                    })
                else:
                    prev_cost = st.cost
                    prev_up_sh = st.up_shares
                    prev_dn_sh = st.down_shares
                    ok = self._taker_buy(st, side_name, leader_ask, "dryx_lead",
                                         elapsed, size=shares)
                    actual_cost = st.cost - prev_cost
                    if ok:
                        st.dryx_triggered = True
                        self._risk.record(actual_cost)
                        # 无交叉场：记录建仓价，供随后的反向对冲定价
                        if (st.crosses == 0 and st.zch_entry is None
                                and actual_cost > 0):
                            got = ((st.up_shares if side_name == "Up" else st.down_shares)
                                   - (prev_up_sh if side_name == "Up" else prev_dn_sh))
                            st.zch_entry = (actual_cost / got) if got > 0 else leader_ask
                            st.zch_side = side_name
                        if st.lead_entry_side is None:
                            st.lead_entry_side = side_name
                            st.lead_entry_price = (actual_cost / max(shares, 1e-9))
                            # 快照建仓时的领先方最低 ask（仅同向时），作为跌破反向扫单阈值
                            if (st.zero_lead_low_ask is not None
                                    and st.zero_lead_low_side == side_name):
                                st.lead_entry_low_ask = st.zero_lead_low_ask
                        log.warning("DryX ✅ TRIGGER %s @%.1fs · anchor=%s side=%s "
                                    "mid=%.3f ask=%.3f · BUY %s x%.0f "
                                    "cost=$%.4f 今日累计$%.4f",
                                    st.slug, elapsed, anchor_desc, leader.upper(),
                                    leader_mid, leader_ask, side_name, shares,
                                    actual_cost, self._risk.today_cost)
                        # 前有交叉的 120s 追买：成交价 ≤ 阈值时，反向挂便宜 maker 对冲
                        got_lead = ((st.up_shares if side_name == "Up" else st.down_shares)
                                    - (prev_up_sh if side_name == "Up" else prev_dn_sh))
                        fill_px = (actual_cost / got_lead) if got_lead > 0 else leader_ask
                        if (config.DRYX_LEAD_HEDGE_ENABLED and st.crosses > 0
                                and fill_px <= config.DRYX_LEAD_HEDGE_MAX_PRICE
                                and st.lead_hedge_id is None and not st.lead_hedge_done
                                and self.exec is not None):
                            hedge_side = "Down" if side_name == "Up" else "Up"
                            order_h = self._maker(
                                st.tokens[hedge_side], hedge_side,
                                config.DRYX_LEAD_HEDGE_PRICE,
                                config.DRYX_LEAD_HEDGE_SHARES,
                                "dryx_lead_hedge", st.slug, st.end_ts)
                            if order_h is not None:
                                st.lead_hedge_id = order_h.order_id
                                st.lead_hedge_side = hedge_side
                                st.lead_hedge_price = config.DRYX_LEAD_HEDGE_PRICE
                                st.lead_hedge_shares = config.DRYX_LEAD_HEDGE_SHARES
                                log.warning("DryX 🧷 LEAD-HEDGE %s %s @%.2f x%.0f "
                                            "· 追买成交@%.3f ≤%.2f (order=%s)",
                                            st.slug, hedge_side,
                                            config.DRYX_LEAD_HEDGE_PRICE,
                                            config.DRYX_LEAD_HEDGE_SHARES,
                                            fill_px, config.DRYX_LEAD_HEDGE_MAX_PRICE,
                                            order_h.order_id)
                                self._write({
                                    "event": "dryx_lead_hedge_placed",
                                    "ts": round(time.time(), 3),
                                    "slug": st.slug, "side": hedge_side,
                                    "price": config.DRYX_LEAD_HEDGE_PRICE,
                                    "shares": config.DRYX_LEAD_HEDGE_SHARES,
                                    "fill_price": round(fill_px, 4),
                                    "lead_side": side_name,
                                    "elapsed_s": round(elapsed, 2),
                                    "order_id": order_h.order_id,
                                })
                            else:
                                log.error("DryX ❌ LEAD-HEDGE 挂单失败 %s %s @%.2f",
                                          st.slug, hedge_side,
                                          config.DRYX_LEAD_HEDGE_PRICE)
                    else:
                        # 未成交不锁死本场：冷却 DRYX_RETRY_SECONDS 后条件仍满足则继续重试
                        st.dryx_last_try_at = elapsed
                        log.error("DryX ❌ ORDER FAIL %s @%.1fs · 未成交，%.0fs 后重试",
                                  st.slug, elapsed, config.DRYX_RETRY_SECONDS)
                        self._write({
                            "event": "dryx_order_failed", "ts": round(time.time(), 3),
                            "slug": st.slug, "elapsed_s": round(elapsed, 2),
                            "ask": round(leader_ask, 4), "want_shares": shares,
                        })
                        # taker 被拒 → 改挂 maker 委托（默认 0.95 × 5 份），挂上后不再反复 taker
                        # DRYX_TAKER_REJECT_MAKER=0 时不再补挂（0.95 负期望），仅按冷却重试 taker
                        if (config.DRYX_TAKER_REJECT_MAKER and self.exec is not None
                                and st.dryx_maker_id is None):
                            order = self._maker(
                                st.tokens[side_name], side_name,
                                config.DRYX_MAKER_PRICE, config.DRYX_MAKER_SHARES,
                                "dryx_lead", st.slug, st.end_ts)
                            if order is not None:
                                st.dryx_maker_id = order.order_id
                                st.dryx_maker_side = side_name
                                st.dryx_triggered = True
                                log.warning("DryX 🧷 MAKER %s %s @%.2f x%.0f 挂单等待成交 (order=%s)",
                                            st.slug, side_name, config.DRYX_MAKER_PRICE,
                                            config.DRYX_MAKER_SHARES, order.order_id)
                                self._write({
                                    "event": "dryx_maker_placed", "ts": round(time.time(), 3),
                                    "slug": st.slug, "side": side_name,
                                    "price": config.DRYX_MAKER_PRICE,
                                    "shares": config.DRYX_MAKER_SHARES,
                                    "order_id": order.order_id,
                                })
                            else:
                                log.error("DryX ❌ MAKER 挂单失败 %s · 继续按 %.0fs 冷却重试",
                                          st.slug, config.DRYX_RETRY_SECONDS)

        # 风控已 tripped 的市场也标记 dryx_triggered，避免每 tick 都重复 log
        elif not st.dryx_triggered and ready and self._risk.tripped:
            st.dryx_triggered = True
            log.info("DryX ⏸️ SKIP %s · risk tripped (今日限额已达)", st.slug)

        # ---------- 2.35 无交叉 120s 建仓成功后的反向 maker 对冲 ----------
        # 建仓价 ≤0.70 → 1-价-0.10；0.70<价≤0.85 → 1-价-0.05（各留相应利润）
        zch_retry_ok = (st.zch_last is None
                        or (elapsed - st.zch_last) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_ZC_HEDGE_ENABLED and self.exec is not None
                and st.zch_entry is not None and not st.zch_done and not st.zch_id
                and st.crosses == 0 and not st.warmup
                and zch_retry_ok and not self._risk.tripped):
            p_in = float(st.zch_entry)
            if p_in <= config.DRYX_ZC_HEDGE_MID_PRICE:
                gap_h = config.DRYX_ZC_HEDGE_GAP_LO
            else:
                gap_h = config.DRYX_ZC_HEDGE_GAP_HI
            hp = None
            if p_in <= config.DRYX_ZC_HEDGE_MAX_PRICE:
                hp = math.floor((1.0 - p_in - gap_h) * 100) / 100
                if hp < config.MIN_BUY_PRICE:
                    hp = None
            hedge_name = "Down" if st.zch_side == "Up" else "Up"
            hedge_book = dn_book if hedge_name == "Down" else up_book
            hedge_ask = hedge_book.get("ask")
            if hp is None:
                st.zch_done = True
                log.info("DryX ZC-HEDGE 跳过 %s · 建仓价 %.3f 无法留出对冲利润", st.slug, p_in)
                self._write({
                    "event": "dryx_zc_hedge_skip", "ts": round(now, 3),
                    "slug": st.slug, "side": st.zch_side,
                    "entry": round(p_in, 4), "elapsed_s": round(elapsed, 2),
                })
            else:
                hshare = float(config.DRYX_ZC_HEDGE_SHARES)
                st.zch_last = elapsed
                if hedge_ask is not None and float(hedge_ask) <= hp:
                    price_h = max(float(hedge_ask), config.MIN_BUY_PRICE)
                    min_h = self._min_taker_shares(price_h)
                    prev_cost = st.cost
                    ok_h = self._taker_buy(st, hedge_name, price_h, "dryx_zc_hedge",
                                           elapsed, size=max(hshare, min_h),
                                           min_shares=min_h)
                    add_h = st.cost - prev_cost
                    if ok_h:
                        st.zch_done = True
                        st.zch_price = price_h
                        st.zch_shares = max(hshare, min_h)
                        self._risk.record(add_h)
                        log.warning("DryX ✅ ZC-HEDGE TAKER %s %s @%.2f x%.0f "
                                    "cost=$%.4f（建仓%.3f 目标%.2f，卖一更低）",
                                    st.slug, hedge_name, price_h, max(hshare, min_h),
                                    add_h, p_in, hp)
                        self._write({
                            "event": "dryx_zc_hedge_take", "ts": round(now, 3),
                            "slug": st.slug, "side": hedge_name,
                            "price": round(price_h, 4),
                            "shares": round(max(hshare, min_h), 2),
                            "target": round(hp, 4),
                            "entry": round(p_in, 4),
                            "elapsed_s": round(elapsed, 2), "cost": round(add_h, 4),
                        })
                else:
                    order_h = self._maker(
                        st.tokens[hedge_name], hedge_name, hp, hshare,
                        "dryx_zc_hedge", st.slug, st.end_ts)
                    if order_h is not None:
                        st.zch_id = order_h.order_id
                        st.zch_price = hp
                        st.zch_shares = hshare
                        log.warning("DryX 🧷 ZC-HEDGE %s %s @%.2f x%.0f · 建仓@%.3f "
                                    "留利润%.2f (order=%s)",
                                    st.slug, hedge_name, hp, hshare, p_in, gap_h,
                                    order_h.order_id)
                        self._write({
                            "event": "dryx_zc_hedge_placed", "ts": round(now, 3),
                            "slug": st.slug, "side": hedge_name,
                            "price": round(hp, 4), "shares": round(hshare, 2),
                            "entry": round(p_in, 4), "gap": gap_h,
                            "elapsed_s": round(elapsed, 2),
                            "order_id": order_h.order_id,
                        })
                    else:
                        log.error("DryX ❌ ZC-HEDGE 挂单失败 %s %s @%.2f · %.0fs 后重试",
                                  st.slug, hedge_name, hp, config.DRYX_RETRY_SECONDS)

        # ---------- 2.38 领先跌破“建仓最低 ask”：反向 taker 扫 5 份 ----------
        # 120s 领先建仓完成后，若该侧当前 ask 跌破建仓时快照的领先方最低 ask（支撑），
        # 直接 taker 吃当前领先方（建仓方向的反向）5 份。
        brk_retry_ok = (st.brk_at is None
                        or (elapsed - st.brk_at) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_BREAK05_ENABLED and self.exec is not None
                and st.lead_entry_side and st.lead_entry_low_ask is not None
                and not st.brk_done and not st.warmup
                and brk_retry_ok and not self._risk.tripped):
            lead_ask_now = (up_ask if st.lead_entry_side == "Up"
                            else (dn_ask if st.lead_entry_side == "Down" else None))
            held = (st.up_shares if st.lead_entry_side == "Up" else st.down_shares)
            if (lead_ask_now is not None and held > 0
                    and lead_ask_now <= st.lead_entry_low_ask
                    - config.DRYX_BREAK05_MIN_BREACH - 1e-9):
                brk_name = "Down" if st.lead_entry_side == "Up" else "Up"
                brk_ask = dn_ask if brk_name == "Down" else up_ask
                brk_book = dn_book if brk_name == "Down" else up_book
                # 同拍撞车：该侧刚被首交叉规则买入 → 对冲已由其他规则完成，本规则让路
                if self._side_recently_bought(st, brk_name, elapsed):
                    st.brk_done = True
                    log.info("DryX ⏸ BREAK05 让路 %s · %s 同拍已由其他规则买入，不重复反向",
                             st.slug, brk_name)
                    self._write({
                        "event": "dryx_filtered", "ts": round(now, 3),
                        "slug": st.slug, "tag": "break05_same_tick", "side": brk_name,
                        "elapsed_s": round(elapsed, 2),
                    })
                elif brk_ask is not None and float(brk_ask) > config.DRYX_BREAK05_MAX_ASK + 1e-9:
                    # 反向不便宜 → 不扫单（避免高价接反向、与主仓合并后锁定负收益）
                    key = (st.slug, "break05_maxask")
                    if time.time() - self._filter_log.get(key, 0.0) >= 30:
                        self._filter_log[key] = time.time()
                        log.info("DryX ⏭ break05 过滤 %s · 反向ask%.3f > 上限%.2f",
                                 st.slug, float(brk_ask), config.DRYX_BREAK05_MAX_ASK)
                elif brk_ask is not None and self._book_ok(brk_book, st, elapsed, "break05"):
                    price_b = max(float(brk_ask), config.MIN_BUY_PRICE)
                    min_b = self._min_taker_shares(price_b)
                    size_b = max(float(config.DRYX_BREAK05_SHARES), min_b)
                    prev_cost = st.cost
                    st.brk_at = elapsed
                    ok_b = self._taker_buy(st, brk_name, price_b, "dryx_break05",
                                           elapsed, size=size_b, min_shares=min_b)
                    add_b = st.cost - prev_cost
                    if ok_b:
                        st.brk_done = True
                        self._risk.record(add_b)
                        log.warning("DryX ✅ BREAK05 %s · %s 跌破建仓最低ask"
                                    "%.3f(现ask%.3f) → taker %s 5份 @%.2f cost=$%.4f",
                                    st.slug, st.lead_entry_side,
                                    st.lead_entry_low_ask, lead_ask_now,
                                    brk_name, price_b, add_b)
                        self._write({
                            "event": "dryx_break05", "ts": round(now, 3),
                            "slug": st.slug, "side": brk_name,
                            "price": round(price_b, 4),
                            "shares": round(size_b, 2),
                            "lead_side": st.lead_entry_side,
                            "lead_low_ask": round(float(st.lead_entry_low_ask), 4),
                            "lead_ask": round(float(lead_ask_now), 4),
                            "elapsed_s": round(elapsed, 2),
                            "cost": round(add_b, 4),
                        })
                    else:
                        log.error("DryX ❌ BREAK05 未成交 %s · %.0fs 后重试",
                                  st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 2.39 120s 后产生新交叉：新 lead 均线破【对侧(旧lead)均线峰】→ taker $2 lead ask（可重复） ----------
        # 激活条件：120s 之后必须发生过交叉（last_cross_at >= 阈值）；120s 后无交叉则永不触发。
        # 重复门控：每次成交后记录该次交叉 elapsed(ma_break_last_cross_at)，后续必须出现更晚的新交叉(last_cross_at 严格更大)才允许再次触发；
        #          同一次交叉只触发一次（即便均线持续高于对侧峰也不重复扫单）。失败走 ma_break_at 冷却重试。
        # 比较口径：新 lead 方当前累计均线 > 对侧(被超越方)累计均线的历史峰值（全场截至当前拍，单调上升）。
        # 同侧风控：同一方向最多 DRYX_MA_BREAK_MAX_TRADES 笔、累计 ≤ DRYX_MA_BREAK_MAX_SHARES 份；
        #          且开启 PRICE_GUARD 后再买该侧要求 ask ≥ 该侧已成交均价（避免震荡下跌途中连续接刀）。
        mab_retry_ok = (st.ma_break_at is None
                        or (elapsed - st.ma_break_at) >= config.DRYX_RETRY_SECONDS)
        # 新交叉门控：首次触发(ma_break_last_cross_at 为 None)直接放行；
        # 之后必须 last_cross_at 严格大于上次成交对应的交叉 elapsed，才允许再次触发。
        mab_new_cross_ok = (st.ma_break_last_cross_at is None
                            or st.last_cross_at > st.ma_break_last_cross_at)
        mab_side_now = st.last_cross_side
        mab_name_now = ("Up" if mab_side_now == "up"
                        else ("Down" if mab_side_now == "down" else None))
        mab_same_side = (mab_name_now is not None and mab_name_now == st.ma_break_side)
        mab_done_count = st.ma_break_side_count if mab_same_side else 0
        mab_done_shares = st.ma_break_side_shares if mab_same_side else 0.0
        mab_done_avg = ((st.ma_break_side_cost / st.ma_break_side_shares)
                        if mab_same_side and st.ma_break_side_shares > 0 else None)
        mab_cap_ok = (mab_done_count < config.DRYX_MA_BREAK_MAX_TRADES
                      and mab_done_shares < config.DRYX_MA_BREAK_MAX_SHARES - 1e-9)
        if (config.DRYX_MA_BREAK_ENABLED and self.exec is not None
                and not st.warmup
                and elapsed >= config.DRYX_MA_BREAK_SECONDS
                and st.last_cross_at is not None
                and st.last_cross_at >= config.DRYX_MA_BREAK_SECONDS
                and mab_new_cross_ok and mab_retry_ok and mab_cap_ok
                and not self._same_tick_cross9(st, elapsed)
                and not self._risk.tripped):
            mab_side = st.last_cross_side
            if mab_side is not None:
                mab_ask = up_ask if mab_side == "up" else dn_ask
                # 新 lead 当前均线 = 本拍累计均值；对侧峰值 = 旧 lead 方均线的历史最高值
                mab_ma = ((st.ma_up_sum / st.ma_up_n) if mab_side == "up"
                          else (st.ma_dn_sum / st.ma_dn_n))
                mab_opp_peak = st.ma_peak_dn if mab_side == "up" else st.ma_peak_up
                mab_book = up_book if mab_side == "up" else dn_book
                mab_name = "Up" if mab_side == "up" else "Down"
                mab_price = max(float(mab_ask or 0), config.MIN_BUY_PRICE)
                mab_min = self._min_taker_shares(mab_price)
                mab_remain = max(0.0, config.DRYX_MA_BREAK_MAX_SHARES - mab_done_shares)
                mab_size = min(max(mab_min, 5.0), mab_remain)
                # 均价闸门：再买同一方向时，ask 不得低于该侧已成交均价
                mab_price_ok = (not config.DRYX_MA_BREAK_PRICE_GUARD
                                or mab_done_avg is None
                                or mab_ask >= mab_done_avg - 1e-9)
                if (mab_ask is not None and mab_ma > 0 and mab_opp_peak > 0
                        and mab_ma > mab_opp_peak + config.DRYX_MA_BREAK_EDGE_MIN and mab_price_ok
                        and mab_size + 1e-9 >= mab_min
                        and self._spread_sustain_ok(st, elapsed, "ma_break_sustain")
                        and self._book_ok(mab_book, st, elapsed, "ma_break")):
                    price_mab = mab_price
                    min_mab = mab_min
                    size_mab = mab_size
                    prev_sh = (st.up_shares if mab_name == "Up" else st.down_shares)
                    prev_cost = st.cost
                    st.ma_break_at = elapsed
                    ok_mab = self._taker_buy(
                        st, mab_name, price_mab, "dryx_ma_break",
                        elapsed, size=size_mab, min_shares=min_mab)
                    add_mab = st.cost - prev_cost
                    if ok_mab:
                        got_mab = ((st.up_shares if mab_name == "Up" else st.down_shares)
                                   - prev_sh)
                        if mab_same_side:
                            st.ma_break_side_count += 1
                            st.ma_break_side_shares += got_mab
                            st.ma_break_side_cost += add_mab
                        else:
                            st.ma_break_side = mab_name
                            st.ma_break_side_count = 1
                            st.ma_break_side_shares = got_mab
                            st.ma_break_side_cost = add_mab
                        side_avg_mab = (st.ma_break_side_cost / st.ma_break_side_shares
                                        if st.ma_break_side_shares > 0 else 0.0)
                        # 记录本次成交对应的交叉：同交叉不再触发，需更晚的新交叉才解锁下一笔
                        st.ma_break_last_cross_at = st.last_cross_at
                        st.ma_break_seq += 1
                        self._risk.record(add_mab)
                        log.warning(
                            "DryX ✅ MA-BREAK(第%d笔) %s %s @%.3f x%.2f cost=$%.4f · "
                            "交叉%d次 末次@%.1fs %.1fs 均线%.3f 破对侧均线峰%.3f "
                            "· 同侧累计%.2f份/均%.3f",
                            st.ma_break_seq, st.slug, mab_name, price_mab, size_mab, add_mab,
                            st.crosses, st.last_cross_at, elapsed, mab_ma, mab_opp_peak,
                            st.ma_break_side_shares, side_avg_mab)
                        self._write({
                            "event": "dryx_ma_break", "ts": round(now, 3),
                            "slug": st.slug, "side": mab_name,
                            "seq": st.ma_break_seq,
                            "price": round(price_mab, 4),
                            "shares": round(size_mab, 2),
                            "ma": round(mab_ma, 4),
                            "ma_opp_peak": round(mab_opp_peak, 4),
                            "crosses": st.crosses,
                            "last_cross_at": round(st.last_cross_at, 2),
                            "elapsed_s": round(elapsed, 2),
                            "cost": round(add_mab, 4),
                            "side_count": st.ma_break_side_count,
                            "side_shares": round(st.ma_break_side_shares, 4),
                            "side_avg": round(side_avg_mab, 4),
                        })
                        # 反向便宜保护：MA_BREAK 同侧累计份数达阈值后，反向挂 maker 0.05×10（每场一次）
                        if (config.DRYX_MA_BREAK_HEDGE_ENABLED
                                and not st.mab_hedge_done and st.mab_hedge_id is None
                                and st.ma_break_side_shares
                                >= config.DRYX_MA_BREAK_HEDGE_MIN_SHARES - 1e-9
                                and self.exec is not None):
                            mb_hedge_side = "Down" if mab_name == "Up" else "Up"
                            order_hm = self._maker(
                                st.tokens[mb_hedge_side], mb_hedge_side,
                                config.DRYX_MA_BREAK_HEDGE_PRICE,
                                config.DRYX_MA_BREAK_HEDGE_SHARES,
                                "dryx_ma_break_hedge", st.slug, st.end_ts)
                            if order_hm is not None:
                                st.mab_hedge_id = order_hm.order_id
                                st.mab_hedge_side = mb_hedge_side
                                st.mab_hedge_price = config.DRYX_MA_BREAK_HEDGE_PRICE
                                st.mab_hedge_shares = config.DRYX_MA_BREAK_HEDGE_SHARES
                                # 挂上即视为“本场已启用”，即使中途被撤也不会再次挂单（严格每场一次）
                                st.mab_hedge_done = True
                                log.warning("DryX 🧷 MA-BREAK HEDGE %s %s @%.2f x%.0f "
                                            "· 建仓%.2f份 反向保护 (order=%s)",
                                            st.slug, mb_hedge_side,
                                            config.DRYX_MA_BREAK_HEDGE_PRICE,
                                            config.DRYX_MA_BREAK_HEDGE_SHARES,
                                            st.ma_break_side_shares,
                                            order_hm.order_id)
                                self._write({
                                    "event": "dryx_ma_break_hedge_placed",
                                    "ts": round(now, 3),
                                    "slug": st.slug, "side": mb_hedge_side,
                                    "price": config.DRYX_MA_BREAK_HEDGE_PRICE,
                                    "shares": config.DRYX_MA_BREAK_HEDGE_SHARES,
                                    "lead_side": mab_name,
                                    "lead_shares": round(st.ma_break_side_shares, 4),
                                    "elapsed_s": round(elapsed, 2),
                                    "order_id": order_hm.order_id,
                                })
                            else:
                                log.error("DryX ❌ MA-BREAK HEDGE 挂单失败 %s %s @%.2f",
                                          st.slug, mb_hedge_side,
                                          config.DRYX_MA_BREAK_HEDGE_PRICE)
                    else:
                        log.error("DryX ❌ MA-BREAK 未成交 %s · %.0fs 后重试",
                                  st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 2.4 多次交叉末段：交叉≥10 + 到 290s → 领先方 taker $1 ----------
        many_retry_ok = (st.many_cross_last is None
                         or (elapsed - st.many_cross_last) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_MANY_CROSS_ENABLED and not st.many_cross_done
                and st.crosses >= config.DRYX_MANY_CROSS_CROSSES
                and elapsed >= config.DRYX_MANY_CROSS_SECONDS
                and many_retry_ok and not self._risk.tripped and not st.warmup):
            mc_side = "up" if diff > 0 else ("down" if diff < 0 else None)
            mc_ask = (up_ask if mc_side == "up"
                      else (dn_ask if mc_side == "down" else None))
            mc_book = up_book if mc_side == "up" else dn_book
            if (mc_side is not None and mc_ask is not None
                    and self._book_ok(mc_book, st, elapsed, "many_cross")):
                st.many_cross_last = elapsed
                mc_name = "Up" if mc_side == "up" else "Down"
                price_m = max(float(mc_ask), config.MIN_BUY_PRICE)
                min_m = self._min_taker_shares(price_m)
                size_m = max(min_m, 5.0)
                prev_cost = st.cost
                ok_m = self._taker_buy(st, mc_name, price_m, "dryx_many_cross",
                                       elapsed, size=size_m, min_shares=min_m)
                actual_m = st.cost - prev_cost
                if ok_m:
                    st.many_cross_done = True
                    self._risk.record(actual_m)
                    log.warning("DryX ✅ MANY-CROSS TAKER %s %s @%.3f x%.2f "
                                "cost=$%.4f · 交叉%d次 %.1fs 领先",
                                st.slug, mc_name, price_m, size_m, actual_m,
                                st.crosses, elapsed)
                    self._write({
                        "event": "dryx_many_cross", "ts": round(now, 3),
                        "slug": st.slug, "side": mc_name,
                        "price": round(price_m, 4), "shares": round(size_m, 2),
                        "ask": round(mc_ask, 4), "elapsed_s": round(elapsed, 2),
                        "crosses": st.crosses, "cost": round(actual_m, 4),
                    })
                else:
                    log.error("DryX ❌ MANY-CROSS TAKER 未成交 %s · %.0fs 后重试",
                              st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 2.43a CROSS100B 重试：首次 FAK 因盘口无深度被拒后，按最新 ask 抬价重试，避免丢单 ----------
        # 约束：仍是该方向领先、ask ≤ RETRY_MAX_ASK（防追高）、仍在末段禁开仓之前，
        # 重试间隔 ≥ RETRY_SECONDS，最多 RETRY_MAX 次；领先方翻转则放弃。
        c100r_retry_ok = (st.c100b_retry_at is None
                          or (elapsed - st.c100b_retry_at)
                          >= config.DRYX_CROSS100B_RETRY_SECONDS - 1e-9)
        if (config.DRYX_CROSS100B_ENABLED
                and config.DRYX_CROSS100B_RETRY_MAX > 0
                and st.c100b_retry_side and not st.c100b_done
                and not st.warmup and not self._risk.tripped
                and st.c100b_retry_n < config.DRYX_CROSS100B_RETRY_MAX
                and elapsed < config.DRYX_TAKER_CUTOFF_SECONDS
                and c100r_retry_ok):
            c100r_side = st.c100b_retry_side
            # 容忍 ±1 tick（≈0.02）的打平/微领先，覆盖交叉后短暂平盘又重新领先的场景
            # （严格 diff>0/diff<0 在打平时会误清重试意图，参考 1796884800 @147.8s）
            _c100_tick = 0.02
            c100r_lead = ((c100r_side == "Up" and diff >= -_c100_tick)
                          or (c100r_side == "Down" and diff <= _c100_tick))
            if not c100r_lead:
                st.c100b_retry_side = None
                log.info("DryX ⏹ CROSS100B 重试放弃 %s · %s 已非领先方",
                         st.slug, c100r_side)
                self._write({
                    "event": "dryx_cross100b_retry_abort", "ts": round(now, 3),
                    "slug": st.slug, "side": c100r_side,
                    "elapsed_s": round(elapsed, 2),
                })
            else:
                c100r_ask = up_ask if c100r_side == "Up" else dn_ask
                c100r_book = up_book if c100r_side == "Up" else dn_book
                if (c100r_ask is not None
                        and float(c100r_ask)
                        <= config.DRYX_CROSS100B_RETRY_MAX_ASK + 1e-9
                        and self._book_ok(c100r_book, st, elapsed,
                                          "cross100b_retry")):
                    st.c100b_retry_at = elapsed
                    st.c100b_retry_n += 1
                    c100r_price = max(float(c100r_ask)
                                      + config.DRYX_CROSS100B_RETRY_BUMP,
                                      config.MIN_BUY_PRICE)
                    c100r_price = min(c100r_price,
                                      config.DRYX_CROSS100B_RETRY_MAX_ASK)
                    c100r_min = self._min_taker_shares(c100r_price)
                    c100r_size = max(float(config.DRYX_CROSS100B_SHARES),
                                     c100r_min)
                    prev_cost = st.cost
                    ok_c100r = self._taker_buy(st, c100r_side, c100r_price,
                                               "dryx_cross100b", elapsed,
                                               size=c100r_size,
                                               min_shares=c100r_min,
                                               apply_mult=False)
                    add_c100r = st.cost - prev_cost
                    if ok_c100r:
                        st.c100b_done = True
                        st.c100b_retry_side = None
                        self._risk.record(add_c100r)
                        log.warning("DryX ✅ CROSS100B RETRY %s %s @%.3f x%.2f "
                                    "cost=$%.4f · 第%d次重试成功",
                                    st.slug, c100r_side, c100r_price,
                                    c100r_size, add_c100r, st.c100b_retry_n)
                        self._write({
                            "event": "dryx_cross100b", "ts": round(now, 3),
                            "slug": st.slug, "side": c100r_side,
                            "price": round(c100r_price, 4),
                            "shares": round(c100r_size, 2),
                            "old_lead_max_ask": round(st.c100b_lead_max_ask or 0, 4),
                            "retry": st.c100b_retry_n,
                            "elapsed_s": round(elapsed, 2),
                            "cost": round(add_c100r, 4),
                        })
                    else:
                        log.error("DryX ❌ CROSS100B 重试%d/%d 未成交 %s @%.1fs · %s",
                                  st.c100b_retry_n,
                                  config.DRYX_CROSS100B_RETRY_MAX,
                                  st.slug, elapsed, c100r_side)

        # ---------- 2.43b GAPCROSS 重试：首次 FAK 因盘口无深度被拒后，按最新 ask 重试，避免丢单 ----------
        # 约束：仍是该方向领先、ask ≤ DRYX_GAPCROSS_RETRY_MAX_ASK（防追高）、仍在 GAPCROSS 截止内，
        # 重试间隔 ≥ DRYX_GAPCROSS_RETRY_SECONDS，最多 DRYX_GAPCROSS_RETRY_MAX 次；领先方翻转则放弃。
        gr_retry_ok = (st.gap_retry_at is None
                       or (elapsed - st.gap_retry_at) >= config.DRYX_GAPCROSS_RETRY_SECONDS)
        if (config.DRYX_GAPCROSS_ENABLED and config.DRYX_GAPCROSS_RETRY_MAX > 0
                and st.gap_retry_side and not st.gap_taker_at
                and not st.warmup and not self._risk.tripped
                and st.gap_retry_n < config.DRYX_GAPCROSS_RETRY_MAX
                and elapsed <= config.DRYX_GAPCROSS_MAX_ELAPSED
                and gr_retry_ok):
            gr_side = st.gap_retry_side
            gr_lead = ((gr_side == "Up" and diff > 0)
                       or (gr_side == "Down" and diff < 0))
            if not gr_lead:
                st.gap_retry_side = None
                log.info("DryX ⏹ GAP-CROSS 重试放弃 %s · %s 已非领先方", st.slug, gr_side)
                self._write({
                    "event": "dryx_gapcross_retry_abort", "ts": round(now, 3),
                    "slug": st.slug, "side": gr_side,
                    "elapsed_s": round(elapsed, 2),
                })
            else:
                gr_ask = up_ask if gr_side == "Up" else dn_ask
                gr_book = up_book if gr_side == "Up" else dn_book
                if (gr_ask is not None
                        and float(gr_ask) <= config.DRYX_GAPCROSS_RETRY_MAX_ASK + 1e-9
                        and self._book_ok(gr_book, st, elapsed, "gapcross_retry")):
                    st.gap_retry_at = elapsed
                    st.gap_retry_n += 1
                    price_gr = max(float(gr_ask) + config.DRYX_GAPCROSS_RETRY_BUMP,
                                   config.MIN_BUY_PRICE)
                    price_gr = min(price_gr, config.DRYX_GAPCROSS_RETRY_MAX_ASK)
                    min_gr = self._min_taker_shares(price_gr)
                    size_gr = max(float(config.DRYX_GAPCROSS_SHARES), min_gr)
                    prev_cost = st.cost
                    ok_gr = self._taker_buy(st, gr_side, price_gr, "dryx_gapcross",
                                            elapsed, size=size_gr, min_shares=min_gr)
                    actual_gr = st.cost - prev_cost
                    if ok_gr:
                        st.gap_taker_at = elapsed
                        st.gap_retry_side = None
                        self._risk.record(actual_gr)
                        log.warning("DryX ✅ GAP-CROSS RETRY TAKER %s %s @%.3f x%.2f "
                                    "cost=$%.4f · 第%d次重试成功",
                                    st.slug, gr_side, price_gr, size_gr,
                                    actual_gr, st.gap_retry_n)
                        self._write({
                            "event": "dryx_gapcross", "ts": round(now, 3),
                            "slug": st.slug, "side": gr_side,
                            "price": round(price_gr, 4), "shares": round(size_gr, 2),
                            "ask": round(float(gr_ask), 4),
                            "retry_n": st.gap_retry_n,
                            "cost": round(actual_gr, 4),
                            "elapsed_s": round(elapsed, 2),
                            "crosses": st.crosses,
                        })
                        gr_opp = "Down" if gr_side == "Up" else "Up"
                        if self.exec is not None and st.gap_hedge_id is None:
                            order_gr = self._maker(
                                st.tokens[gr_opp], gr_opp,
                                config.DRYX_GAPCROSS_HEDGE_PRICE,
                                config.DRYX_GAPCROSS_HEDGE_SHARES,
                                "dryx_gapcross_hedge", st.slug, st.end_ts)
                            if order_gr is not None:
                                st.gap_hedge_id = order_gr.order_id
                                log.warning("DryX 🧷 GAP-CROSS HEDGE(重试) %s %s @%.2f x%.0f "
                                            "(order=%s)", st.slug, gr_opp,
                                            config.DRYX_GAPCROSS_HEDGE_PRICE,
                                            config.DRYX_GAPCROSS_HEDGE_SHARES,
                                            order_gr.order_id)
                                self._write({
                                    "event": "dryx_gapcross_hedge_placed",
                                    "ts": round(now, 3),
                                    "slug": st.slug, "side": gr_opp,
                                    "price": config.DRYX_GAPCROSS_HEDGE_PRICE,
                                    "shares": config.DRYX_GAPCROSS_HEDGE_SHARES,
                                    "lead_side": gr_side,
                                    "elapsed_s": round(elapsed, 2),
                                    "order_id": order_gr.order_id,
                                })
                    else:
                        log.error("DryX ❌ GAP-CROSS 重试未成交 %s %s · 第%d次，"
                                  "%.0fs 后再试", st.slug, gr_side, st.gap_retry_n,
                                  config.DRYX_GAPCROSS_RETRY_SECONDS)
                        # 重试仍失败 → 改挂 maker 兜底（限时撤），避免反复空跑
                        if (config.DRYX_GAPCROSS_MAKER_FALLBACK and self.exec is not None
                                and st.gcmaker_id is None):
                            mk_price = max(config.MIN_BUY_PRICE,
                                           round(float(gr_ask) - config.DRYX_GAPCROSS_MAKER_OFFSET, 2))
                            order_mk = self._maker(
                                st.tokens[gr_side], gr_side, mk_price,
                                config.DRYX_GAPCROSS_SHARES,
                                "dryx_gapcross_maker", st.slug, st.end_ts)
                            if order_mk is not None:
                                st.gcmaker_id = order_mk.order_id
                                st.gcmaker_side = gr_side
                                st.gcmaker_at = elapsed
                                st.gap_retry_side = None
                                log.warning("DryX 🧷 GAP-CROSS MAKER 兜底(重试后) %s %s @%.2f x%.0f",
                                            st.slug, gr_side, mk_price,
                                            config.DRYX_GAPCROSS_SHARES)
                                self._write({
                                    "event": "dryx_gapcross_maker_placed",
                                    "ts": round(now, 3),
                                    "slug": st.slug, "side": gr_side,
                                    "price": round(mk_price, 4),
                                    "shares": config.DRYX_GAPCROSS_SHARES,
                                    "ask": round(float(gr_ask), 4),
                                    "retry_n": st.gap_retry_n,
                                    "elapsed_s": round(elapsed, 2),
                                    "order_id": order_mk.order_id,
                                })

        # ---------- 2.44 双开窗口规则 DUAL25：135s 内任意 25s 窗口 ≥5 次交叉 → Up/Down 同时 maker 0.25 ×5 ----------
        # 交叉越密集说明波动越激烈，两侧更容易都成交：各 5 份 @0.25 总成本 $2.5，任一方向结算回 $5 → 锁定利润。
        x25_retry_ok = (st.x25_last is None
                        or (elapsed - st.x25_last) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_DUAL25_ENABLED and self.exec is not None
                and not st.warmup and not self._risk.tripped
                and elapsed <= config.DRYX_DUAL25_MAX_SECONDS
                and x25_retry_ok):
            x25_n = sum(1 for t in st.cross_hist
                        if t >= elapsed - config.DRYX_DUAL25_WINDOW - 1e-9)
            if (x25_n >= config.DRYX_DUAL25_CROSSES
                    and (not st.x25_up_placed or not st.x25_dn_placed)):
                st.x25_last = elapsed
                if st.x25_placed_at is None:
                    st.x25_placed_at = elapsed   # 计时起点：满足条件的这个交叉点
                for x25_name in ("Up", "Down"):
                    if ((x25_name == "Up" and st.x25_up_placed)
                            or (x25_name == "Down" and st.x25_dn_placed)):
                        continue
                    # 该方向本场已有持仓 → 本次不挂 maker（该侧机会作废，其它逻辑不变）
                    x25_held = st.up_shares if x25_name == "Up" else st.down_shares
                    if x25_held > 1e-9:
                        if x25_name == "Up":
                            st.x25_up_placed = True
                        else:
                            st.x25_dn_placed = True
                        log.warning("DryX ⏸ DUAL25 跳过 %s · 该方向已有持仓 %.2f 份，"
                                    "本次不挂 maker", x25_name, x25_held)
                        self._write({
                            "event": "dryx_x25_skip", "ts": round(now, 3),
                            "slug": st.slug, "side": x25_name,
                            "held_shares": round(float(x25_held), 4),
                            "crosses": st.crosses, "window_crosses": x25_n,
                            "elapsed_s": round(elapsed, 2),
                        })
                        continue
                    order_x25 = self._maker(
                        st.tokens[x25_name], x25_name,
                        float(config.DRYX_DUAL25_PRICE),
                        float(config.DRYX_DUAL25_SHARES), "dryx_x25",
                        st.slug, st.end_ts)
                    if order_x25 is not None:
                        if x25_name == "Up":
                            st.x25_up_placed = True
                            st.x25_up_id = order_x25.order_id
                        else:
                            st.x25_dn_placed = True
                            st.x25_dn_id = order_x25.order_id
                        log.warning("DryX 🧷 DUAL25 MAKER %s %s @%.2f x%.0f · "
                                    "%.0fs内 %d次交叉 / %.0fs窗口 (order=%s)",
                                    st.slug, x25_name, config.DRYX_DUAL25_PRICE,
                                    float(order_x25.shares), elapsed, x25_n,
                                    config.DRYX_DUAL25_WINDOW, order_x25.order_id)
                        self._write({
                            "event": "dryx_x25_place", "ts": round(now, 3),
                            "slug": st.slug, "side": x25_name,
                            "price": round(float(config.DRYX_DUAL25_PRICE), 4),
                            "shares": float(order_x25.shares),
                            "crosses": st.crosses, "window_crosses": x25_n,
                            "window_s": config.DRYX_DUAL25_WINDOW,
                            "elapsed_s": round(elapsed, 2),
                            "order_id": order_x25.order_id,
                        })
                    else:
                        log.error("DryX ❌ DUAL25 挂单失败 %s %s @%.2f · %.0fs 后重试",
                                  st.slug, x25_name, config.DRYX_DUAL25_PRICE,
                                  config.DRYX_RETRY_SECONDS)

        # ---------- 2.45 交叉>9 且领先 ask 突破均线前高：taker 5 份 + 反向对冲 ----------
        # 领先方 ask 超过该侧均线历史最高值即 taker 5 份；成交后按 1-成交价-0.1
        # 在反向挂 maker 5 份（价<0.1 时按最低 $1 折算份数），锁定对冲利润。
        mc9_retry_ok = (st.mc9_at is None
                        or (elapsed - st.mc9_at) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_CROSS9_ENABLED and self.exec is not None
                and not st.mc9_done and not st.warmup
                and st.crosses > config.DRYX_CROSS9_CROSSES
                and mc9_retry_ok and not self._same_tick_ma_break(st, elapsed)
                and not self._risk.tripped):
            mc9_side = "up" if diff > 0 else ("down" if diff < 0 else None)
            if mc9_side is not None:
                mc9_ask = up_ask if mc9_side == "up" else dn_ask
                mc9_peak = st.ma_peak_up if mc9_side == "up" else st.ma_peak_dn
                mc9_book = up_book if mc9_side == "up" else dn_book
                if (mc9_ask is not None and mc9_peak > 0 and mc9_ask > mc9_peak
                        and self._book_ok(mc9_book, st, elapsed, "cross9")):
                    mc9_name = "Up" if mc9_side == "up" else "Down"
                    price_9 = max(float(mc9_ask), config.MIN_BUY_PRICE)
                    min_9 = self._min_taker_shares(price_9)
                    size_9 = max(float(config.DRYX_CROSS9_SHARES), min_9)
                    prev_cost = st.cost
                    prev_sh = st.up_shares if mc9_side == "up" else st.down_shares
                    st.mc9_at = elapsed
                    ok_9 = self._taker_buy(st, mc9_name, price_9, "dryx_cross9",
                                           elapsed, size=size_9, min_shares=min_9)
                    actual_9 = st.cost - prev_cost
                    if ok_9:
                        got_9 = ((st.up_shares if mc9_side == "up" else st.down_shares)
                                 - prev_sh)
                        st.mc9_done = True
                        st.mc9_side = mc9_name
                        st.mc9_price = (actual_9 / got_9) if got_9 > 0 else price_9
                        self._risk.record(actual_9)
                        log.warning("DryX ✅ CROSS9 TAKER %s %s @%.3f x%.2f "
                                    "cost=$%.4f · 交叉%d次 ask%.3f > 均线峰%.3f",
                                    st.slug, mc9_name, st.mc9_price, got_9, actual_9,
                                    st.crosses, mc9_ask, mc9_peak)
                        self._write({
                            "event": "dryx_cross9_take", "ts": round(now, 3),
                            "slug": st.slug, "side": mc9_name,
                            "price": round(st.mc9_price, 4),
                            "shares": round(got_9, 2),
                            "ask": round(float(mc9_ask), 4),
                            "ma_peak": round(mc9_peak, 4),
                            "elapsed_s": round(elapsed, 2),
                            "crosses": st.crosses, "cost": round(actual_9, 4),
                        })
                    else:
                        log.error("DryX ❌ CROSS9 TAKER 未成交 %s · %.0fs 后重试",
                                  st.slug, config.DRYX_RETRY_SECONDS)

        # 2.46 对冲：领先 taker 成交后，仅当反向持仓份数 < 领先方持仓份数时，
        #      在反向挂 maker DRYX_CROSS9_HEDGE_SHARES 份 @ DRYX_CROSS9_HEDGE_PRICE(0.05)；
        #      不再按 1-成交价-0.1 定价。反向份数已不少于领先方则本场不再对冲。
        mc9h_retry_ok = (st.mc9_hedge_last is None
                         or (elapsed - st.mc9_hedge_last) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_CROSS9_ENABLED and self.exec is not None
                and st.mc9_done and not st.mc9_hedge_done and not st.mc9_hedge_id
                and not st.warmup and mc9h_retry_ok and not self._risk.tripped):
            hedge_name = "Down" if st.mc9_side == "Up" else "Up"
            hedge_held = st.up_shares if hedge_name == "Up" else st.down_shares
            lead_held = st.up_shares if st.mc9_side == "Up" else st.down_shares
            hp = float(config.DRYX_CROSS9_HEDGE_PRICE)
            hshare = float(config.DRYX_CROSS9_HEDGE_SHARES)
            if hedge_held + 1e-9 >= lead_held:
                # 反向份数已不少于领先方：不需要补对冲，直接结束本场对冲
                st.mc9_hedge_done = True
                log.info("DryX CROSS9 HEDGE 跳过 %s · 反向%s %.2f份 ≥ 领先%s %.2f份",
                         st.slug, hedge_name, hedge_held, st.mc9_side, lead_held)
                self._write({
                    "event": "dryx_cross9_hedge_skip", "ts": round(now, 3),
                    "slug": st.slug, "side": hedge_name,
                    "hedge_held": round(hedge_held, 4),
                    "lead_held": round(lead_held, 4),
                    "elapsed_s": round(elapsed, 2),
                })
            else:
                st.mc9_hedge_last = elapsed
                order_h = self._maker(
                    st.tokens[hedge_name], hedge_name, hp, hshare,
                    "dryx_cross9_hedge", st.slug, st.end_ts)
                if order_h is not None:
                    st.mc9_hedge_id = order_h.order_id
                    st.mc9_hedge_side = hedge_name
                    st.mc9_hedge_price = hp
                    st.mc9_hedge_shares = hshare
                    log.warning("DryX 🧷 CROSS9 HEDGE %s %s @%.2f x%.0f "
                                "· 反向%.2f份 < 领先%.2f份 (order=%s)",
                                st.slug, hedge_name, hp, hshare,
                                hedge_held, lead_held, order_h.order_id)
                    self._write({
                        "event": "dryx_cross9_hedge_placed", "ts": round(now, 3),
                        "slug": st.slug, "side": hedge_name,
                        "price": round(hp, 4), "shares": round(hshare, 2),
                        "hedge_held": round(hedge_held, 4),
                        "lead_held": round(lead_held, 4),
                        "lead_price": round(float(st.mc9_price or 0), 4),
                        "elapsed_s": round(elapsed, 2),
                        "order_id": order_h.order_id,
                    })
                else:
                    log.error("DryX ❌ CROSS9 HEDGE 挂单失败 %s %s @%.2f · %.0fs 后重试",
                              st.slug, hedge_name, hp, config.DRYX_RETRY_SECONDS)

        # ---------- 2.46b 交叉>10 + 旧 ask 高点≤阈值 + lead ask 创新高：maker 挂 lead 均线峰（每场一次） ----------
        # 条件：elapsed≥120、交叉次数>10、本拍更新前的全场 ask 最高≤0.68、lead 当前 ask 突破该旧高，
        #       且 lead 均线历史最高 < 当前 ask（post-only 不越价）→ 按 lead 均线峰挂 maker 5 份。
        c10m_retry_ok = (st.c10m_last is None
                         or (elapsed - st.c10m_last) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_CROSS10M_ENABLED and self.exec is not None
                and not st.warmup and not st.c10m_placed
                and st.crosses > config.DRYX_CROSS10M_CROSSES
                and elapsed >= config.DRYX_CROSS10M_SECONDS
                and c10m_retry_ok and not self._risk.tripped):
            c10m_side = "up" if diff > 0 else ("down" if diff < 0 else None)
            if c10m_side is not None:
                c10m_name = "Up" if c10m_side == "up" else "Down"
                c10m_ask = up_ask if c10m_side == "up" else dn_ask
                c10m_peak = st.ma_peak_up if c10m_side == "up" else st.ma_peak_dn
                c10m_book = up_book if c10m_side == "up" else dn_book
                if (c10m_ask is not None and c10m_peak > 0
                        and st.max_ask_before <= config.DRYX_CROSS10M_ASK_HIGH_MAX + 1e-9
                        and float(c10m_ask) > st.max_ask_before + 1e-9
                        and c10m_peak < float(c10m_ask) - 1e-9
                        and self._book_ok(c10m_book, st, elapsed, "cross10m")):
                    order_c10m = self._maker(
                        st.tokens[c10m_name], c10m_name, float(c10m_peak),
                        float(config.DRYX_CROSS10M_SHARES), "dryx_cross10m",
                        st.slug, st.end_ts)
                    st.c10m_last = elapsed
                    if order_c10m is not None:
                        st.c10m_placed = True
                        st.c10m_id = order_c10m.order_id
                        st.c10m_side = c10m_name
                        st.c10m_price = float(c10m_peak)
                        st.c10m_shares = float(order_c10m.shares)
                        st.c10m_at = elapsed
                        log.warning("DryX 🧷 CROSS10M MAKER %s %s @%.3f x%.0f · "
                                    "交叉%d次 旧ask高%.3f≤%.2f 现ask%.3f 均线峰%.3f (限时%.0fs)",
                                    st.slug, c10m_name, float(c10m_peak),
                                    float(order_c10m.shares), st.crosses,
                                    st.max_ask_before, config.DRYX_CROSS10M_ASK_HIGH_MAX,
                                    float(c10m_ask), c10m_peak,
                                    config.DRYX_CROSS10M_CANCEL_SECONDS)
                        self._write({
                            "event": "dryx_cross10m_place", "ts": round(now, 3),
                            "slug": st.slug, "side": c10m_name,
                            "price": round(float(c10m_peak), 4),
                            "shares": float(order_c10m.shares),
                            "ask": round(float(c10m_ask), 4),
                            "ask_high_prev": round(st.max_ask_before, 4),
                            "crosses": st.crosses,
                            "elapsed_s": round(elapsed, 2),
                            "hold_s": config.DRYX_CROSS10M_CANCEL_SECONDS,
                            "order_id": order_c10m.order_id,
                        })
                    else:
                        log.error("DryX ❌ CROSS10M 挂单失败 %s %s @%.3f · %.0fs 后重试",
                                  st.slug, c10m_name, float(c10m_peak),
                                  config.DRYX_RETRY_SECONDS)

        # 2.46c CROSS10M 成交后：反向固定 0.08 挂 maker 5 份（每场一次）
        c10mh_retry_ok = (st.c10m_hedge_last is None
                          or (elapsed - st.c10m_hedge_last) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_CROSS10M_ENABLED and self.exec is not None
                and st.c10m_done and not st.c10m_hedge_done and not st.c10m_hedge_id
                and c10mh_retry_ok):
            c10m_hedge_name = "Down" if st.c10m_side == "Up" else "Up"
            c10m_hp = float(config.DRYX_CROSS10M_HEDGE_PRICE)
            c10m_hs = float(config.DRYX_CROSS10M_HEDGE_SHARES)
            order_c10mh = self._maker(
                st.tokens[c10m_hedge_name], c10m_hedge_name, c10m_hp, c10m_hs,
                "dryx_cross10m_hedge", st.slug, st.end_ts)
            st.c10m_hedge_last = elapsed
            if order_c10mh is not None:
                st.c10m_hedge_id = order_c10mh.order_id
                log.warning("DryX 🧷 CROSS10M HEDGE %s %s @%.2f x%.0f "
                            "（%s 已成交，挂反向对冲）",
                            st.slug, c10m_hedge_name, c10m_hp,
                            float(order_c10mh.shares), st.c10m_side)
                self._write({
                    "event": "dryx_cross10m_hedge_place", "ts": round(now, 3),
                    "slug": st.slug, "side": c10m_hedge_name,
                    "price": round(c10m_hp, 4),
                    "shares": float(order_c10mh.shares),
                    "lead_side": st.c10m_side,
                    "lead_price": round(float(st.c10m_price or 0), 4),
                    "elapsed_s": round(elapsed, 2),
                    "order_id": order_c10mh.order_id,
                })
            else:
                log.error("DryX ❌ CROSS10M HEDGE 挂单失败 %s %s @%.2f · %.0fs 后重试",
                          st.slug, c10m_hedge_name, c10m_hp,
                          config.DRYX_RETRY_SECONDS)

        # ---------- 2.47 交叉≥15 后 新 lead 均线破旧 lead 高点：taker $3（每场一次） ----------
        c15_retry_ok = (st.cross15_last is None
                        or (elapsed - st.cross15_last) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_CROSS15_ENABLED and self.exec is not None
                and not st.warmup and not st.cross15_done
                and elapsed <= config.DRYX_CROSS15_DEADLINE_SECONDS + 1e-9
                and st.crosses >= config.DRYX_CROSS15_CROSSES
                and st.last_cross_at is not None
                and st.last_cross_side is not None
                and c15_retry_ok and not self._risk.tripped):
            c15_side = st.last_cross_side
            c15_name = "Up" if c15_side == "up" else "Down"
            c15_ask = up_ask if c15_side == "up" else dn_ask
            c15_book = up_book if c15_side == "up" else dn_book
            c15_ma = ((st.ma_up_sum / st.ma_up_n) if c15_side == "up"
                      else (st.ma_dn_sum / st.ma_dn_n))
            c15_opp_peak = st.ma_peak_dn if c15_side == "up" else st.ma_peak_up
            # ask 只允许 0.60–0.70 或 0.80–0.90，区间外不下单（180s 内继续等待）
            c15_ask_ok = (c15_ask is not None and (
                config.DRYX_CROSS15_ASK_MIN - 1e-9 <= float(c15_ask)
                <= config.DRYX_CROSS15_ASK_MID_MAX + 1e-9
                or config.DRYX_CROSS15_ASK_HIGH_MIN - 1e-9 <= float(c15_ask)
                <= config.DRYX_CROSS15_ASK_HIGH_MAX + 1e-9))
            if c15_ask is not None and not c15_ask_ok:
                c15_key = (st.slug, "cross15:ask_band")
                if time.time() - self._filter_log.get(c15_key, 0.0) >= 30:
                    self._filter_log[c15_key] = time.time()
                    log.info("DryX ⏭ CROSS15 ask 区间外 %s · ask=%.3f（允许 %.2f–%.2f / %.2f–%.2f）",
                             st.slug, float(c15_ask),
                             config.DRYX_CROSS15_ASK_MIN,
                             config.DRYX_CROSS15_ASK_MID_MAX,
                             config.DRYX_CROSS15_ASK_HIGH_MIN,
                             config.DRYX_CROSS15_ASK_HIGH_MAX)
            if (c15_ask_ok and c15_ma > 0 and c15_opp_peak > 0
                    and c15_ma > c15_opp_peak + config.DRYX_MA_BREAK_EDGE_MIN
                    and self._book_ok(c15_book, st, elapsed, "cross15")):
                c15_price = max(float(c15_ask), config.MIN_BUY_PRICE)
                c15_min = self._min_taker_shares(c15_price)
                c15_size = max(c15_min, 5.0)
                prev_cost = st.cost
                st.cross15_last = elapsed
                ok_c15 = self._taker_buy(st, c15_name, c15_price, "dryx_cross15",
                                         elapsed, size=c15_size, min_shares=c15_min)
                add_c15 = st.cost - prev_cost
                if ok_c15:
                    st.cross15_done = True
                    c15_shares = (st.up_shares if c15_name == "Up"
                                  else st.down_shares)
                    self._risk.record(add_c15)
                    log.warning("DryX ✅ CROSS15 %s %s @%.3f x%.2f cost=$%.4f · "
                                "交叉%d次 均线%.3f 破旧lead峰%.3f",
                                st.slug, c15_name, c15_price, c15_shares, add_c15,
                                st.crosses, c15_ma, c15_opp_peak)
                    self._write({
                        "event": "dryx_cross15", "ts": round(now, 3),
                        "slug": st.slug, "side": c15_name,
                        "price": round(c15_price, 4),
                        "shares": round(c15_shares, 2),
                        "ma": round(c15_ma, 4),
                        "ma_opp_peak": round(c15_opp_peak, 4),
                        "crosses": st.crosses,
                        "last_cross_at": round(st.last_cross_at, 2),
                        "elapsed_s": round(elapsed, 2),
                        "cost": round(add_c15, 4),
                    })
                else:
                    log.error("DryX ❌ CROSS15 TAKER 未成交 %s · %.0fs 后重试",
                              st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 2.47b CROSS20：19→20 次交叉那一拍锁定 lead，taker 5 份 ----------
        # 后续交叉改变 lead 也不改方向；下单失败后按 DRYX_RETRY_SECONDS 继续尝试原方向。
        c20_retry_ok = (st.cross20_last is None
                        or (elapsed - st.cross20_last) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_CROSS20_ENABLED and self.exec is not None
                and not st.warmup and not st.cross20_done
                and c20_retry_ok and not self._risk.tripped):
            if (st.cross20_side is None
                    and st.crosses == config.DRYX_CROSS20_CROSSES
                    and st.last_cross_side in ("up", "down")
                    and st.last_cross_at is not None):
                st.cross20_side = "Up" if st.last_cross_side == "up" else "Down"
                st.cross20_at = float(st.last_cross_at)
                log.warning("DryX 🎯 CROSS20 锁定 %s · 第%d次交叉 lead=%s @%.1fs",
                            st.slug, st.crosses, st.cross20_side, st.cross20_at)
                self._write({
                    "event": "dryx_cross20_arm", "ts": round(now, 3),
                    "slug": st.slug, "side": st.cross20_side,
                    "crosses": st.crosses,
                    "cross_at": round(st.cross20_at, 2),
                    "shares": float(config.DRYX_CROSS20_SHARES),
                    "elapsed_s": round(elapsed, 2),
                })
            if st.cross20_side is not None:
                c20_name = st.cross20_side
                c20_ask = up_ask if c20_name == "Up" else dn_ask
                c20_book = up_book if c20_name == "Up" else dn_book
                if (c20_ask is not None
                        and self._book_ok(c20_book, st, elapsed, "cross20")):
                    c20_price = max(float(c20_ask), config.MIN_BUY_PRICE)
                    c20_min = self._min_taker_shares(c20_price)
                    c20_size = max(c20_min, float(config.DRYX_CROSS20_SHARES))
                    prev_cost = st.cost
                    st.cross20_last = elapsed
                    ok_c20 = self._taker_buy(st, c20_name, c20_price, "dryx_cross20",
                                             elapsed, size=c20_size, min_shares=c20_min)
                    add_c20 = st.cost - prev_cost
                    if ok_c20:
                        st.cross20_done = True
                        self._risk.record(add_c20)
                        log.warning("DryX ✅ CROSS20 %s %s @%.3f x%.2f cost=$%.4f · "
                                    "第%d次lead锁定@%.1fs 当前交叉%d次",
                                    st.slug, c20_name, c20_price, c20_size, add_c20,
                                    int(config.DRYX_CROSS20_CROSSES), st.cross20_at, st.crosses)
                        self._write({
                            "event": "dryx_cross20", "ts": round(now, 3),
                            "slug": st.slug, "side": c20_name,
                            "price": round(c20_price, 4),
                            "shares": round(c20_size, 2),
                            "trigger_crosses": int(config.DRYX_CROSS20_CROSSES),
                            "trigger_cross_at": round(st.cross20_at, 2),
                            "crosses": st.crosses,
                            "elapsed_s": round(elapsed, 2),
                            "cost": round(add_c20, 4),
                        })
                    else:
                        log.error("DryX ❌ CROSS20 TAKER 未成交 %s %s · %.0fs 后按第20次lead继续重试",
                                  st.slug, c20_name, config.DRYX_RETRY_SECONDS)

        # ---------- 2.48 低吸 DIPBUY：初始偏离≥阈值 且 开盘窗口内出现过交叉 → 初始落后方 maker 固定价（每场一次） ----------
        # 开盘第一拍 edge0（|mid-0.5|）≥ 阈值的市场，初始即有明显领先/落后结构；
        # 交叉须发生在开盘前 DRYX_DIPBUY_CROSS_WINDOW 秒内（armed 门控），窗口内无交叉则本场不激活；
        # 激活后在初始落后一方按固定价挂 post-only 低价单低吸博反转；
        # 挂出到 DRYX_DIPBUY_CANCEL_SECONDS（默认230s）仍未成交则超时撤单，本场不再补挂。
        # 成交由 maker 轮询入账；挂单失败走冷却重试。
        dip_retry_ok = (st.dipbuy_last is None
                        or (elapsed - st.dipbuy_last) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_DIPBUY_ENABLED and self.exec is not None
                and not st.warmup and not st.dipbuy_placed and st.dipbuy_id is None
                and st.dipbuy_armed
                and st.edge0 is not None and st.edge0 >= config.DRYX_DIPBUY_EDGE_MIN
                and st.init_behind_side is not None
                and dip_retry_ok and not self._risk.tripped):
            dp_name = st.init_behind_side
            dp_ask = up_ask if dp_name == "Up" else dn_ask
            # post-only 买价不得 ≥ 当前 ask（越价会被交易所拒）；ask 已更低时静默等回落
            if dp_ask is not None and dp_ask > config.DRYX_DIPBUY_PRICE + 1e-9:
                order_dp = self._maker(
                    st.tokens[dp_name], dp_name, config.DRYX_DIPBUY_PRICE,
                    config.DRYX_DIPBUY_SHARES, "dryx_dipbuy", st.slug, st.end_ts)
                if order_dp is not None:
                    st.dipbuy_id = order_dp.order_id
                    st.dipbuy_side = dp_name
                    st.dipbuy_placed = True
                    log.warning(
                        "DryX 🧷 DIPBUY %s %s @%.2f x%.0f · edge0=%.3f≥%.2f "
                        "交叉@%.1fs(窗口%.0fs内) 初始落后方低吸 (order=%s)",
                        st.slug, dp_name, config.DRYX_DIPBUY_PRICE,
                        config.DRYX_DIPBUY_SHARES, st.edge0,
                        config.DRYX_DIPBUY_EDGE_MIN, st.dipbuy_arm_at,
                        config.DRYX_DIPBUY_CROSS_WINDOW,
                        order_dp.order_id)
                    self._write({
                        "event": "dryx_dipbuy_placed", "ts": round(now, 3),
                        "slug": st.slug, "side": dp_name,
                        "price": config.DRYX_DIPBUY_PRICE,
                        "shares": config.DRYX_DIPBUY_SHARES,
                        "edge0": round(st.edge0, 4),
                        "arm_cross_at": round(st.dipbuy_arm_at, 2),
                        "elapsed_s": round(elapsed, 2),
                        "order_id": order_dp.order_id,
                    })
                else:
                    st.dipbuy_last = elapsed
                    log.error("DryX ❌ DIPBUY 挂单失败 %s %s @%.2f · %.0fs 后重试",
                              st.slug, dp_name, config.DRYX_DIPBUY_PRICE,
                              config.DRYX_RETRY_SECONDS)

        # ---------- 2.48b BURST：密集交叉→沉寂→突破前高三段式（武装/就绪/触发） ----------
        # 一阶段（武装）：elapsed ≤ ARM_SECONDS 时 crosses ≥ ARM_CROSSES → 冻结武装时刻 + 两侧 ma_peak 快照
        # 二阶段（就绪）：武装后 elapsed ≥ SETTLE_SECONDS 且 crosses 仍 == 武装时的值 → 沉寂确认
        # 三阶段（触发）：就绪后（≤ CUTOFF_SECONDS），lead ask 连续 ≥ BREAK_TICKS 拍高于
        #               "其侧快照 ma_peak + BREAK_EDGE" → taker lead 5 份，一局一次，失败冷却重试
        if (config.DRYX_BURST_ENABLED and self.exec is not None
                and not st.burst_armed and not st.warmup
                and elapsed <= config.DRYX_BURST_ARM_SECONDS
                and st.crosses >= config.DRYX_BURST_ARM_CROSSES):
            st.burst_armed = True
            st.burst_arm_at = elapsed
            st.burst_arm_crosses = st.crosses
            st.burst_level_up = st.ma_peak_up   # 武装时刻两侧均线峰快照（后续"突破前均值高点"的基线）
            st.burst_level_dn = st.ma_peak_dn
            log.info("DryX BURST 武装 %s · %.1fs  crosses=%d≥%d  快照 peak_up=%.3f peak_dn=%.3f",
                     st.slug, elapsed, st.crosses, config.DRYX_BURST_ARM_CROSSES,
                     st.burst_level_up, st.burst_level_dn)
            self._write({
                "event": "dryx_burst_arm", "ts": round(now, 3),
                "slug": st.slug, "arm_at": round(elapsed, 2),
                "arm_crosses": st.crosses,
                "level_up": round(st.burst_level_up, 4),
                "level_dn": round(st.burst_level_dn, 4),
            })
        if (config.DRYX_BURST_ENABLED and self.exec is not None
                and st.burst_armed and not st.burst_ready
                and elapsed >= config.DRYX_BURST_SETTLE_SECONDS
                and st.crosses == st.burst_arm_crosses):   # 武装后 0 新交叉 = 沉寂成立
            st.burst_ready = True
            log.info("DryX BURST 就绪 %s · %.1fs  crosses 维持 %d（武装后 0 新交叉）",
                     st.slug, elapsed, st.crosses)
            self._write({
                "event": "dryx_burst_ready", "ts": round(now, 3),
                "slug": st.slug, "elapsed_s": round(elapsed, 2),
                "crosses": st.crosses,
            })
        # 三阶段：就绪后每拍计算连续突破拍数 + taker 触发
        if (config.DRYX_BURST_ENABLED and self.exec is not None
                and st.burst_ready and not st.burst_done
                and not st.warmup and elapsed <= config.DRYX_BURST_CUTOFF_SECONDS):
            b_lead_side = None
            b_lead_ask = None
            b_base_line = None
            if diff > 0:
                b_lead_side, b_lead_ask, b_base_line = "Up", up_ask, st.burst_level_up
            elif diff < 0:
                b_lead_side, b_lead_ask, b_base_line = "Down", dn_ask, st.burst_level_dn
            b_breaking = (b_lead_ask is not None
                          and float(b_lead_ask) > b_base_line + config.DRYX_BURST_BREAK_EDGE - 1e-9)
            if b_breaking:
                st.burst_break_count += 1
            else:
                st.burst_break_count = 0
            b_retry_ok = (st.burst_last is None
                          or (elapsed - st.burst_last) >= config.DRYX_RETRY_SECONDS)
            b_max_ok = (b_lead_ask is None
                        or float(b_lead_ask) <= config.DRYX_BURST_MAX_ASK + 1e-9)
            if (st.burst_break_count >= config.DRYX_BURST_BREAK_TICKS
                    and b_lead_side is not None and b_lead_ask is not None
                    and b_breaking and b_retry_ok and b_max_ok and not self._risk.tripped):
                b_price = max(float(b_lead_ask), config.MIN_BUY_PRICE)
                b_book = up_book if b_lead_side == "Up" else dn_book
                if self._book_ok(b_book, st, elapsed, "burst"):
                    b_min = self._min_taker_shares(b_price)
                    b_shares = max(b_min, float(config.DRYX_BURST_SHARES))
                    st.burst_last = elapsed
                    prev_cost = st.cost
                    ok_b = self._taker_buy(st, b_lead_side, b_price, "dryx_burst",
                                           elapsed, size=b_shares, min_shares=b_min)
                    add_b = st.cost - prev_cost
                    if ok_b:
                        st.burst_done = True
                        st.burst_break_count = 0
                        self._risk.record(add_b)
                        log.warning(
                            "DryX ✅ BURST %s %s @%.3f x%.2f cost=$%.4f · "
                            "密集波动%d次(≤%.0fs)→沉寂到%.0fs  连续%d拍破基线%.3f  lead ask %.3f",
                            st.slug, b_lead_side, b_price, b_shares, add_b,
                            st.burst_arm_crosses, config.DRYX_BURST_ARM_SECONDS,
                            config.DRYX_BURST_SETTLE_SECONDS,
                            st.burst_break_count, b_base_line, float(b_lead_ask))
                        self._write({
                            "event": "dryx_burst", "ts": round(now, 3),
                            "slug": st.slug, "side": b_lead_side,
                            "price": round(b_price, 4), "shares": round(b_shares, 2),
                            "arm_crosses": st.burst_arm_crosses,
                            "level_up": round(st.burst_level_up, 4),
                            "level_dn": round(st.burst_level_dn, 4),
                            "break_count": st.burst_break_count,
                            "elapsed_s": round(elapsed, 2),
                            "cost": round(add_b, 4),
                        })
                    else:
                        log.error("DryX ❌ BURST TAKER 未成交 %s · %.0fs 后重试",
                                  st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 2.48c JUMP：连续两拍 mid 急变 ≥Δ，突发方向 ask≤上限 → taker 5 份（一场一次） ----------
        # 窗口 180–238s（早于 240s 末段禁开仓）；spread≤0.03 / depth≥5 沿用全局 _book_ok 闸门。
        j_delta = (up_mid - st.jump_prev_up_mid
                   if st.jump_prev_up_mid is not None else None)
        j_prev_delta = st.jump_prev_delta_up
        st.jump_prev_up_mid = up_mid
        st.jump_prev_delta_up = j_delta
        j_retry_ok = (st.jump_last is None
                      or (elapsed - st.jump_last) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_JUMP_ENABLED and self.exec is not None
                and not st.warmup and not st.jump_done and j_retry_ok
                and elapsed >= config.DRYX_JUMP_START - 1e-9
                and elapsed <= config.DRYX_JUMP_END + 1e-9
                and st.crosses >= config.DRYX_JUMP_MIN_CROSSES
                and not self._risk.tripped):
            j_need = config.DRYX_JUMP_DELTA - 1e-9
            j_two = (j_delta is not None and j_prev_delta is not None
                     and abs(j_delta) >= j_need
                     and abs(j_prev_delta) >= j_need
                     and (j_delta > 0) == (j_prev_delta > 0))
            if j_two:
                j_side = "Up" if j_delta > 0 else "Down"
                j_ask = up_ask if j_side == "Up" else dn_ask
                j_book = up_book if j_side == "Up" else dn_book
                if (j_ask is not None
                        and float(j_ask) <= config.DRYX_JUMP_MAX_ASK + 1e-9
                        and self._book_ok(j_book, st, elapsed, "jump")):
                    j_price = max(float(j_ask), config.MIN_BUY_PRICE)
                    j_min = self._min_taker_shares(j_price)
                    j_shares = max(j_min, float(config.DRYX_JUMP_SHARES))
                    st.jump_last = elapsed
                    prev_cost = st.cost
                    ok_j = self._taker_buy(st, j_side, j_price, "dryx_jump",
                                           elapsed, size=j_shares,
                                           min_shares=j_min)
                    add_j = st.cost - prev_cost
                    if ok_j:
                        st.jump_done = True
                        j_filled = (st.up_shares if j_side == "Up"
                                    else st.down_shares)
                        self._risk.record(add_j)
                        log.warning("DryX ✅ JUMP %s %s @%.3f x%.2f cost=$%.4f · "
                                    "%.1fs 连续两拍 Δmid=%+.3f/%+.3f 交叉%d次",
                                    st.slug, j_side, j_price, j_filled, add_j,
                                    elapsed, j_prev_delta, j_delta, st.crosses)
                        self._write({
                            "event": "dryx_jump", "ts": round(now, 3),
                            "slug": st.slug, "side": j_side,
                            "price": round(j_price, 4),
                            "shares": round(j_filled, 2),
                            "delta_prev": round(j_prev_delta, 4),
                            "delta_now": round(j_delta, 4),
                            "crosses": st.crosses,
                            "elapsed_s": round(elapsed, 2),
                            "cost": round(add_j, 4),
                        })
                    else:
                        log.error("DryX ❌ JUMP 未成交 %s · %.0fs 后重试",
                                  st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 2.48d EDGEJUMP：210–240s 内相邻两拍 |Δedge| ≥ 阈值 → taker 当时 lead 5 份（一场一次） ----------
        # edge=|up_mid-0.5|；Δedge 取相邻两拍 edge 之差的绝对值；平注不倍投，ask≤上限，沿用 _book_ok 闸门。
        ej_edge = abs(up_mid - 0.5)
        ej_delta = (ej_edge - st.ej_prev_edge
                    if st.ej_prev_edge is not None else None)
        st.ej_prev_edge = ej_edge
        # 开盘暂停窗口（按开盘北京时间）：09-10 / 12-13 / 19-20 / 23-24
        if not st.ej_seen:
            st.ej_seen = True
            ej_open = time.gmtime(st.start_ts + 8 * 3600)
            ej_minute = ej_open.tm_hour * 60 + ej_open.tm_min
            for _ws, _we in ((9 * 60, 10 * 60), (12 * 60, 13 * 60),
                             (19 * 60, 20 * 60), (23 * 60, 24 * 60)):
                if _ws <= ej_minute < _we:
                    st.ej_skip = "beijing_%02d_%02d" % (_ws // 60, _we // 60)
                    break
            if st.ej_skip:
                log.info("DryX ⏭ EDGEJUMP %s · 本场暂停（%s，开盘北京%02d:%02d）",
                         st.slug, st.ej_skip, ej_open.tm_hour, ej_open.tm_min)
                self._write({"event": "dryx_edgejump_skip", "ts": round(now, 3),
                             "slug": st.slug, "reason": st.ej_skip,
                             "open_hour": ej_open.tm_hour,
                             "open_minute": ej_open.tm_min})
        ej_retry_ok = (st.ej_last is None
                       or (elapsed - st.ej_last) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_EDGEJUMP_ENABLED and self.exec is not None
                and not st.warmup and not st.ej_done and not st.ej_skip and ej_retry_ok
                and elapsed >= config.DRYX_EDGEJUMP_START - 1e-9
                and elapsed <= config.DRYX_EDGEJUMP_END + 1e-9
                and not self._risk.tripped):
            ej_abs = abs(ej_delta) if ej_delta is not None else None
            if (ej_abs is not None
                    and ej_abs >= config.DRYX_EDGEJUMP_DELTA - 1e-9
                    and ej_abs <= config.DRYX_EDGEJUMP_DELTA_MAX + 1e-9):
                ej_side = "Up" if up_mid > dn_mid else "Down"
                ej_ask = up_ask if ej_side == "Up" else dn_ask
                ej_book = up_book if ej_side == "Up" else dn_book
                if (ej_ask is not None
                        and float(ej_ask) <= config.DRYX_EDGEJUMP_MAX_ASK + 1e-9
                        and self._book_ok(ej_book, st, elapsed, "edgejump")):
                    ej_price = max(float(ej_ask), config.MIN_BUY_PRICE)
                    ej_min = self._min_taker_shares(ej_price)
                    ej_shares = max(ej_min, float(config.DRYX_EDGEJUMP_SHARES))
                    st.ej_last = elapsed
                    prev_cost = st.cost
                    ok_ej = self._taker_buy(st, ej_side, ej_price, "dryx_edgejump",
                                            elapsed, size=ej_shares,
                                            min_shares=ej_min)
                    add_ej = st.cost - prev_cost
                    if ok_ej:
                        st.ej_done = True
                        ej_filled = (st.up_shares if ej_side == "Up"
                                     else st.down_shares)
                        self._risk.record(add_ej)
                        log.warning("DryX ✅ EDGEJUMP %s %s @%.3f x%.2f cost=$%.4f · "
                                    "%.1fs Δedge=%+.3f edge=%.3f",
                                    st.slug, ej_side, ej_price, ej_filled, add_ej,
                                    elapsed, ej_delta, ej_edge)
                        self._write({
                            "event": "dryx_edgejump", "ts": round(now, 3),
                            "slug": st.slug, "side": ej_side,
                            "price": round(ej_price, 4),
                            "shares": round(ej_filled, 2),
                            "delta_edge": round(ej_delta, 4),
                            "edge_now": round(ej_edge, 4),
                            "elapsed_s": round(elapsed, 2),
                            "cost": round(add_ej, 4),
                        })
                    else:
                        log.error("DryX ❌ EDGEJUMP 未成交 %s · %.0fs 后重试",
                                  st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 2.48d2 SPIKERET：30s后5s内|差|跳升≥0.35且峰值≥0.70 → 15s内回落≥0.25 → 翻转首拍买新lead(ask 0.65~0.75) 5份 ----------
        if config.DRYX_SPIKERET_ENABLED and not st.sr_done and self.exec is not None:
            _sr_abs = abs(diff)
            st.sr_hist.append((elapsed, _sr_abs))
            _sr_cut = elapsed - config.DRYX_SPIKERET_RISE_WINDOW
            while len(st.sr_hist) > 2 and st.sr_hist[0][0] < _sr_cut - 1e-9:
                st.sr_hist.pop(0)
            if st.sr_state == 0:
                if (not st.warmup and not self._risk.tripped
                        and elapsed >= config.DRYX_SPIKERET_START_SECONDS - 1e-9
                        and _sr_abs >= config.DRYX_SPIKERET_PEAK_MIN - 1e-9):
                    _sr_base = st.sr_hist[0][1]
                    if _sr_abs - _sr_base >= config.DRYX_SPIKERET_RISE_MIN - 1e-9:
                        st.sr_state = 1
                        st.sr_side = "Up" if diff > 0 else "Down"
                        st.sr_peak = _sr_abs
                        st.sr_spike_at = elapsed
                        log.warning("DryX ⚡ SPIKERET 尖刺 %s · %.1fs |差|=%.3f 5s内+%.3f 侧=%s",
                                    st.slug, elapsed, _sr_abs,
                                    _sr_abs - _sr_base, st.sr_side)
                        self._write({"event": "dryx_spikeret_spike", "ts": round(now, 3),
                                     "slug": st.slug, "side": st.sr_side,
                                     "abs_diff": round(_sr_abs, 4),
                                     "rise": round(_sr_abs - _sr_base, 4),
                                     "elapsed_s": round(elapsed, 2)})
            elif st.sr_state == 1:
                if _sr_abs > st.sr_peak:
                    st.sr_peak = _sr_abs
                if elapsed - st.sr_spike_at > config.DRYX_SPIKERET_RETRACE_SECONDS + 1e-9:
                    st.sr_state = -1
                    log.info("DryX ⏭ SPIKERET %s · 峰值后 %.0fs 未回落 → 本场放弃",
                             st.slug, elapsed - st.sr_spike_at)
                    self._write({"event": "dryx_spikeret_skip", "ts": round(now, 3),
                                 "slug": st.slug, "reason": "retrace_timeout",
                                 "peak": round(st.sr_peak, 4),
                                 "elapsed_s": round(elapsed, 2)})
                elif st.sr_peak - _sr_abs >= config.DRYX_SPIKERET_RETRACE_MIN - 1e-9:
                    st.sr_state = 2
                    log.info("DryX ⚡ SPIKERET 回落 %s · 峰%.3f→%.3f（-%.3f）",
                             st.slug, st.sr_peak, _sr_abs, st.sr_peak - _sr_abs)
                    self._write({"event": "dryx_spikeret_retrace", "ts": round(now, 3),
                                 "slug": st.slug, "peak": round(st.sr_peak, 4),
                                 "abs_diff": round(_sr_abs, 4),
                                 "elapsed_s": round(elapsed, 2)})
            elif st.sr_state == 2:
                _sr_new = None
                if diff > 0 and st.sr_side == "Down":
                    _sr_new = "Up"
                elif diff < 0 and st.sr_side == "Up":
                    _sr_new = "Down"
                if _sr_new is not None:
                    _sr_ask = up_ask if _sr_new == "Up" else dn_ask
                    _sr_in = (_sr_ask is not None
                              and float(_sr_ask) + 1e-9 >= config.DRYX_SPIKERET_ASK_LO
                              and float(_sr_ask) < config.DRYX_SPIKERET_ASK_HI - 1e-9)
                    st.sr_state = -1
                    if not _sr_in:
                        log.info("DryX ⏭ SPIKERET %s · 翻转首拍 %s ask=%s 不在 [%.2f,%.2f) → 放弃",
                                 st.slug, _sr_new,
                                 None if _sr_ask is None else round(float(_sr_ask), 3),
                                 config.DRYX_SPIKERET_ASK_LO,
                                 config.DRYX_SPIKERET_ASK_HI)
                        self._write({"event": "dryx_spikeret_skip", "ts": round(now, 3),
                                     "slug": st.slug, "reason": "ask_out_of_band",
                                     "side": _sr_new,
                                     "ask": (None if _sr_ask is None
                                             else round(float(_sr_ask), 4)),
                                     "elapsed_s": round(elapsed, 2)})
                    else:
                        _sr_price = max(float(_sr_ask), config.MIN_BUY_PRICE)
                        _sr_sh = float(config.DRYX_SPIKERET_SHARES)
                        _sr_prev = st.cost
                        ok_sr = self._taker_buy(st, _sr_new, _sr_price, "dryx_spikeret",
                                                elapsed, apply_mult=False, size=_sr_sh)
                        if ok_sr:
                            st.sr_done = True
                            _sr_filled = (st.up_shares if _sr_new == "Up"
                                          else st.down_shares)
                            _sr_add = st.cost - _sr_prev
                            self._risk.record(_sr_add)
                            log.warning("DryX ✅ SPIKERET %s %s @%.3f x%.2f cost=$%.4f · "
                                        "%.1fs 峰%.3f→翻转",
                                        st.slug, _sr_new, _sr_price, _sr_filled,
                                        _sr_add, elapsed, st.sr_peak)
                            self._write({"event": "dryx_spikeret", "ts": round(now, 3),
                                         "slug": st.slug, "side": _sr_new,
                                         "price": round(_sr_price, 4),
                                         "shares": round(_sr_filled, 2),
                                         "spike_peak": round(st.sr_peak, 4),
                                         "spike_side": st.sr_side,
                                         "elapsed_s": round(elapsed, 2),
                                         "cost": round(_sr_add, 4)})
        # ---------- 2.48d3 RECOVER55：30–240s 内某侧 mid 跌到≤0.20 → 30s 内回升到≥0.55，首次触及那拍按该侧 ask taker 5 份（一场一次） ----------
        if (config.DRYX_RECOVER55_ENABLED and not st.rb_done
                and self.exec is not None and not st.warmup
                and not self._risk.tripped):
            _rb_in_win = (config.DRYX_RECOVER55_START - 1e-9 <= elapsed
                          <= config.DRYX_RECOVER55_END + 1e-9)
            for _rb_side, _rb_mid, _rb_ask, _rb_attr in (
                    ("Up", up_mid, up_ask, "rb_low_up"),
                    ("Down", dn_mid, dn_ask, "rb_low_dn")):
                if _rb_in_win and _rb_mid <= config.DRYX_RECOVER55_LOW + 1e-9:
                    setattr(st, _rb_attr, elapsed)      # 记录（刷新）该侧最低点时刻
                    continue
                _rb_low = getattr(st, _rb_attr)
                if _rb_low is None:
                    continue
                if elapsed - _rb_low > config.DRYX_RECOVER55_WINDOW + 1e-9:
                    continue
                if _rb_mid < config.DRYX_RECOVER55_HIGH - 1e-9:
                    continue
                if (st.rb_last is not None
                        and elapsed - st.rb_last < config.DRYX_RETRY_SECONDS - 1e-9):
                    continue
                _rb_price = max(float(_rb_ask), config.MIN_BUY_PRICE)
                _rb_sh = float(config.DRYX_RECOVER55_SHARES)
                _rb_prev = st.cost
                st.rb_last = elapsed
                ok_rb = self._taker_buy(st, _rb_side, _rb_price, "dryx_recover55",
                                        elapsed, apply_mult=False, size=_rb_sh)
                if ok_rb:
                    st.rb_done = True
                    st.rb_side = _rb_side
                    _rb_filled = (st.up_shares if _rb_side == "Up"
                                  else st.down_shares)
                    _rb_add = st.cost - _rb_prev
                    self._risk.record(_rb_add)
                    log.warning("DryX ✅ RECOVER55 %s %s @%.3f x%.2f cost=$%.4f · "
                                "%.1fs 低点%.1fs(%.2f)→mid%.3f",
                                st.slug, _rb_side, _rb_price, _rb_filled, _rb_add,
                                elapsed, _rb_low, config.DRYX_RECOVER55_LOW,
                                _rb_mid)
                    self._write({"event": "dryx_recover55", "ts": round(now, 3),
                                 "slug": st.slug, "side": _rb_side,
                                 "price": round(_rb_price, 4),
                                 "shares": round(_rb_filled, 2),
                                 "mid": round(_rb_mid, 4),
                                 "low_at_s": round(_rb_low, 2),
                                 "elapsed_s": round(elapsed, 2),
                                 "cost": round(_rb_add, 4)})
                else:
                    log.error("DryX ❌ RECOVER55 未成交 %s · %.0fs 后重试",
                              st.slug, config.DRYX_RETRY_SECONDS)
        # ---------- 2.48d5 FIRSTCROSS：60–90s 首次交叉（开盘温和、EDGECROSS 未激活）→ 新领先方 mid 首次≥0.65 买 ask 5 份，240s 前，一场一次 ----------
        if (config.DRYX_FIRSTCROSS_ENABLED and self.exec is not None
                and not st.fc_done and not st.warmup
                and not self._risk.tripped):
            # 买入前出现二次交叉 → 本场放弃
            if st.crosses >= 2:
                if not st.fc_abort_logged:
                    st.fc_abort_logged = True
                    log.info("DryX ⏭ FIRSTCROSS %s · 二次交叉放弃（%.0fs crosses=%d）",
                             st.slug, elapsed, st.crosses)
                    self._write({"event": "dryx_firstcross_skip", "ts": round(now, 3),
                                 "slug": st.slug, "reason": "second_cross",
                                 "crosses": st.crosses,
                                 "elapsed_s": round(elapsed, 2)})
            elif (st.crosses == 1 and st.last_cross_at is not None
                    and config.DRYX_FIRSTCROSS_LO - 1e-9 <= st.last_cross_at
                    <= config.DRYX_FIRSTCROSS_HI + 1e-9
                    and elapsed <= config.DRYX_FIRSTCROSS_END + 1e-9):
                # 与 EDGECROSS 错位：EDGECROSS 激活时（开盘前3拍|edge|≥阈值）本规则让位，避免同侧抢单
                _fc_ec_quiet = (st.ec_edge_max is None
                                or st.ec_edge_max < config.DRYX_EDGECROSS_MIN_EDGE - 1e-9
                                or self._hour_paused(st, 20, 21))
                _fc_side = "Up" if diff > 0 else ("Down" if diff < 0 else None)
                if _fc_ec_quiet and _fc_side is not None:
                    _fc_mid = up_mid if _fc_side == "Up" else dn_mid
                    _fc_ask = up_ask if _fc_side == "Up" else dn_ask
                    _fc_retry_ok = (st.fc_last is None
                                    or elapsed - st.fc_last >= config.DRYX_RETRY_SECONDS - 1e-9)
                    if (_fc_mid >= config.DRYX_FIRSTCROSS_MID_MIN - 1e-9
                            and _fc_ask is not None and _fc_retry_ok):
                        _fc_price = max(float(_fc_ask), config.MIN_BUY_PRICE)
                        _fc_sh = float(config.DRYX_FIRSTCROSS_SHARES)
                        _fc_prev = st.cost
                        st.fc_last = elapsed
                        ok_fc = self._taker_buy(st, _fc_side, _fc_price, "dryx_firstcross",
                                                elapsed, apply_mult=False, size=_fc_sh)
                        if ok_fc:
                            st.fc_done = True
                            st.fc_side = _fc_side
                            _fc_filled = (st.up_shares if _fc_side == "Up"
                                          else st.down_shares)
                            _fc_add = st.cost - _fc_prev
                            self._risk.record(_fc_add)
                            log.warning("DryX ✅ FIRSTCROSS %s %s @%.3f x%.2f cost=$%.4f · "
                                        "首次交叉@%.1fs mid=%.3f ask=%.3f %.1fs",
                                        st.slug, _fc_side, _fc_price, _fc_filled, _fc_add,
                                        st.last_cross_at, _fc_mid, _fc_price, elapsed)
                            self._write({"event": "dryx_firstcross", "ts": round(now, 3),
                                         "slug": st.slug, "side": _fc_side,
                                         "price": round(_fc_price, 4),
                                         "shares": round(_fc_filled, 2),
                                         "mid": round(_fc_mid, 4),
                                         "cross_at": round(st.last_cross_at, 2),
                                         "elapsed_s": round(elapsed, 2),
                                         "cost": round(_fc_add, 4)})
                        else:
                            log.error("DryX ❌ FIRSTCROSS 未成交 %s · %.0fs 后重试",
                                      st.slug, config.DRYX_RETRY_SECONDS)
        # ---------- 2.48d6 NIGHT2159：仅 21:00–21:59 开盘；60s 后首次 |up-down|≥0.35 → taker 落后方 5 份 ----------
        if (config.DRYX_NIGHT2159_ENABLED and self.exec is not None
                and not st.n2159_done and not st.warmup
                and not self._risk.tripped
                and not self._risk.rule_paused_today("dryx_night2159")
                and self._hour_paused(st, 21, 22)):
            if (elapsed >= config.DRYX_NIGHT2159_START - 1e-9
                    and abs(diff) >= config.DRYX_NIGHT2159_EDGE_MIN - 1e-9
                    and (st.n2159_last is None
                         or elapsed - st.n2159_last >= config.DRYX_RETRY_SECONDS - 1e-9)):
                # 只买落后方（diff>0 则 Down 落后；diff<0 则 Up 落后）
                _n_side = "Down" if diff > 0 else "Up"
                _n_ask = dn_ask if _n_side == "Down" else up_ask
                if _n_ask is not None:
                    _n_price = max(float(_n_ask), config.MIN_BUY_PRICE)
                    _n_sh = float(config.DRYX_NIGHT2159_SHARES)
                    _n_prev = st.cost
                    st.n2159_last = elapsed
                    ok_n = self._taker_buy(st, _n_side, _n_price, "dryx_night2159",
                                           elapsed, apply_mult=False, size=_n_sh)
                    if ok_n:
                        st.n2159_done = True
                        _n_filled = st.up_shares if _n_side == "Up" else st.down_shares
                        _n_add = st.cost - _n_prev
                        self._risk.record(_n_add)
                        log.warning("DryX ✅ NIGHT2159 %s %s @%.3f x%.2f cost=$%.4f · "
                                    "|edge|=%.3f %.1fs（买落后方）",
                                    st.slug, _n_side, _n_price, _n_filled, _n_add,
                                    abs(diff), elapsed)
                        self._write({"event": "dryx_night2159", "ts": round(now, 3),
                                     "slug": st.slug, "side": _n_side,
                                     "price": round(_n_price, 4),
                                     "shares": round(_n_filled, 2),
                                     "edge": round(abs(diff), 4),
                                     "elapsed_s": round(elapsed, 2),
                                     "cost": round(_n_add, 4)})
                    else:
                        log.error("DryX ❌ NIGHT2159 未成交 %s · %.0fs 后重试",
                                  st.slug, config.DRYX_RETRY_SECONDS)
        # ---------- 2.48e QUIET4_REV：开盘 Up 领先、前 60s 零交叉、60–120s 第 4 次交叉 → taker Down 5 份 ----------
        if not st.q4_seen:
            st.q4_seen = True
            st.q4_open_lead = "Up" if up_mid > dn_mid else "Down"
            q4_open = time.gmtime(st.start_ts + 8 * 3600)
            q4_minute = q4_open.tm_hour * 60 + q4_open.tm_min
            for _ws, _we in ((1 * 60, 3 * 60), (13 * 60, 14 * 60),
                             (19 * 60, 20 * 60)):
                if _ws <= q4_minute < _we:
                    st.q4_skip = "beijing_%02d_%02d" % (_ws // 60, _we // 60)
                    break
            if st.q4_skip:
                log.info("DryX ⏭ QUIET4 %s · 本场暂停（%s，开盘北京%02d:%02d）",
                         st.slug, st.q4_skip, q4_open.tm_hour, q4_open.tm_min)
                self._write({"event": "dryx_quiet4_skip", "ts": round(now, 3),
                             "slug": st.slug, "reason": st.q4_skip,
                             "open_hour": q4_open.tm_hour,
                             "open_minute": q4_open.tm_min})
        if (st.q4_quiet is None and not st.q4_skip
                and elapsed >= config.DRYX_QUIET4_QUIET_SECONDS - 1e-9):
            st.q4_quiet = (st.crosses == 0)
            log.info("DryX QUIET4 %s · %.0fs 前交叉 %d 次 → %s",
                     st.slug, elapsed, st.crosses,
                     "静默成立" if st.q4_quiet else "已有交叉，本场不激活")
        q4_fire = (st.q4_prev_crosses is not None
                   and st.q4_prev_crosses < config.DRYX_QUIET4_CROSSES
                   <= st.crosses
                   and st.last_cross_at is not None
                   and st.last_cross_at >= config.DRYX_QUIET4_QUIET_SECONDS - 1e-9)
        st.q4_prev_crosses = st.crosses
        if (config.DRYX_QUIET4_ENABLED and self.exec is not None
                and not st.warmup and not st.q4_done and not st.q4_skip
                and st.q4_quiet is True and st.q4_open_lead == "Up"
                and q4_fire and not self._risk.tripped
                and elapsed <= config.DRYX_QUIET4_WINDOW_END + 1e-9):
            q4_ask = dn_ask
            if (q4_ask is not None
                    and float(q4_ask) <= config.DRYX_QUIET4_MAX_ASK + 1e-9
                    and self._book_ok(dn_book, st, elapsed, "quiet4rev")):
                q4_price = max(float(q4_ask), config.MIN_BUY_PRICE)
                q4_min = self._min_taker_shares(q4_price)
                q4_size = max(q4_min, float(config.DRYX_QUIET4_SHARES))
                prev_cost = st.cost
                ok_q4 = self._taker_buy(st, "Down", q4_price, "dryx_quiet4rev",
                                        elapsed, size=q4_size,
                                        min_shares=q4_min, apply_mult=False)
                add_q4 = st.cost - prev_cost
                if ok_q4:
                    st.q4_done = True
                    q4_filled = st.down_shares
                    self._risk.record(add_q4)
                    log.warning("DryX ✅ QUIET4-REV %s Down @%.3f x%.2f cost=$%.4f · "
                                "%.1fs crosses=%d 开盘lead=%s",
                                st.slug, q4_price, q4_filled, add_q4,
                                elapsed, st.crosses, st.q4_open_lead)
                    self._write({
                        "event": "dryx_quiet4rev", "ts": round(now, 3),
                        "slug": st.slug, "side": "Down",
                        "price": round(q4_price, 4),
                        "shares": round(q4_filled, 2),
                        "crosses": st.crosses,
                        "open_lead": st.q4_open_lead,
                        "elapsed_s": round(elapsed, 2),
                        "cost": round(add_q4, 4),
                    })
                else:
                    log.error("DryX ❌ QUIET4-REV 未成交 %s · %.1fs crosses=%d",
                              st.slug, elapsed, st.crosses)

        # ---------- 2.49 交叉偶数规则 EBRK：edge0≥阈值 + 总交叉≥N且为偶数（偶数次交叉后当前lead回到初始方）
        #           + 当前lead==初始lead，lead方ask突破该侧均线历史高点后连续 HOLD_TICKS 拍不破 → taker $N（每场一次） ----------
        # 突破拍计为第1拍；突破位按突破瞬间均线峰快照锁定；观察期间 lead 易主或 ask 跌回突破位下方则重置。
        ebrk_retry_ok = (st.ebrk_last is None
                         or (elapsed - st.ebrk_last) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_EBRK_ENABLED and self.exec is not None
                and not st.warmup and not st.ebrk_done
                and st.edge0 is not None and st.edge0 >= config.DRYX_EBRK_EDGE_MIN
                and st.crosses >= config.DRYX_EBRK_CROSSES
                and st.crosses % 2 == 0
                and st.init_lead_side is not None
                and not self._risk.tripped):
            eb_lead = ("Up" if diff > 0 else ("Down" if diff < 0 else None))
            eb_ask = (up_ask if eb_lead == "Up"
                      else (dn_ask if eb_lead == "Down" else None))
            # 观察态维护：lead 易主 / ask 跌回突破位下方 → 重置
            if st.ebrk_level is not None:
                if (eb_lead != st.ebrk_side or eb_ask is None
                        or eb_ask < st.ebrk_level):
                    st.ebrk_level = None
                    st.ebrk_count = 0
                else:
                    st.ebrk_count += 1
            # 无观察态 → 检测新突破（仅初始 lead 方向）
            if (st.ebrk_level is None and eb_lead == st.init_lead_side
                    and eb_ask is not None):
                eb_peak = (st.ma_peak_up if eb_lead == "Up" else st.ma_peak_dn)
                if eb_ask > eb_peak:
                    st.ebrk_side = eb_lead
                    st.ebrk_level = eb_peak
                    st.ebrk_count = 1
            # 触发：连续不破拍数达标 → taker
            if (st.ebrk_level is not None
                    and st.ebrk_count >= config.DRYX_EBRK_HOLD_TICKS
                    and ebrk_retry_ok):
                eb_name = st.ebrk_side
                eb_book = (up_book if eb_name == "Up" else dn_book)
                eb_fire_ask = (up_ask if eb_name == "Up" else dn_ask)
                if (eb_fire_ask is not None
                        and float(eb_fire_ask) <= config.DRYX_EBRK_MAX_ASK + 1e-9
                        and self._book_ok(eb_book, st, elapsed, "ebrk")):
                    eb_price = max(float(eb_fire_ask), config.MIN_BUY_PRICE)
                    eb_min = self._min_taker_shares(eb_price)
                    eb_size = max(eb_min, 5.0)
                    eb_level_used = st.ebrk_level
                    prev_cost = st.cost
                    st.ebrk_last = elapsed
                    ok_eb = self._taker_buy(st, eb_name, eb_price, "dryx_ebrk",
                                            elapsed, size=eb_size, min_shares=eb_min)
                    add_eb = st.cost - prev_cost
                    if ok_eb:
                        st.ebrk_done = True
                        st.ebrk_level = None
                        st.ebrk_count = 0
                        self._risk.record(add_eb)
                        log.warning(
                            "DryX ✅ EBRK %s %s @%.3f x%.2f cost=$%.4f · "
                            "edge0=%.3f 交叉%d次 ask%.3f 破均线峰%.3f 后%d拍不破",
                            st.slug, eb_name, eb_price, eb_size, add_eb,
                            st.edge0, st.crosses, eb_fire_ask,
                            eb_level_used, config.DRYX_EBRK_HOLD_TICKS)
                        self._write({
                            "event": "dryx_ebrk", "ts": round(now, 3),
                            "slug": st.slug, "side": eb_name,
                            "price": round(eb_price, 4),
                            "shares": round(eb_size, 2),
                            "edge0": round(st.edge0, 4),
                            "crosses": st.crosses,
                            "brk_level": round(eb_level_used, 4),
                            "hold_ticks": config.DRYX_EBRK_HOLD_TICKS,
                            "elapsed_s": round(elapsed, 2),
                            "cost": round(add_eb, 4),
                        })
                    else:
                        log.error("DryX ❌ EBRK 未成交 %s · %.0fs 后重试",
                                  st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 2.50 奇交叉规则 OBRK：总交叉≥N且为奇数（奇数次交叉后当前lead为初始落后方）
        #           + 当前lead==初始落后方，lead方ask突破全市场均线高水位后连续 HOLD_TICKS 拍不破 → taker $N（每场一次） ----------
        # 1次交叉不算（提高精准率）：武装点为≥N的奇数（3/5/7…）；未成交则下一奇数交叉点重新武装；突破拍计为第1拍。
        # 破峰基线 = max(两侧均线峰)（1796016000 修正）：落后方自身均线峰常远低于强侧
        # （该场 Up 0.338 vs EBRK 立下的 Down 0.744），按自身峰武装形同虚设；均线峰只增不减，
        # max() 即“EBRK/强侧立下的水位 + 其后创新高”的棘轮，EBRK 未触发场次退化为全市场高水位。
        obrk_retry_ok = (st.obrk_last is None
                         or (elapsed - st.obrk_last) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_OBRK_ENABLED and self.exec is not None
                and not st.warmup and not st.obrk_done
                and st.crosses >= config.DRYX_OBRK_CROSSES
                and st.crosses % 2 == 1
                and st.init_behind_side is not None
                and not self._risk.tripped):
            ob_lead = ("Up" if diff > 0 else ("Down" if diff < 0 else None))
            ob_ask = (up_ask if ob_lead == "Up"
                      else (dn_ask if ob_lead == "Down" else None))
            # 观察态维护：lead 易主 / ask 跌回突破位下方 → 重置
            if st.obrk_level is not None:
                if (ob_lead != st.obrk_side or ob_ask is None
                        or ob_ask < st.obrk_level):
                    st.obrk_level = None
                    st.obrk_count = 0
                else:
                    st.obrk_count += 1
            # 无观察态 → 检测新突破（仅初始落后方成为 lead 时）
            if (st.obrk_level is None and ob_lead == st.init_behind_side
                    and ob_ask is not None):
                ob_peak = max(st.ma_peak_up, st.ma_peak_dn)
                # v62_36：须高出均线峰 Δ 才算破峰；level 直接取 ob_peak+Δ，
                # 使“站稳/跌破”判定天然沿同一门槛，杜绝“半分钱突破”后回踩又计数
                ob_need = ob_peak + config.DRYX_OBRK_MIN_BREACH
                if ob_ask > ob_need + 1e-9:
                    st.obrk_side = ob_lead
                    st.obrk_level = ob_need
                    st.obrk_count = 1
            # 触发：连续不破拍数达标 → taker
            if (st.obrk_level is not None
                    and st.obrk_count >= config.DRYX_OBRK_HOLD_TICKS
                    and obrk_retry_ok):
                ob_name = st.obrk_side
                ob_book = (up_book if ob_name == "Up" else dn_book)
                ob_fire_ask = (up_ask if ob_name == "Up" else dn_ask)
                if (ob_fire_ask is not None
                        and float(ob_fire_ask) <= config.DRYX_OBRK_MAX_ASK + 1e-9
                        and self._book_ok(ob_book, st, elapsed, "obrk")):
                    ob_price = max(float(ob_fire_ask), config.MIN_BUY_PRICE)
                    ob_min = self._min_taker_shares(ob_price)
                    ob_size = max(ob_min, 5.0)
                    ob_level_used = st.obrk_level
                    prev_cost = st.cost
                    st.obrk_last = elapsed
                    ok_ob = self._taker_buy(st, ob_name, ob_price, "dryx_obrk",
                                            elapsed, size=ob_size, min_shares=ob_min)
                    add_ob = st.cost - prev_cost
                    if ok_ob:
                        st.obrk_done = True
                        st.obrk_level = None
                        st.obrk_count = 0
                        self._risk.record(add_ob)
                        log.warning(
                            "DryX ✅ OBRK %s %s @%.3f x%.2f cost=$%.4f · "
                            "交叉%d次 ask%.3f 破均线峰%.3f 后%d拍不破",
                            st.slug, ob_name, ob_price, ob_size, add_ob,
                            st.crosses, ob_fire_ask, ob_level_used,
                            config.DRYX_OBRK_HOLD_TICKS)
                        self._write({
                            "event": "dryx_obrk", "ts": round(now, 3),
                            "slug": st.slug, "side": ob_name,
                            "price": round(ob_price, 4),
                            "shares": round(ob_size, 2),
                            "crosses": st.crosses,
                            "brk_level": round(ob_level_used, 4),
                            "hold_ticks": config.DRYX_OBRK_HOLD_TICKS,
                            "elapsed_s": round(elapsed, 2),
                            "cost": round(add_ob, 4),
                        })
                    else:
                        log.error("DryX ❌ OBRK 未成交 %s · %.0fs 后重试",
                                  st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 2.51 晚段15交叉规则 LATE15：230s 时交叉≥15 且最高均线峰≤0.65 → 其后新 lead
        #            ask 连续 N 拍高于该快照峰 → taker 5 份（该方向已持仓则不触发，一局一次，豁免 240s 末段禁开仓） ----------
        if (config.DRYX_LATE15_ENABLED and self.exec is not None
                and not st.warmup and not st.l15_checked
                and elapsed >= config.DRYX_LATE15_ARM_SECONDS):
            st.l15_checked = True
            l15_peak = max(st.ma_peak_up, st.ma_peak_dn)
            if (st.crosses >= config.DRYX_LATE15_CROSSES
                    and l15_peak <= config.DRYX_LATE15_PEAK_MAX + 1e-9):
                st.l15_armed = True
                st.l15_arm_at = elapsed
                st.l15_level = l15_peak
                log.info("DryX LATE15 武装 %s · %.0fs 交叉%d次 最高均线峰%.3f 低于%.2f",
                         st.slug, elapsed, st.crosses, l15_peak,
                         config.DRYX_LATE15_PEAK_MAX)
                self._write({
                    "event": "dryx_late15_arm", "ts": round(now, 3),
                    "slug": st.slug, "crosses": st.crosses,
                    "peak": round(l15_peak, 4),
                    "elapsed_s": round(elapsed, 2),
                })
        l15_retry_ok = (st.l15_last is None
                        or (elapsed - st.l15_last) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_LATE15_ENABLED and self.exec is not None
                and not st.warmup and st.l15_armed and not st.l15_done
                and st.l15_level is not None and l15_retry_ok
                and st.last_cross_at is not None
                and st.l15_arm_at is not None
                and st.last_cross_at > st.l15_arm_at + 1e-9
                and not self._risk.tripped):
            l15_name = "Up" if diff > 0 else ("Down" if diff < 0 else None)
            l15_ask = (up_ask if l15_name == "Up"
                       else (dn_ask if l15_name == "Down" else None))
            if l15_name != st.l15_side:
                st.l15_side = l15_name
                st.l15_count = 0
            if l15_name is not None and l15_ask is not None:
                if float(l15_ask) >= float(st.l15_level) + 1e-9:
                    st.l15_count += 1
                else:
                    st.l15_count = 0
                l15_held = st.up_shares if l15_name == "Up" else st.down_shares
                l15_book = up_book if l15_name == "Up" else dn_book
                if (st.l15_count >= config.DRYX_LATE15_HOLD_TICKS
                        and l15_held <= 1e-9
                        and float(l15_ask) <= config.DRYX_LATE15_MAX_ASK + 1e-9
                        and self._book_ok(l15_book, st, elapsed, "late15")):
                    l15_price = max(float(l15_ask), config.MIN_BUY_PRICE)
                    l15_min = self._min_taker_shares(l15_price)
                    l15_size = max(l15_min, float(config.DRYX_LATE15_SHARES))
                    prev_cost = st.cost
                    st.l15_last = elapsed
                    ok_l15 = self._taker_buy(st, l15_name, l15_price, "dryx_late15",
                                             elapsed, size=l15_size, min_shares=l15_min)
                    add_l15 = st.cost - prev_cost
                    if ok_l15:
                        st.l15_done = True
                        self._risk.record(add_l15)
                        log.warning("DryX ✅ LATE15 %s %s @%.3f x%.2f cost=$%.4f · "
                                    "交叉%d次 旧均线峰%.3f 连续%d拍不破 (%.1fs)",
                                    st.slug, l15_name, l15_price, l15_size, add_l15,
                                    st.crosses, st.l15_level,
                                    config.DRYX_LATE15_HOLD_TICKS, elapsed)
                        self._write({
                            "event": "dryx_late15", "ts": round(now, 3),
                            "slug": st.slug, "side": l15_name,
                            "price": round(l15_price, 4),
                            "shares": round(l15_size, 2),
                            "crosses": st.crosses,
                            "peak": round(float(st.l15_level), 4),
                            "hold_ticks": config.DRYX_LATE15_HOLD_TICKS,
                            "elapsed_s": round(elapsed, 2),
                            "cost": round(add_l15, 4),
                        })
                    else:
                        log.error("DryX ❌ LATE15 未成交 %s · %.0fs 后重试",
                                  st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 2.52 稳定单边晚段反转 STABLE：15s 时的落后方，若 [15s,150s) 期间始终没有新交叉，
        #            则 240s 后一旦出现新交叉（原落后方翻成 lead）立刻 taker 5 份（每场一次，豁免末段禁开仓） ----------
        if (config.DRYX_STABLE_ENABLED and not st.warmup):
            # 1) 快照：首个 elapsed ≥ 15s 的拍记录当前落后方与交叉计数
            if st.stab_crosses is None and elapsed >= config.DRYX_STABLE_SECONDS:
                if diff != 0:
                    st.stab_crosses = st.crosses
                    st.stab_lag_side = "Down" if diff > 0 else "Up"
                    st.stab_valid = True
                    log.info("DryX STABLE 快照 %s · %.1fs 交叉%d次 lead=%s 落后方=%s",
                             st.slug, elapsed, st.crosses,
                             "Up" if diff > 0 else "Down", st.stab_lag_side)
                    self._write({
                        "event": "dryx_stable_snap", "ts": round(now, 3),
                        "slug": st.slug, "lag_side": st.stab_lag_side,
                        "crosses": st.crosses,
                        "elapsed_s": round(elapsed, 2),
                    })
            # 2) 窗口内一旦出现新交叉 → 本场作废
            if (st.stab_valid and st.stab_crosses is not None
                    and elapsed < config.DRYX_STABLE_LOCK_SECONDS
                    and st.crosses != st.stab_crosses):
                st.stab_valid = False
                log.info("DryX STABLE 作废 %s · %.1fs 窗口内出现新交叉（%d→%d）",
                         st.slug, elapsed, st.stab_crosses, st.crosses)
                self._write({
                    "event": "dryx_stable_abort", "ts": round(now, 3),
                    "slug": st.slug, "crosses": st.crosses,
                    "snap_crosses": st.stab_crosses,
                    "elapsed_s": round(elapsed, 2),
                })
            # 3) 触发：240s 后首次出现新交叉 → taker 原落后方
            stable_retry_ok = (st.stab_last is None
                               or (elapsed - st.stab_last) >= config.DRYX_RETRY_SECONDS)
            if (st.stab_valid and not st.stab_done and stable_retry_ok
                    and st.stab_lag_side is not None
                    and elapsed >= config.DRYX_STABLE_LOCK_SECONDS
                    and (st.crosses > (st.stab_crosses or 0)
                         or (st.last_cross_at is not None
                             and st.last_cross_at >= config.DRYX_STABLE_LOCK_SECONDS))
                    and not self._risk.tripped
                    and not self._taker_cutoff_blocked(st, "dryx_stable", elapsed)):
                st_name = st.stab_lag_side
                st_ask = up_ask if st_name == "Up" else dn_ask
                st_book = up_book if st_name == "Up" else dn_book
                # 同拍撞车：该侧刚被 BREAK05/LEADDROP 等买入 → 本规则让路，不重复下单
                if self._side_recently_bought(st, st_name, elapsed):
                    st.stab_done = True
                    log.info("DryX ⏸ STABLE 让路 %s · %s 刚由其他规则买入（%.1fs 前），不重复下单",
                             st.slug, st_name,
                             elapsed - (st.side_buy_at.get(st_name) or elapsed))
                    self._write({
                        "event": "dryx_filtered", "ts": round(now, 3),
                        "slug": st.slug, "tag": "stable_same_tick", "side": st_name,
                        "elapsed_s": round(elapsed, 2),
                    })
                # 只有原落后方真的翻成 lead 才买（防止 last_cross 判定误放行）
                elif (st_ask is not None and (diff > 0 if st_name == "Up" else diff < 0)
                        and float(st_ask) <= config.DRYX_STABLE_MAX_ASK + 1e-9
                        and self._book_ok(st_book, st, elapsed, "stable")):
                    st_price = max(float(st_ask), config.MIN_BUY_PRICE)
                    st_min = self._min_taker_shares(st_price)
                    st_size = max(st_min, float(config.DRYX_STABLE_SHARES))
                    prev_cost = st.cost
                    st.stab_last = elapsed
                    ok_st = self._taker_buy(st, st_name, st_price, "dryx_stable",
                                            elapsed, size=st_size, min_shares=st_min)
                    add_st = st.cost - prev_cost
                    if ok_st:
                        st.stab_done = True
                        self._risk.record(add_st)
                        log.warning("DryX ✅ STABLE %s %s @%.3f x%.2f cost=$%.4f · "
                                    "%.0fs 起单边无交叉，%.1fs 反转 taker 原落后方（ask%.3f）",
                                    st.slug, st_name, st_price, st_size, add_st,
                                    config.DRYX_STABLE_SECONDS, elapsed, st_ask)
                        self._write({
                            "event": "dryx_stable", "ts": round(now, 3),
                            "slug": st.slug, "side": st_name,
                            "price": round(st_price, 4), "shares": round(st_size, 2),
                            "ask": round(float(st_ask), 4),
                            "crosses": st.crosses, "snap_crosses": st.stab_crosses,
                            "elapsed_s": round(elapsed, 2),
                            "cost": round(add_st, 4),
                        })
                    else:
                        log.error("DryX ❌ STABLE 未成交 %s · %.0fs 后重试",
                                  st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 2.53 lead 崩跌 LEADDROP：某一侧在最近 N 秒内从滚动高点回落 ≥ 阈值 → taker 反向 5 份 ----------
        # 典型场景：lead 在十几秒内从 0.90 砸到 0.30，反向瞬间变成强势方；每场一次，失败 2s 重试。
        if (config.DRYX_LEADDROP_ENABLED and not st.warmup):
            _ld_from = elapsed - config.DRYX_LEADDROP_WINDOW
            st.ld_hist = [p for p in st.ld_hist if p[0] >= _ld_from]
            st.ld_hist.append((elapsed, up_mid, dn_mid))
            ld_retry_ok = (st.ld_last is None
                           or (elapsed - st.ld_last) >= config.DRYX_RETRY_SECONDS)
            if (not st.ld_done and ld_retry_ok
                    and not self._risk.tripped and st.ld_hist):
                ld_peak_up = max(p[1] for p in st.ld_hist)
                ld_peak_dn = max(p[2] for p in st.ld_hist)
                ld_drop_up = ld_peak_up - up_mid
                ld_drop_dn = ld_peak_dn - dn_mid
                ld_name = None
                ld_peak_used = None
                ld_drop_used = None
                if (up_mid > dn_mid and ld_peak_dn >= config.DRYX_LEADDROP_MIN_PEAK - 1e-9
                        and ld_drop_dn >= config.DRYX_LEADDROP_DELTA - 1e-9):
                    ld_name, ld_peak_used, ld_drop_used = "Up", ld_peak_dn, ld_drop_dn
                elif (dn_mid > up_mid and ld_peak_up >= config.DRYX_LEADDROP_MIN_PEAK - 1e-9
                        and ld_drop_up >= config.DRYX_LEADDROP_DELTA - 1e-9):
                    ld_name, ld_peak_used, ld_drop_used = "Down", ld_peak_up, ld_drop_up
                if ld_name is not None:
                    # 追势：触发瞬间直接 taker 反向侧（ask 上限防追高），吃到反转的即时动量
                    ld_ask = up_ask if ld_name == "Up" else dn_ask
                    ld_book = up_book if ld_name == "Up" else dn_book
                    # 同拍撞车：该侧刚被首交叉规则买入 → 本规则让路，不重复反向
                    if self._side_recently_bought(st, ld_name, elapsed):
                        st.ld_done = True
                        log.info("DryX ⏸ LEADDROP 让路 %s · %s 同拍已由其他规则买入，不重复反向",
                                 st.slug, ld_name)
                        self._write({
                            "event": "dryx_filtered", "ts": round(now, 3),
                            "slug": st.slug, "tag": "leaddrop_same_tick", "side": ld_name,
                            "elapsed_s": round(elapsed, 2),
                        })
                    elif (ld_ask is not None
                            and float(ld_ask) <= config.DRYX_LEADDROP_MAX_ASK + 1e-9
                            and self._book_ok(ld_book, st, elapsed, "leaddrop")):
                        ld_price = max(float(ld_ask), config.MIN_BUY_PRICE)
                        ld_min = self._min_taker_shares(ld_price)
                        ld_size = max(ld_min, float(config.DRYX_LEADDROP_SHARES))
                        prev_cost = st.cost
                        st.ld_last = elapsed
                        ok_ld = self._taker_buy(st, ld_name, ld_price, "dryx_leaddrop",
                                                elapsed, size=ld_size, min_shares=ld_min)
                        add_ld = st.cost - prev_cost
                        if ok_ld:
                            st.ld_done = True
                            self._risk.record(add_ld)
                            log.warning("DryX ✅ LEADDROP %s %s @%.3f x%.2f cost=$%.4f · "
                                        "对侧 %.0fs 内自 %.3f 回落 %.3f，反向 taker",
                                        st.slug, ld_name, ld_price, ld_size, add_ld,
                                        config.DRYX_LEADDROP_WINDOW,
                                        ld_peak_used, ld_drop_used)
                            self._write({
                                "event": "dryx_leaddrop", "ts": round(now, 3),
                                "slug": st.slug, "side": ld_name,
                                "price": round(ld_price, 4), "shares": round(ld_size, 2),
                                "ask": round(float(ld_ask), 4),
                                "drop_peak": round(float(ld_peak_used), 4),
                                "drop": round(float(ld_drop_used), 4),
                                "window_s": config.DRYX_LEADDROP_WINDOW,
                                "elapsed_s": round(elapsed, 2),
                                "cost": round(add_ld, 4),
                            })
                        else:
                            log.error("DryX ❌ LEADDROP 未成交 %s · %.0fs 后重试",
                                      st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 2.53b G-SHORT：倒V冲高失败反手做空 ----------
        # 某侧 mid 在滚动 20s 窗口内峰值 ∈ [0.70, 0.90]，当前 mid 相对峰值回落 >= 0.10 且 <= 0.65，
        # 确认倒V形态 → 反向 taker 买入。连输 3 场暂停 1 小时。
        if (config.DRYX_GSHORT_ENABLED and not st.warmup
                and elapsed <= config.DRYX_GSHORT_MAX_SECONDS
                and self._risk.gshort_paused() is False
                and time.gmtime(st.start_ts + 8 * 3600).tm_hour not in config.DRYX_GSHORT_EXCLUDE_HOURS):
            _gs_from = elapsed - config.DRYX_GSHORT_DROP_SECONDS
            st.gs_hist = [p for p in st.gs_hist if p[0] >= _gs_from]
            st.gs_hist.append((elapsed, up_mid, dn_mid))
            gs_retry_ok = (st.gs_last is None
                           or (elapsed - st.gs_last) >= config.DRYX_RETRY_SECONDS)
            if (not st.gs_done and gs_retry_ok
                    and not self._risk.tripped and st.gs_hist):
                gs_peak_up = max(p[1] for p in st.gs_hist)
                gs_peak_dn = max(p[2] for p in st.gs_hist)
                gs_drop_up = gs_peak_up - up_mid
                gs_drop_dn = gs_peak_dn - dn_mid
                gs_name = None
                gs_peak_used = None
                gs_drop_used = None
                # Up 侧倒V：峰值达标、回落达标、当前 mid <= KEEP_MIN
                if (config.DRYX_GSHORT_PEAK_MIN <= gs_peak_up <= config.DRYX_GSHORT_PEAK_MAX
                        and gs_drop_up >= config.DRYX_GSHORT_DROP - 1e-9
                        and up_mid <= config.DRYX_GSHORT_KEEP_MIN):
                    gs_name, gs_peak_used, gs_drop_used = "Up", gs_peak_up, gs_drop_up
                elif (config.DRYX_GSHORT_PEAK_MIN <= gs_peak_dn <= config.DRYX_GSHORT_PEAK_MAX
                        and gs_drop_dn >= config.DRYX_GSHORT_DROP - 1e-9
                        and dn_mid <= config.DRYX_GSHORT_KEEP_MIN):
                    gs_name, gs_peak_used, gs_drop_used = "Down", gs_peak_dn, gs_drop_dn
                if gs_name is not None:
                    # 反向买入（counter）：Up 倒V → 买 Down
                    buy_side = "Down" if gs_name == "Up" else "Up"
                    buy_ask = dn_ask if buy_side == "Down" else up_ask
                    buy_book = dn_book if buy_side == "Down" else up_book
                    # 同拍撞车：该侧刚被其他规则买入 → 让路
                    if self._side_recently_bought(st, buy_side, elapsed):
                        st.gs_done = True
                        log.info("DryX ⏸ G-SHORT 让路 %s · %s 同拍已由其他规则买入",
                                 st.slug, buy_side)
                        self._write({
                            "event": "dryx_filtered", "ts": round(now, 3),
                            "slug": st.slug, "tag": "gshort_same_tick", "side": buy_side,
                            "elapsed_s": round(elapsed, 2),
                        })
                    elif (buy_ask is not None
                            and float(buy_ask) >= config.DRYX_GSHORT_MIN_PRICE - 1e-9
                            and self._book_ok(buy_book, st, elapsed, "gshort")):
                        gs_price = max(float(buy_ask), config.MIN_BUY_PRICE)
                        gs_min = self._min_taker_shares(gs_price)
                        gs_size = max(gs_min, float(config.DRYX_GSHORT_SHARES))
                        prev_cost = st.cost
                        st.gs_last = elapsed
                        ok_gs = self._taker_buy(st, buy_side, gs_price, "dryx_g_short",
                                                elapsed, size=gs_size, min_shares=gs_min)
                        add_gs = st.cost - prev_cost
                        if ok_gs:
                            st.gs_done = True
                            self._risk.record(add_gs)
                            log.warning("DryX ✅ G-SHORT %s %s @%.3f x%.2f cost=$%.4f · "
                                        "%s 侧倒V：峰值 %.3f 回落 %.3f，当前 mid %.3f，反向 taker",
                                        st.slug, buy_side, gs_price, gs_size, add_gs,
                                        gs_name, gs_peak_used, gs_drop_used,
                                        up_mid if gs_name == "Up" else dn_mid)
                            self._write({
                                "event": "dryx_g_short_trigger", "ts": round(now, 3),
                                "slug": st.slug, "fwd_side": gs_name,
                                "fwd_ask": round(float(dn_ask if gs_name == "Up" else up_ask), 4),
                                "peak": round(float(gs_peak_used), 4),
                                "drop": round(float(gs_drop_used), 4),
                                "elapsed_s": round(elapsed, 2),
                                "buy_side": buy_side,
                                "buy_price": round(gs_price, 4),
                                "shares": round(gs_size, 2),
                                "cost": round(add_gs, 4),
                            })
                        else:
                            log.error("DryX ❌ G-SHORT 未成交 %s · %.0fs 后重试",
                                      st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 2.5 末段补单：无建仓/无挂单 + 到 277s + 领先方 ask<0.95 → taker $1 ----------
        no_position = st.up_shares <= 0 and st.down_shares <= 0
        no_open_order = not any((st.dryx_maker_id, st.zero_cross_id,
                                 st.mc9_hedge_id, st.zch_id,
                                 st.lead_hedge_id, st.mab_hedge_id,
                                 st.gap_hedge_id, st.dipbuy_id))
        if (config.DRYX_LATE_TAKE_ENABLED and not st.late_take_done
                and no_position and no_open_order
                and elapsed >= config.DRYX_LATE_TAKE_SECONDS
                and not self._risk.tripped and not st.warmup):
            late_side = "up" if diff > 0 else ("down" if diff < 0 else None)
            late_ask = (up_ask if late_side == "up"
                        else (dn_ask if late_side == "down" else None))
            late_book = up_book if late_side == "up" else dn_book
            late_retry_ok = (st.late_take_last is None
                             or (elapsed - st.late_take_last) >= config.DRYX_RETRY_SECONDS)
            if (late_side is not None and late_ask is not None
                    and late_ask < config.DRYX_LATE_TAKE_MAX_ASK
                    and late_retry_ok
                    and self._book_ok(late_book, st, elapsed, "late_take")):
                st.late_take_last = elapsed
                side_name = "Up" if late_side == "up" else "Down"
                price_t = max(float(late_ask), config.MIN_BUY_PRICE)
                min_t = self._min_taker_shares(price_t)
                size_t = max(min_t, 5.0)
                prev_cost = st.cost
                ok_t = self._taker_buy(st, side_name, price_t, "dryx_late_take",
                                       elapsed, size=size_t, min_shares=min_t)
                actual_t = st.cost - prev_cost
                if ok_t:
                    st.late_take_done = True
                    self._risk.record(actual_t)
                    log.warning("DryX ✅ LATE TAKER %s %s @%.3f x%.2f cost=$%.4f "
                                "· 末段 %.1fs 无建仓 · 领先ask %.3f < %.2f",
                                st.slug, side_name, price_t, size_t, actual_t,
                                elapsed, late_ask, config.DRYX_LATE_TAKE_MAX_ASK)
                    self._write({
                        "event": "dryx_late_take", "ts": round(now, 3),
                        "slug": st.slug, "side": side_name,
                        "price": round(price_t, 4), "shares": round(size_t, 2),
                        "ask": round(late_ask, 4), "elapsed_s": round(elapsed, 2),
                        "cost": round(actual_t, 4),
                    })
                else:
                    log.error("DryX ❌ LATE TAKER 未成交 %s · %.0fs 后重试",
                              st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 2.99a 0 交叉末段追击 ZC-LATE（R2 灰度）----------
        # 回测口径：210-270s 内、此前 0 交叉、领先幅度 up-down ≥ 0.60、lead ask ≤ 0.90 → taker 领先方 5 份
        # 去重：每场仅一次；lead 侧已有持仓不追；本场已有其它晚段规则成交则让路。
        if (config.DRYX_ZC_LATE_ENABLED and not st.warmup and not self._risk.tripped
                and not st.zc_late_done and elapsed >= config.DRYX_ZC_LATE_START):
            late_dup = (st.late_take_done or st.late98_done or st.late98_2_done
                        or st.stab_done or st.many_cross_done or st.ld_done)
            if late_dup:
                st.zc_late_done = True   # 本场其它晚段规则已押注，ZC-LATE 让路
            elif elapsed <= config.DRYX_ZC_LATE_END and st.crosses == 0:
                zc_side = "Up" if diff > 0 else ("Down" if diff < 0 else None)
                zc_ask = (up_ask if zc_side == "Up"
                          else (dn_ask if zc_side == "Down" else None))
                zc_book = up_book if zc_side == "Up" else dn_book
                zc_held = ((st.up_shares if zc_side == "Up" else st.down_shares)
                           if zc_side else 0.0)
                zc_retry_ok = (st.zc_late_last is None
                               or (elapsed - st.zc_late_last) >= config.DRYX_RETRY_SECONDS)
                cond = (zc_side is not None and zc_retry_ok
                        and abs(diff) >= config.DRYX_ZC_LATE_MIN_DIFF - 1e-9
                        and zc_ask is not None
                        and float(zc_ask) <= config.DRYX_ZC_LATE_MAX_ASK + 1e-9)
                if cond and zc_held > 1e-9:
                    st.zc_late_done = True   # lead 侧已有持仓，不重复押注
                    log.info("DryX ⏸ ZC-LATE 去重 %s @%.1fs · %s 已有持仓 %.2f 份",
                             st.slug, elapsed, zc_side, zc_held)
                    self._write({
                        "event": "dryx_filtered", "ts": round(time.time(), 3),
                        "slug": st.slug, "tag": "zc_hold", "side": zc_side,
                        "elapsed_s": round(elapsed, 2), "held": round(zc_held, 2),
                    })
                elif cond and self._book_ok(zc_book, st, elapsed, "zc_late"):
                    zc_price = max(float(zc_ask), config.MIN_BUY_PRICE)
                    zc_min = self._min_taker_shares(zc_price)
                    zc_size = max(zc_min, float(config.DRYX_ZC_LATE_SHARES))
                    st.zc_late_last = elapsed
                    prev_cost = st.cost
                    ok_zc = self._taker_buy(st, zc_side, zc_price, "dryx_zc_late",
                                            elapsed, size=zc_size, min_shares=zc_min)
                    actual_zc = st.cost - prev_cost
                    if ok_zc:
                        st.zc_late_done = True
                        self._risk.record(actual_zc)
                        log.warning("DryX ✅ ZC-LATE %s %s @%.3f x%.2f cost=$%.4f "
                                    "· %.1fs 0交叉 幅度%.2f lead ask %.3f ≤ %.2f",
                                    st.slug, zc_side, zc_price, zc_size, actual_zc,
                                    elapsed, abs(diff), float(zc_ask),
                                    config.DRYX_ZC_LATE_MAX_ASK)
                        self._write({
                            "event": "dryx_zc_late", "ts": round(now, 3),
                            "slug": st.slug, "side": zc_side,
                            "price": round(zc_price, 4), "shares": round(zc_size, 2),
                            "ask": round(float(zc_ask), 4), "diff": round(diff, 4),
                            "crosses": st.crosses, "elapsed_s": round(elapsed, 2),
                            "cost": round(actual_zc, 4),
                        })
                    else:
                        log.error("DryX ❌ ZC-LATE 未成交 %s @%.1fs · %.0fs 后重试",
                                  st.slug, elapsed, config.DRYX_RETRY_SECONDS)

        # ---------- 2.99a 末段 LATE290：290s 起领先方 ask 落在 0.75–0.95 → taker 5 份（一场一次，持有到结算） ----------
        # 尾段尚未完全定价的信号；豁免末段禁开仓/同侧禁加仓/10s 去重（配置可关），优先于晚段弱规则。
        l290_retry_ok = (st.l290_last is None
                         or (elapsed - st.l290_last) >= config.DRYX_RETRY_SECONDS)
        if (config.DRYX_LATE290_ENABLED and self.exec is not None
                and not st.warmup and not st.l290_done and l290_retry_ok
                and elapsed >= config.DRYX_LATE290_SECONDS - 1e-9
                and elapsed <= config.DRYX_LATE290_END + 1e-9
                and not self._risk.tripped):
            l290_side = "Up" if up_mid > dn_mid else "Down"
            l290_ask = up_ask if l290_side == "Up" else dn_ask
            l290_book = up_book if l290_side == "Up" else dn_book
            if (l290_ask is not None
                    and config.DRYX_LATE290_MIN_ASK - 1e-9 <= float(l290_ask)
                    <= config.DRYX_LATE290_MAX_ASK + 1e-9
                    and self._book_ok(l290_book, st, elapsed, "late290")):
                l290_price = max(float(l290_ask), config.MIN_BUY_PRICE)
                l290_min = self._min_taker_shares(l290_price)
                l290_size = max(l290_min, float(config.DRYX_LATE290_SHARES))
                st.l290_last = elapsed
                prev_cost = st.cost
                ok_l290 = self._taker_buy(st, l290_side, l290_price, "dryx_late290",
                                          elapsed, size=l290_size,
                                          min_shares=l290_min, apply_mult=False)
                add_l290 = st.cost - prev_cost
                if ok_l290:
                    st.l290_done = True
                    l290_filled = (st.up_shares if l290_side == "Up"
                                   else st.down_shares)
                    self._risk.record(add_l290)
                    log.warning("DryX ✅ LATE290 TAKER %s %s @%.3f x%.2f cost=$%.4f · "
                                "%.1fs lead_ask=%.3f",
                                st.slug, l290_side, l290_price, l290_filled,
                                add_l290, elapsed, float(l290_ask))
                    self._write({
                        "event": "dryx_late290", "ts": round(now, 3),
                        "slug": st.slug, "side": l290_side,
                        "price": round(l290_price, 4),
                        "shares": round(l290_filled, 2),
                        "lead_ask": round(float(l290_ask), 4),
                        "elapsed_s": round(elapsed, 2),
                        "cost": round(add_l290, 4),
                    })
                else:
                    log.error("DryX ❌ LATE290 未成交 %s · %.0fs 后重试",
                              st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 2.99b 末段追击 LATE98：270s 与 285s 各一次，谁 lead 就 taker 5 份 ----------
        # 两段独立计数（不再要求 lead 侧 0 份）；ask 上限 DRYX_LATE98_MAX_ASK 仍生效，超过则不买。
        if (config.DRYX_LATE98_ENABLED and not st.warmup and not self._risk.tripped
                and not self._hour_paused(st, 0, 1)):   # 北京 00 点开盘回测 -17.9，整场跳过
            # 维护 mid 采样：每秒最多一条（稳定/尖峰过滤均按"秒"计，避免 tick 速率干扰）
            _l98_win = max(10.0, float(getattr(
                config, "DRYX_LATE98_MIN_STABLE_SECONDS", 15.0)) + 8.0)
            st.l98_hist = [p for p in st.l98_hist if p[0] >= elapsed - _l98_win]
            if not st.l98_hist or elapsed - st.l98_hist[-1][0] >= 0.9:
                st.l98_hist.append((elapsed, up_mid, dn_mid))
            l98_stage = None
            if (not st.late98_2_done and elapsed >= config.DRYX_LATE98_SECONDS2):
                l98_stage = 2
            elif (not st.late98_done and not st.late98_2_done
                    and config.DRYX_LATE98_SECONDS <= elapsed
                    < config.DRYX_LATE98_SECONDS2):
                l98_stage = 1
            if l98_stage is not None:
                l98_side = "Up" if diff > 0 else ("Down" if diff < 0 else None)
                if l98_side is not None:
                    l98_ask = up_ask if l98_side == "Up" else dn_ask
                    l98_book = up_book if l98_side == "Up" else dn_book
                    l98_retry_ok = (st.late98_last is None
                                    or (elapsed - st.late98_last) >= config.DRYX_RETRY_SECONDS)
                    # 稳定过滤（A）：lead 方向需连续稳定 N 秒（hist 每秒一条，计数≈秒数）
                    l98_stable_ok = True
                    l98_lead_stable = 0
                    l98_need_sec = float(getattr(
                        config, "DRYX_LATE98_MIN_STABLE_SECONDS", 15.0))
                    if l98_need_sec > 0:
                        for p in reversed(st.l98_hist):
                            hist_lead = "Up" if p[1] > p[2] else ("Down" if p[2] > p[1] else None)
                            if hist_lead == l98_side:
                                l98_lead_stable += 1
                            else:
                                break
                        l98_stable_ok = (l98_lead_stable >= l98_need_sec)
                    # 尖峰过滤（C）：该侧最近 N 秒内涨幅超过阈值 → 视为诱多/诱空，不追
                    l98_spike_ok = True
                    l98_spike_rise = 0.0
                    if getattr(config, "DRYX_LATE98_SPIKE_CHECK", 0):
                        _sp_sec = max(2, int(getattr(
                            config, "DRYX_LATE98_SPIKE_SECONDS", 3)))
                        _prior = [p for p in st.l98_hist
                                  if p[0] < elapsed - 1e-9][-_sp_sec:]
                        _vals = [(p[1] if l98_side == "Up" else p[2]) for p in _prior]
                        _vals = [v for v in _vals if v is not None]
                        _cur = up_mid if l98_side == "Up" else dn_mid
                        if len(_vals) >= _sp_sec and _cur is not None:
                            l98_spike_rise = float(_cur) - min(_vals)
                            l98_spike_ok = (l98_spike_rise
                                            <= float(getattr(config, "DRYX_LATE98_SPIKE_MAX_RISE", 0.15)) + 1e-9)
                    # 形态过滤：该侧当前 mid 低于前 N 拍最低 mid（正在下跌）则不追
                    l98_shape_ok = True
                    if config.DRYX_LATE98_SHAPE_CHECK:
                        l98_need = int(config.DRYX_LATE98_SHAPE_TICKS)
                        l98_prior = [p for p in st.l98_hist if p[0] < elapsed - 1e-9][-l98_need:]
                        l98_mids = [(p[1] if l98_side == "Up" else p[2]) for p in l98_prior]
                        l98_mids = [m for m in l98_mids if m is not None]
                        l98_mid = up_mid if l98_side == "Up" else dn_mid
                        if len(l98_mids) >= l98_need and l98_mid is not None:
                            l98_shape_ok = float(l98_mid) >= min(l98_mids) - 1e-9
                    if (not l98_stable_ok or not l98_spike_ok) and l98_retry_ok:
                        _fnow = now
                        if (st.l98_filter_at is None
                                or _fnow - st.l98_filter_at >= 5.0):
                            st.l98_filter_at = _fnow
                            self._write({
                                "event": "dryx_filtered", "ts": round(now, 3),
                                "slug": st.slug, "side": l98_side,
                                "reason": "dryx_late98", "stage": l98_stage,
                                "tag": ("l98_stable" if not l98_stable_ok
                                        else "l98_spike"),
                                "elapsed_s": round(elapsed, 2),
                                "stable_s": round(l98_lead_stable, 1),
                                "spike_rise": round(l98_spike_rise, 4),
                            })
                    if (l98_ask is not None
                            and float(l98_ask) <= config.DRYX_LATE98_MAX_ASK + 1e-9
                            and l98_stable_ok
                            and l98_spike_ok
                            and l98_shape_ok
                            and l98_retry_ok
                            and self._book_ok(l98_book, st, elapsed, "late98")):
                        l98_price = max(float(l98_ask), config.MIN_BUY_PRICE)
                        l98_min = self._min_taker_shares(l98_price)
                        l98_size = max(l98_min, float(config.DRYX_LATE98_SHARES))
                        st.late98_last = elapsed
                        prev_cost = st.cost
                        ok_l98 = self._taker_buy(st, l98_side, l98_price, "dryx_late98",
                                                 elapsed, size=l98_size, min_shares=l98_min)
                        add_l98 = st.cost - prev_cost
                        if ok_l98:
                            if l98_stage == 1:
                                st.late98_done = True
                            else:
                                st.late98_2_done = True
                            self._risk.record(add_l98)
                            log.warning("DryX ✅ LATE98-%d TAKER %s %s @%.3f x%.2f "
                                        "cost=$%.4f · %.1fs lead ask %.3f < %.2f",
                                        l98_stage, st.slug, l98_side, l98_price,
                                        l98_size, add_l98, elapsed, l98_ask,
                                        config.DRYX_LATE98_MAX_ASK)
                            self._write({
                                "event": "dryx_late98", "ts": round(now, 3),
                                "stage": l98_stage,
                                "slug": st.slug, "side": l98_side,
                                "price": round(l98_price, 4), "shares": round(l98_size, 2),
                                "ask": round(float(l98_ask), 4), "elapsed_s": round(elapsed, 2),
                                "cost": round(add_l98, 4),
                            })
                        else:
                            if not st.late98_retry_now:
                                # FAK 拒单（多为价格已跳走、快照滞后）：放开冷却，下一拍用最新 ask 立即重试一次
                                st.late98_retry_now = True
                                st.late98_last = None
                                log.warning("DryX ↻ LATE98-%d 拒单 %s · 下一拍用最新 ask 立即重试一次",
                                            l98_stage, st.slug)
                            else:
                                st.late98_retry_now = False
                                log.error("DryX ❌ LATE98-%d TAKER 未成交 %s · %.0fs 后重试",
                                          l98_stage, st.slug, config.DRYX_RETRY_SECONDS)

        # ---------- 3. 状态日志 ----------
        self._log_status(st, up_mid, dn_mid, elapsed)

        # ---------- 3.5 余额不足 → 转 TEST（纸面），本拍真实挂单已轮询完 ----------
        if not config.DRY_RUN and getattr(self.exec, "insufficient", ""):
            self._degrade_to_paper(self.exec.insufficient)

        # ---------- 4. 结算 ----------
        if now >= st.end_ts:
            self._settle()

    # ---------- 连输倍投 ----------

    def _load_loss_streak(self, rule=None):
        """回溯连输（跨日累计）；指定 rule 时只统计该规则实际成交且已结算的场次。"""
        streak = 0
        triggered = set()
        try:
            files = sorted(config.DATA_DIR.glob("bazhuai_live_*.jsonl"),
                           key=lambda p: p.stat().st_mtime)[-6:]
            rows = []
            for path in files:
                with open(path, encoding="utf-8") as handle:
                    for line in handle:
                        if rule and '"taker_buy"' in line:
                            try:
                                d = json.loads(line)
                            except Exception:
                                continue
                            if d.get("event") == "taker_buy" and d.get("reason") == rule:
                                triggered.add(d.get("slug"))
                            continue
                        if '"settle"' not in line:
                            continue
                        try:
                            d = json.loads(line)
                        except Exception:
                            continue
                        if d.get("event") == "settle":
                            rows.append(d)
            for d in sorted(rows, key=lambda x: x.get("ts", 0), reverse=True):
                if float(d.get("cost") or 0) <= 0:
                    continue
                if rule:
                    slug = d.get("slug", "")
                    if slug not in triggered:
                        continue
                if float(d.get("pnl") or 0) < 0:
                    streak += 1
                else:
                    break
        except Exception as exc:  # 读不到历史时按 0 处理，避免阻塞启动
            log.warning("DryX 连输回溯失败：%s", exc)
        return streak

    def _mart_after(self):
        """按当前北京时段返回“连输多少场后开始倍投”的阈值。"""
        hour = time.localtime().tm_hour
        if 8 <= hour < 12:
            return int(config.DRYX_MART_T1_AFTER)
        if 12 <= hour < 16:
            return int(config.DRYX_MART_T2_AFTER)
        if 16 <= hour < 20:
            return int(config.DRYX_MART_T3_AFTER)
        if 20 <= hour < 24:
            return int(config.DRYX_MART_T4_AFTER)
        return int(config.DRYX_MART_T5_AFTER)

    def _poll_forecast_maker(self, st, elapsed):
        """轮询预测单 maker 挂单的成交并记账（持仓/成本/待成交订单都依赖这一步）。"""
        if not st.fc_maker_id or self.exec is None:
            return
        try:
            fills = self.exec.poll_makers()
        except Exception:
            log.exception("DryX 预测单挂单轮询异常 %s", st.slug)
            return
        for fill in fills:
            if fill.order_id != st.fc_maker_id:
                continue
            add = fill.shares * fill.price + fill.fee
            st.cost += add
            if fill.side == "Up":
                st.up_shares += fill.shares
                st.up_cost += add
            else:
                st.down_shares += fill.shares
                st.down_cost += add
            st.side_first_reason.setdefault(fill.side, "dryx_forecast150s")
            self._risk.record(add)
            log.warning("DryX ✅ FORECAST150S FILL %s %s @%.4f x%.2f cost=$%.4f",
                        st.slug, fill.side, fill.price, fill.shares, add)
            self._write({
                "event": "dryx_forecast150s_fill", "ts": round(time.time(), 3),
                "slug": st.slug, "side": fill.side,
                "price": round(fill.price, 4), "shares": round(fill.shares, 2),
                "cost": round(add, 4), "order_id": fill.order_id,
                "elapsed_s": round(elapsed, 2),
            })

    def _track_cross_only(self, st, up_mid, dn_mid, elapsed, now):
        """预测单模式下的轻量交叉统计：只记录 Up/Down 中价严格反向穿越（与规则模式同口径），
        写入 dryx_cross 事件供看板「已结算市场」交叉次数与轨迹标记使用。"""
        diff = up_mid - dn_mid
        if self._prev_diff is not None:
            pd = 1 if self._prev_diff > 0 else -1
            cd = 1 if diff > 0 else (-1 if diff < 0 else 0)
            if cd and pd != cd:
                side = "down" if pd > 0 else "up"
                st.last_cross_at = elapsed
                st.last_cross_side = side
                st.crosses += 1
                st.cross_hist.append(elapsed)
                if len(st.cross_hist) > 32:
                    del st.cross_hist[:-32]
                self._write({
                    "event": "dryx_cross", "ts": round(now, 3),
                    "slug": st.slug, "elapsed_s": round(elapsed, 2),
                    "up_mid": round(up_mid, 4), "down_mid": round(dn_mid, 4),
                    "cross_side": side,
                })
        if diff != 0:
            self._prev_diff = diff

    def _rule_forecast_early(self, st, up_mid, dn_mid, up_ask, dn_ask, elapsed, now):
        """预测单唯一开仓逻辑：本场 60–290s 逐 10s 预测中，首次出现模型门控 TRADE 时，
        立即按预测方向 taker 5 份（当前 ask）。若 145s 前无 TRADE，则自 145s 起评估
        最近连续三次「方向一致」的 agreement（含 145s 前的最近档位，如 130/140/150），
        达标时按该预测方向 taker 5 份。145s 之后 TRADE 与 agreement 谁先达标谁先触发。

        每场只成交一次；失败重试共 3 次尝试。
        """
        if not config.DRYX_FORECAST150S_ENABLED or not config.DRYX_FORECAST_EARLY_ENABLED:
            return
        if (st.ep_done or elapsed < 60
                or elapsed >= config.DRYX_FORECAST_EARLY_CATCHUP_SECONDS
                or now < st.ep_retry_at):
            return
        if st.ep_side:
            side_cn, offset_s = st.ep_side, st.ep_at
        else:
            trade_sig = forecast.first_early_trade(st.start_ts)
            agree_sig = (forecast.agreement_fallback(st.start_ts)
                         if elapsed >= 145 else None)
            if trade_sig and agree_sig:
                # 145s 之后两者谁先达标谁先 taker（比较触发档位时刻）
                sig = (agree_sig if agree_sig["offset_s"] < trade_sig["offset_s"]
                       else trade_sig)
            else:
                sig = trade_sig or agree_sig
            if not sig:
                return
            side_cn = "Up" if sig["view"] == "long" else "Down"
            st.ep_side = side_cn
            st.ep_at = sig["offset_s"]
            st.ep_pred = sig["pred"]
            st.ep_src = sig.get("source") or "trade"
            offset_s = sig["offset_s"]

        side_ask = float(up_ask if side_cn == "Up" else dn_ask)
        price = max(min(side_ask, 0.98), config.MIN_BUY_PRICE)
        shares = float(config.DRYX_FORECAST150S_STRONG_SHARES)
        ok = self._taker_buy(st, side_cn, price, "dryx_forecast150s", elapsed, size=shares)

        attempt = st.ep_retry_n + 1
        if ok:
            st.ep_done = True
            st.ep_filled = True
        elif attempt <= config.DRYX_FORECAST150S_RETRY_MAX:
            st.ep_retry_n += 1
            st.ep_retry_at = now + float(config.DRYX_FORECAST150S_RETRY_SECONDS)
            log.warning("DryX ⏳ FORECAST-EARLY %s · 第%d次下单未成功，%.1fs 后重试（%d/%d）",
                        st.slug, attempt, config.DRYX_FORECAST150S_RETRY_SECONDS,
                        st.ep_retry_n, config.DRYX_FORECAST150S_RETRY_MAX)
        else:
            st.ep_done = True
        _src_txt = "连续3次同向 agreement" if st.ep_src == "agreement" else "模型门控 TRADE"
        log.warning("DryX %s FORECAST-EARLY %s · t=%.1fs %s，预测%s（%.2f）→ taker %s @%.3f x%.2f（第%d次）",
                    "✅" if ok else "⏸", st.slug, offset_s, _src_txt,
                    "看多" if side_cn == "Up" else "看空", st.ep_pred or 0.0,
                    side_cn, price, shares, attempt)
        self._write({"event": "dryx_forecast_early", "ts": round(now, 3),
                     "slug": st.slug, "elapsed_s": round(elapsed, 2),
                     "signal_offset_s": offset_s, "source": st.ep_src,
                     "side": side_cn,
                     "price": round(price, 4), "shares": shares,
                     "pred_price": st.ep_pred,
                     "filled": bool(ok), "attempt": attempt,
                     "will_retry": bool(not ok and not st.ep_done)})

    def _size_mult(self, reason=None):
        """独立规则按自身连输起倍（BURST/EDGECROSS/LEAD_MA_REV/早期EDGE 输1场后2倍、CROSS20/OPEN60/LATE15/CROSS15/JUMP/OPEN-DN20 输2场后2倍、STABLE 输3场后2倍），其余规则沿用全局上限。"""
        if not config.DRYX_MART_ENABLED:
            return 1.0
        shift = max(0, int(getattr(config, "DRYX_MART_START_SHIFT", 0)))
        if reason in self._risk.RULE_LOSS_STREAK_KEYS:
            if (reason == "dryx_burst"
                    and not int(getattr(config, "DRYX_BURST_MART_ENABLED", 1))):
                return 1.0
            streak = self._risk.rule_loss_streak(reason)
            after = self._risk.RULE_MART_AFTER.get(reason, 0) + shift
            return float(max(1, streak + 1 - after))
        if not int(getattr(config, "DRYX_MART_GLOBAL_ENABLED", 1)):
            return 1.0
        mult = self.loss_streak - (self._mart_after() + shift) + 2
        if mult <= 1:
            return 1.0
        return min(float(config.DRYX_MART_MAX_MULT), float(mult))

    def _maker(self, token_id, side, price, shares, reason, slug="", window_end=0):
        """统一 maker 挂单入口：按倍投放大份数（对冲腿同步放大，保持比例）。"""
        _st = self.state
        _elapsed = (time.time() - _st.start_ts) if _st else None
        if self._reverse_blocked(side, reason, _st, _elapsed):
            return None
        mult = self._size_mult(reason)
        actual = float(shares) * mult
        if mult > 1.0:
            streak = (self._risk.rule_loss_streak(reason)
                      if reason in self._risk.RULE_LOSS_STREAK_KEYS else self.loss_streak)
            log.info("DryX 🎚 倍投 x%.1f · %s %s %.2f→%.2f 份（连输%d场）",
                     mult, reason, side, float(shares), actual, streak)
        # 时段闸门：只降杠杆（DRYX_SLOT_GATE_COEF=1 时生效），maker 最低 5 份
        if config.DRYX_SLOT_GATE_COEF and actual > 0:
            try:
                import slot_gate_coef
                _coef = slot_gate_coef.current(max_age=config.DRYX_SLOT_GATE_MAX_AGE)
            except Exception:
                _coef = 1.0
            if _coef < 1.0:
                _scaled = max(actual * _coef, float(config.MIN_ORDER_SHARES))
                if _scaled < actual - 1e-9:
                    log.info("DryX 🎚 时段闸门 x%.2f · %s %s %.2f→%.2f 份",
                             _coef, reason, side, actual, _scaled)
                    actual = _scaled
        return self.exec.place_maker(token_id, side, price, actual, reason,
                                     slug, window_end)

    # ---------- 记账方法 ----------

    def _side_pending(self, st, side):
        """本场该侧在场挂单（未成交部分）份数与来源规则，用于同侧敞口判断。"""
        if self.exec is None:
            return 0.0, None
        total = 0.0
        first_reason = None
        try:
            orders = self.exec.pending()
        except Exception:
            return 0.0, None
        for order in orders:
            if getattr(order, "side", None) != side:
                continue
            # OPEN-DN20 倍投补挂单不参与敞口判断
            if getattr(order, "reason", None) == "dryx_open_dn20_add":
                continue
            # 手工挂单不参与敞口判断：manual 不限制规则下单
            if str(getattr(order, "reason", None) or "").startswith("manual"):
                continue
            slug = getattr(order, "slug", "") or ""
            if slug and slug != st.slug:
                continue
            remain = (float(getattr(order, "shares", 0.0) or 0.0)
                      - float(getattr(order, "filled", 0.0) or 0.0))
            if remain <= 1e-9:
                continue
            total += remain
            if first_reason is None:
                first_reason = getattr(order, "reason", None)
        return total, first_reason

    def _taker_buy(self, st, side, price, reason, elapsed, edge=None, size=None,
                   min_shares=None, apply_mult=True, slip=None):
        """taker 买入：无 executor 时纸面记账；有 executor 时真实下单并回填成交。"""
        # 公允定价：记录 P_side 与 edge；DRYX_FAIR_EDGE_GATE=1 时低于阈值直接拒绝
        fair_p = fair_edge = None
        fair_raw = None
        if self._fair is not None:
            self._fair.update()
            _fnow = time.time()
            _fspot = self._fair.spot()
            if st.fair_strike is None and _fspot:
                st.fair_strike = _fspot
            _fpu = self._fair.p_up(st.fair_strike, _fnow, st.end_ts)
            if _fpu is not None:
                st.fair_p_up = _fpu
                fair_raw = _fpu if side == "Up" else 1 - _fpu
                # Platt 校准后的 P_side 才参与 edge 判断（p_up 保持原始，保证两侧互补）
                fair_p = self._fair.calibrate(fair_raw)
                fair_edge = self._fair.edge(fair_p, price, config.DRYX_FAIR_FEE)
                if config.DRYX_FAIR_EDGE_GATE and fair_edge is not None and fair_edge < config.DRYX_FAIR_MIN_EDGE:
                    log.info("DryX ⏸ FAIR-EDGE %s @%.1fs · %s P=%.3f ask=%.3f edge=%+.3f < %.3f，跳过 %s",
                             st.slug, elapsed, side, fair_p, price, fair_edge,
                             config.DRYX_FAIR_MIN_EDGE, reason)
                    self._write({
                        "event": "dryx_fair_skip", "ts": round(time.time(), 3),
                        "slug": st.slug, "side": side, "reason": reason,
                        "elapsed_s": round(elapsed, 2), "price": round(price, 4),
                        "p_side": round(fair_p, 4), "edge": round(fair_edge, 4),
                        "min_edge": config.DRYX_FAIR_MIN_EDGE,
                    })
                    return False
        if self._reverse_blocked(side, reason, st, elapsed):
            return False
        if self._taker_cutoff_blocked(st, reason, elapsed):
            return False
        # v62_37 同向去重：同一方向在 N 秒内已有成交 → 本条规则让路（防多规则重复押同一判断）
        # LATE290 优先于晚段弱规则（如 285s 的 LATE98 第二段），按配置豁免 10s 去重
        dedup_waived = ((reason == "dryx_late290"
                         and config.DRYX_LATE290_IGNORE_DEDUP)
                        or (reason == "dryx_quiet4rev"
                            and config.DRYX_QUIET4_IGNORE_DEDUP))
        if config.DRYX_SIDE_DEDUP_SECONDS > 0 and not dedup_waived:
            last_at = st.side_buy_at.get(side)
            if last_at is not None and (elapsed - last_at) < config.DRYX_SIDE_DEDUP_SECONDS:
                log.info("DryX ⏸ SIDE-DEDUP %s @%.1fs · %s 于 %.1fs 前已成交，跳过 %s",
                         st.slug, elapsed, side, elapsed - last_at, reason)
                self._write({
                    "event": "dryx_filtered", "ts": round(time.time(), 3),
                    "slug": st.slug, "tag": "side_dedup", "side": side,
                    "reason": reason, "elapsed_s": round(elapsed, 2),
                    "since_s": round(elapsed - last_at, 2),
                })
                return False
        # v62_38 禁止向下摊平：该侧已有持仓且 mid 已低于持仓均价 → 不再加码
        if config.DRYX_NO_AVERAGE_DOWN:
            held = st.up_shares if side == "Up" else st.down_shares
            side_cost = st.up_cost if side == "Up" else st.down_cost
            # 手工单持仓不参与禁止向下摊平判断：存在 manual 时规则按自身持仓判断
            if side == "Up":
                held = max(0.0, held - st.manual_up_shares)
                side_cost = max(0.0, side_cost - st.manual_up_cost)
            else:
                held = max(0.0, held - st.manual_down_shares)
                side_cost = max(0.0, side_cost - st.manual_down_cost)
            mid_now = st.up_mid_now if side == "Up" else st.dn_mid_now
            if held > 1e-9 and mid_now is not None:
                avg = side_cost / held
                if mid_now < avg - config.DRYX_NO_AVERAGE_DOWN_EPS - 1e-9:
                    log.info("DryX ⏸ NO-AVG-DOWN %s @%.1fs · %s 均价%.3f mid%.3f，拒绝同向加仓 %s",
                             st.slug, elapsed, side, avg, mid_now, reason)
                    self._write({
                        "event": "dryx_filtered", "ts": round(time.time(), 3),
                        "slug": st.slug, "tag": "no_avg_down", "side": side,
                        "reason": reason, "elapsed_s": round(elapsed, 2),
                        "avg": round(avg, 4), "mid": round(mid_now, 4),
                        "held": round(held, 4),
                    })
                    return False
        # 跨规则同侧禁加仓：该侧已有成交或在途挂单、且来自其它规则 → 不再加仓（同规则分段/重试允许）
        if (config.DRYX_SAME_SIDE_NO_ADD and str(reason).startswith("dryx_")
                and not (reason == "dryx_late290"
                         and config.DRYX_LATE290_IGNORE_SAME_SIDE)
                and not (reason == "dryx_quiet4rev"
                         and config.DRYX_QUIET4_IGNORE_SAME_SIDE)
                and not (reason == "dryx_cross100b"
                         and config.DRYX_CROSS100B_IGNORE_SAME_SIDE)
                and not (reason == "dryx_late98"
                         and config.DRYX_LATE98_IGNORE_SAME_SIDE)):
            held = st.up_shares if side == "Up" else st.down_shares
            # 手工单持仓不参与跨规则同侧禁加仓判断
            manual_held = (st.manual_up_shares if side == "Up"
                           else st.manual_down_shares)
            rule_held = max(0.0, held - manual_held)
            first_reason = st.side_first_reason.get(side)
            if first_reason and str(first_reason).startswith("manual"):
                first_reason = None
            pend, pend_reason = self._side_pending(st, side)
            block_held = rule_held > 1e-9 and first_reason != reason
            block_pend = pend > 1e-9 and pend_reason != reason
            if block_held or block_pend:
                key = (st.slug, "side_add", side)
                if time.time() - self._filter_log.get(key, 0.0) >= 30:
                    self._filter_log[key] = time.time()
                    log.info("DryX ⏸ SIDE-ADD 拦截 %s @%.1fs · %s 已持仓 %.2f 份(%s) / 挂单 %.2f 份(%s)，跳过 %s",
                             st.slug, elapsed, side, held, first_reason or "手动",
                             pend, pend_reason or "-", reason)
                    self._write({
                        "event": "dryx_filtered", "ts": round(time.time(), 3),
                        "slug": st.slug, "tag": "side_add", "side": side,
                        "reason": reason, "first_reason": first_reason,
                        "pending_reason": pend_reason,
                        "held": round(held, 4), "pending": round(pend, 4),
                        "elapsed_s": round(elapsed, 2),
                    })
                return False
        price = max(price, config.MIN_BUY_PRICE)
        shares = config.SHARES if size is None else size
        # 连输倍投：BURST/EDGECROSS/CROSS20/STABLE/OPEN60/LATE15/CROSS15/JUMP 各用自身连输，其余规则沿用全局连输
        _mult = self._size_mult(reason) if apply_mult else 1.0
        if _mult > 1.0:
            _streak = (self._risk.rule_loss_streak(reason)
                       if reason in self._risk.RULE_LOSS_STREAK_KEYS else self.loss_streak)
            log.info("DryX 🎚 倍投 x%.1f · %s %s %.2f→%.2f 份（连输%d场）",
                     _mult, reason, side, float(shares), float(shares) * _mult,
                     _streak)
            shares = float(shares) * _mult
        minimum = self._minimum_shares(price) if min_shares is None else min_shares
        if shares + 1e-9 < minimum:
            shares = minimum
        # 时段闸门：只降杠杆；下限取「原下限 × 系数」与「交易所最小名义」的较大者
        _slot_coef = 1.0
        if config.DRYX_SLOT_GATE_COEF and shares > 0:
            try:
                import slot_gate_coef
                _slot_coef = slot_gate_coef.current(max_age=config.DRYX_SLOT_GATE_MAX_AGE)
            except Exception:
                _slot_coef = 1.0
            if _slot_coef < 1.0:
                _floor = max(self._min_taker_shares(price), minimum * _slot_coef)
                _scaled = max(float(shares) * _slot_coef, _floor)
                if _scaled < float(shares) - 1e-9:
                    log.info("DryX 🎚 时段闸门 x%.2f · %s %s %.2f→%.2f 份",
                             _slot_coef, reason, side, float(shares), _scaled)
                    shares = _scaled
        if self.exec is not None:
            fill = self.exec.buy_taker(st.tokens[side], side, price, shares,
                                       config.LIVE_SLIPPAGE if slip is None else slip,
                                       reason)
            self._write({
                "event": "order_fill" if fill.ok else "order_reject",
                "ts": round(time.time(), 3), "slug": st.slug, "side": side,
                "reason": reason, "want_price": round(price, 4),
                "want_shares": round(shares, 4),
                "price": round(fill.price, 4), "shares": round(fill.shares, 4),
                "notional": round(fill.notional, 4),
                "order_id": fill.order_id, "status": fill.status,
                "error": fill.error,
            })
            if not fill.ok:
                log.error("DRYX REJECT %s @%.3f x%.0f · %s",
                          side, price, shares, fill.error or fill.status)
                return False
            price, shares = fill.price, fill.shares
            fee = fill.fee
            cost = fill.notional + fee
        else:
            fee = shares * config.TAKER_FEE_RATE * price * (1 - price)
            cost = shares * price + fee
        st.cost += cost
        if side == "Up":
            st.up_shares += shares
            st.up_cost += cost
        else:
            st.down_shares += shares
            st.down_cost += cost
        st.side_buy_at[side] = elapsed
        _cur_fr = st.side_first_reason.get(side)
        if not _cur_fr or str(_cur_fr).startswith("manual"):
            st.side_first_reason[side] = reason
        self._write({
            "event": "taker_buy", "ts": round(time.time(), 3),
            "slug": st.slug, "side": side, "price": round(price, 4),
            "shares": round(shares, 4), "reason": reason,
            "elapsed_s": round(elapsed, 2),
            "fee": round(fee, 4), "live": not config.DRY_RUN,
            "mid": round(st.up_mid_now if side == "Up" else st.dn_mid_now, 4)
                   if (st.up_mid_now if side == "Up" else st.dn_mid_now) is not None else None,
            "p_side": round(fair_p, 4) if fair_p is not None else None,
            "p_side_raw": round(fair_raw, 4) if fair_raw is not None else None,
            "edge": round(fair_edge, 4) if fair_edge is not None else None,
            "slot_coef": round(_slot_coef, 2),
        })
        log.info("DRYX %-16s %s @%.3f x %.0f", reason.upper(), side, price, shares)
        return True

    @staticmethod
    def _min_taker_shares(price):
        """taker 最低：Polymarket 规则为 $1 名义金额（maker 才是 ≥5 份）。"""
        return config.MIN_ORDER_NOTIONAL / max(price, 1e-9)

    # ---------- 手工下单（看板盘口按钮）：maker N 份 / taker $N ----------
    _manual_seen = set()

    def _place_manual_hedge(self, st, fill, elapsed):
        """M5冲5：手工 maker 成交后，反向挂 5 份 @ 1−成交价−0.05（挂价<0.05 用低档份数）。"""
        opp = "Down" if fill.side == "Up" else "Up"
        price = math.floor((1.0 - float(fill.price) - 0.05) * 100 + 1e-9) / 100
        price = min(max(price, config.MIN_BUY_PRICE), 0.99)
        if price < float(getattr(config, "DRYX_MANUAL_LOW_ASK", 0.05)):
            want = float(getattr(config, "DRYX_MANUAL_MAKER_SHARES_LOW", 10.0))
        else:
            want = float(getattr(config, "DRYX_MANUAL_MAKER_SHARES", 5.0))
        shares = max(want, float(config.MIN_ORDER_SHARES))
        order = self.exec.place_maker(st.tokens[opp], opp, price, shares,
                                      "manual_hedge", st.slug, st.end_ts)
        ok = order is not None
        if ok:
            st.manual_ids.append(order.order_id)
        msg = (f"反手挂 maker {shares:.0f} 份 @{price:.2f}" if ok
               else f"反手挂单被拒：{price:.2f} ≥ 当前卖一")
        self._write({"event": "manual_order", "ts": round(time.time(), 3),
                     "slug": st.slug, "side": opp, "kind": "maker", "ok": ok,
                     "msg": msg, "reason": msg,
                     "elapsed_s": round(elapsed, 2),
                     "price": round(price, 4), "shares": round(shares, 2),
                     "order_id": order.order_id if ok else ""})
        (log.warning if ok else log.error)("DryX 🖐 M5冲5 反手 %s · %s", opp, msg)

    def _handle_manual_cmd(self, st, up_mid, dn_mid, up_ask, dn_ask, elapsed):
        """读取 data/manual_cmd.json 并执行：maker 挂 (mid-0.01)、taker 按美元市价买入。

        手工单不受任何规则级拦截：不限全局禁行时段，不走倍投/反向拦截/同侧禁加仓/
        SIDE-DEDUP/NO-AVG-DOWN/taker cutoff/日亏损限额，taker 不设滑点上限；
        只在交易所层面受限（post-only 不得穿价、最少 5 份、市场已结束作废）。
        成交一律计入持仓/成本与今日风控；回执写 manual_ack.json，动作写 jsonl。
        """
        if not getattr(config, "DRYX_MANUAL_ENABLED", 1):
            return
        cmd_path = config.DATA_DIR / "manual_cmd.json"
        if not cmd_path.exists():
            return
        try:
            raw = cmd_path.read_text(encoding="utf-8")
            cmd_path.unlink(missing_ok=True)
            cmd = json.loads(raw or "{}")
        except (OSError, json.JSONDecodeError):
            return
        req_id = str(cmd.get("req_id") or "")
        if not req_id or req_id in DryXEngine._manual_seen:
            return
        DryXEngine._manual_seen.add(req_id)
        if len(DryXEngine._manual_seen) > 200:
            DryXEngine._manual_seen = set(list(DryXEngine._manual_seen)[-100:])
        side = str(cmd.get("side") or "")
        kind = str(cmd.get("kind") or "")

        def _finish(ok, msg, ev_name="manual_order", **extra):
            ack = {"req_id": req_id, "ts": round(time.time(), 3), "slug": st.slug,
                   "side": side, "kind": kind, "ok": bool(ok), "msg": msg}
            ack.update({k: v for k, v in extra.items()})
            try:
                tmp = config.DATA_DIR / "manual_ack.tmp"
                tmp.write_text(json.dumps(ack, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, config.DATA_DIR / "manual_ack.json")
            except Exception:   # 回执写失败绝不能拖垮交易主循环
                pass
            ev = {"event": ev_name, "ts": round(time.time(), 3),
                  "slug": st.slug, "side": side, "kind": kind, "ok": bool(ok),
                  "msg": msg, "reason": msg, "elapsed_s": round(elapsed, 2)}
            ev.update({k: v for k, v in extra.items()
                       if isinstance(v, (int, float, str))})
            self._write(ev)
            (log.warning if ok else log.error)("DryX 🖐 手工 %s %s · %s",
                                               kind.upper(), side, msg)

        if side not in ("Up", "Down") or kind not in ("maker", "taker", "cancel",
                                                       "maker_hedge", "maker055", "maker005",
                                                       "maker010", "m_ma"):
            _finish(False, "参数错误：side 需 Up|Down，kind 需 maker|taker|cancel|maker_hedge|maker055|maker005|maker010|m_ma")
            return
        if self.exec is None:
            _finish(False, "未连接实盘执行器（纸面模式不下单）")
            return
        if st.settled or time.time() >= st.end_ts:
            _finish(False, "市场已结束，指令作废")
            return

        if kind == "cancel":
            oid = str(cmd.get("order_id") or "")
            target = (next((o for o in self.exec.pending() if o.order_id == oid), None)
                      if oid else None)
            if target is None or (oid not in st.manual_ids and oid != st.fc_maker_id):
                _finish(False, "未找到该挂单（可能已成交或已撤销）")
                return
            cprice = round(float(getattr(target, "price", 0.0)), 4)
            cshares = round(float(getattr(target, "shares", 0.0)), 2)
            ok = self.exec.cancel(target, "manual_cancel")
            if ok:
                st.manual_ids = [i for i in st.manual_ids if i != oid]
                if oid == st.fc_maker_id:
                    st.fc_maker_id = None
                _finish(True, "已撤销挂单", ev_name="manual_cancel",
                        price=cprice, shares=cshares, order_id=oid)
            else:
                _finish(False, "撤单失败（可能刚被成交）",
                        price=cprice, shares=cshares, order_id=oid)
            return

        # M均线：本侧为 lead → maker 5 份挂当时记录的均线峰值；
        #        本侧非 lead → 走下方 taker 分支，按落后侧当前 ask 买 5 份。
        if kind == "m_ma":
            if up_mid is None or dn_mid is None:
                _finish(False, "无中间价，稍后重试")
                return
            diff_now = float(up_mid) - float(dn_mid)
            is_lead = ((side == "Up" and diff_now > 0)
                       or (side == "Down" and diff_now < 0))
            if is_lead:
                peak = float(st.ma_peak_up if side == "Up" else st.ma_peak_dn)
                if peak <= 0:
                    _finish(False, "均线峰值尚未形成，稍后重试")
                    return
                price = math.floor(peak * 100 + 1e-9) / 100
                lead_ask = up_ask if side == "Up" else dn_ask
                clamped = False
                if lead_ask is not None and price >= float(lead_ask):
                    price = math.floor((float(lead_ask) - 0.01) * 100 + 1e-9) / 100
                    clamped = True
                if price < config.MIN_BUY_PRICE:
                    _finish(False, f"均线峰值 {peak:.3f} 夹价后 {price:.2f} 低于最小价 {config.MIN_BUY_PRICE:.2f}",
                            price=round(price, 4))
                    return
                shares = max(float(getattr(config, "DRYX_MANUAL_MAKER_SHARES", 5.0)),
                             float(config.MIN_ORDER_SHARES))
                order = self.exec.place_maker(st.tokens[side], side, price, shares,
                                              "manual_maker", st.slug, st.end_ts)
                if order is None:
                    _finish(False, f"post-only 被拒：挂单价 {price:.2f} ≥ 当前卖一",
                            price=round(price, 4))
                    return
                st.manual_ids.append(order.order_id)
                note = f"（均线峰值 {peak:.3f}，已夹到卖一−0.01）" if clamped else f"（均线峰值 {peak:.3f}）"
                _finish(True, f"M均线·领先侧 maker {shares:.0f} 份 @{price:.2f}{note}",
                        price=round(price, 4), shares=round(shares, 2),
                        order_id=order.order_id)
                return

        if kind in ("maker", "maker_hedge", "maker055", "maker005", "maker010"):
            if kind == "maker055":
                if up_mid is None or dn_mid is None:
                    _finish(False, "无中间价，稍后重试")
                    return
                diff_now = float(up_mid) - float(dn_mid)
                is_lead = ((side == "Up" and diff_now > 0)
                           or (side == "Down" and diff_now < 0))
                if not is_lead:
                    _finish(False, "非当前领先，M0.55 仅限领先侧挂单")
                    return
                price = 0.55
            elif kind == "maker005":
                price = 0.05
            elif kind == "maker010":
                price = 0.10
            else:
                mid = up_mid if side == "Up" else dn_mid
                price = math.floor((float(mid) - 0.01) * 100 + 1e-9) / 100
            if price < config.MIN_BUY_PRICE:
                _finish(False, f"挂单价 {price:.2f} 低于最小价 {config.MIN_BUY_PRICE:.2f}",
                        price=round(price, 4))
                return
            # maker 只受交易所最低份数约束（5 份）；挂价过低时改用低档份数
            if kind in ("maker005", "maker010", "maker055"):
                want = float(getattr(config, "DRYX_MANUAL_MAKER_SHARES", 5.0))
            elif price < float(getattr(config, "DRYX_MANUAL_LOW_ASK", 0.05)):
                want = float(getattr(config, "DRYX_MANUAL_MAKER_SHARES_LOW", 10.0))
            else:
                want = float(getattr(config, "DRYX_MANUAL_MAKER_SHARES", 5.0))
            shares = max(want, float(config.MIN_ORDER_SHARES))
            order = self.exec.place_maker(st.tokens[side], side, price, shares,
                                          "manual_maker", st.slug, st.end_ts)
            if order is None:
                _finish(False, f"post-only 被拒：挂单价 {price:.2f} ≥ 当前卖一",
                        price=round(price, 4))
                return
            st.manual_ids.append(order.order_id)
            if kind == "maker_hedge":
                st.manual_hedge[order.order_id] = True
            _finish(True, f"已挂 maker {shares:.0f} 份 @{price:.2f}"
                    + ("（成交后反手挂 5 份）" if kind == "maker_hedge" else "")
                    + ("（M0.55·当前领先侧）" if kind == "maker055" else ""),
                    price=round(price, 4), shares=round(shares, 2),
                    order_id=order.order_id)
            return

        ask = up_ask if side == "Up" else dn_ask
        if ask is None:
            _finish(False, "无卖一价，稍后重试")
            return
        price = max(float(ask), config.MIN_BUY_PRICE)
        if kind == "m_ma":
            # M均线·非领先侧：taker 5 份按当前落后侧 ask（不足 $1 名义金额时抬高份数）
            shares = max(5.0, self._min_taker_shares(price))
        else:
            usd = float(getattr(config, "DRYX_MANUAL_TAKER_USD", 1.0))
            shares = max(usd / price, self._min_taker_shares(price))
        # 手工单不设滑点上限、不做日亏损限额拦截：FAK 按金额成交，max_price 由交易所封顶 0.99
        fill = self.exec.buy_taker(st.tokens[side], side, price, shares,
                                   0.99, "manual_taker")
        self._write({"event": "order_fill" if fill.ok else "order_reject",
                     "ts": round(time.time(), 3), "slug": st.slug, "side": side,
                     "reason": "manual_taker", "want_price": round(price, 4),
                     "want_shares": round(shares, 4),
                     "price": round(fill.price, 4), "shares": round(fill.shares, 4),
                     "notional": round(fill.notional, 4),
                     "order_id": fill.order_id, "status": fill.status,
                     "error": fill.error})
        if not fill.ok:
            _finish(False, f"成交失败：{fill.error or fill.status}")
            return
        add = fill.notional + fill.fee
        st.cost += add
        if side == "Up":
            st.up_shares += fill.shares
            st.up_cost += add
            st.manual_up_shares += fill.shares
            st.manual_up_cost += add
        else:
            st.down_shares += fill.shares
            st.down_cost += add
            st.manual_down_shares += fill.shares
            st.manual_down_cost += add
        # 手工单不写 side_buy_at / side_first_reason：存在 manual 时不影响规则下单与同向加仓判断
        self._risk.record(add)
        self._write({"event": "taker_buy", "ts": round(time.time(), 3),
                     "slug": st.slug, "side": side, "price": round(fill.price, 4),
                     "shares": round(fill.shares, 4), "reason": "manual_taker",
                     "elapsed_s": round(elapsed, 2), "fee": round(fill.fee, 4),
                     "live": not config.DRY_RUN})
        if kind == "m_ma":
            _finish(True, f"M均线·非领先侧 taker {fill.shares:.2f} 份 @{fill.price:.3f}（${add:.2f}）",
                    price=round(fill.price, 4), shares=round(fill.shares, 2),
                    cost=round(add, 4))
        else:
            _finish(True, f"已买入 {fill.shares:.2f} 份 @{fill.price:.3f}（${add:.2f}）",
                    price=round(fill.price, 4), shares=round(fill.shares, 2),
                    cost=round(add, 4))

    @staticmethod
    def _same_tick_ma_break(st, elapsed):
        """同 tick 去重：本拍 MA_BREAK 已尝试（ma_break_at 与当前 elapsed 相同），CROSS9 让路。"""
        return (st.ma_break_at is not None
                and abs(elapsed - st.ma_break_at) <= 1e-6)

    @staticmethod
    def _same_tick_cross9(st, elapsed):
        """同 tick 去重：本拍 CROSS9 已尝试，MA_BREAK 让路。"""
        return (st.mc9_at is not None
                and abs(elapsed - st.mc9_at) <= 1e-6)

    @staticmethod
    def _minimum_shares(price):
        """最低下单股数：价格<=0.20 时 ceil(MIN_ORDER_NOTIONAL/price) 确保 ≥$1；
        其它情况 MIN_ORDER_SHARES。"""
        if price <= 0.20:
            return math.ceil(config.MIN_ORDER_NOTIONAL / (price + 1e-9))
        return config.MIN_ORDER_SHARES

    def _log_status(self, st, up_mid, dn_mid, elapsed):
        now = time.time()
        if now - st.last_status < 1.0:
            return
        st.last_status = now
        # 状态日志格式与 Dashboard STATUS_RE 保持一致
        log.info("[%s] t=%5.1fs up=%.3f down=%.3f | up_sh=%.2f dn_sh=%.2f "
                 "cost=%.2f locks=%d grid=%d",
                 st.slug, elapsed, up_mid, dn_mid,
                 st.up_shares, st.down_shares, st.cost,
                 len(st.locks), st.grid_adds)

    # ---------- 反向拦截开关（看板导航栏 ▲▼ 旁的开关） ----------
    # 状态文件看板与引擎共享：enabled 由看板切换，prev_winner 由引擎在每场结算时写入。
    # 规则：开关开启且上一场 Up 赢 → 本场拦截所有 Up 单（只放行 Down）；
    #       上一场 Down 赢 → 拦截所有 Down 单（只放行 Up）；开关关闭则不拦截。
    @staticmethod
    def _rb_path():
        return config.DATA_DIR / "reverse_block.json"

    @staticmethod
    def _rb_read():
        try:
            return json.loads(DryXEngine._rb_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    @classmethod
    def _rb_record_winner(cls, winner, slug):
        """每场结算时记录该场 winner（含无成交空场），供下一场反向拦截判断方向。"""
        if winner not in ("Up", "Down"):
            return
        data = cls._rb_read()
        data["prev_winner"] = winner
        data["prev_slug"] = slug
        data["updated_at"] = round(time.time(), 3)
        data.setdefault("enabled", False)
        try:
            path = cls._rb_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def _reverse_blocked(self, side, reason, st, elapsed):
        """反向拦截：开关开启且下单方向与上一场 winner 同向 → 拦截（返回 True）。"""
        data = self._rb_read()
        if not data.get("enabled"):
            return False
        prev = data.get("prev_winner")
        if prev not in ("Up", "Down") or side != prev:
            return False
        slug = st.slug if st else ""
        log.info("DryX ⛔ REVERSE-BLOCK %s · 上一场 %s 赢，拦截同向 %s 单（%s）",
                 slug, prev, side, reason)
        self._write({
            "event": "dryx_reverse_block", "ts": round(time.time(), 3),
            "slug": slug, "side": side, "reason": reason, "prev_winner": prev,
            "elapsed_s": round(elapsed, 2) if elapsed is not None else None,
        })
        return True

    def _pm_maintenance(self):
        """查询 Polymarket 状态页，判定是否维护中。

        返回 True 表示维护中（或存在进行中的维护事件）；查询失败一律视为正常，
        避免网络抖动导致整场不交易。
        """
        try:
            from feed import http_get
            raw = http_get(config.DRYX_STATUS_URL,
                           timeout=config.DRYX_STATUS_TIMEOUT,
                           headers={"User-Agent": "bazhuAi-dryx/1.0"})
            payload = json.loads(raw.decode("utf-8", "replace"))
        except Exception as exc:      # 网络/解析异常：不阻塞交易
            log.debug("状态页查询失败（视为正常）：%s", exc)
            return False
        for item in payload.get("activeMaintenances") or []:
            if str(item.get("status") or "").upper() == "INPROGRESS":
                log.info("Polymarket 维护中：%s（%s）", item.get("name"), item.get("start"))
                return True
        status = str((payload.get("page") or {}).get("status") or "").upper()
        return status in ("UNDERMAINTENANCE", "SOMEUNDERMAINTENANCE")

    def _settle(self, forced=False):
        st = self.state
        if not st or st.settled:
            return
        estimated = st.up_mid is None
        up_mid = 0.5 if estimated else st.up_mid
        winner = "Up" if up_mid >= 0.5 else "Down"
        # 反向拦截：记录本场 winner（含无成交空场）。estimated（无行情）或行情冻结时不更新，避免误判方向。
        if not estimated and not st.invalid:
            self._rb_record_winner(winner, st.slug)
        payout = st.up_shares if winner == "Up" else st.down_shares
        pnl = payout - st.cost
        if st.down_shares > 0 or st.up_shares > 0:
            self._write({
                "event": "settle", "ts": round(time.time(), 3),
                "slug": st.slug, "winner": winner,
                "up_shares": st.up_shares, "down_shares": st.down_shares,
                "cost": round(st.cost, 4), "pnl": round(pnl, 4),
                "dryx_triggered": st.dryx_triggered, "forced": forced,
                "live": not config.DRY_RUN,
                "invalid": bool(st.invalid),
            })
            log.info("DRYX SETTLE %s winner=%s pnl=%+.3f (up=%.0f dn=%.0f cost=%.2f)",
                     st.slug, winner, pnl, st.up_shares, st.down_shares, st.cost)
            if st.invalid:
                # 平台维护/行情冻结：结算价不可信，本场盈亏与连输连赢均不计入统计
                log.warning("DryX %s 属行情冻结场次（疑似平台维护），结算 pnl=%+.3f 不计入统计",
                            st.slug, pnl)
                st.settled = True
                return
            self._risk.record_pnl(pnl)
            # NIGHT2159 规则级熔断：先完成本场结算记账，再判断当日累计亏损是否 ≥ $4
            # 仅暂停 dryx_night2159 当天剩余场次，不影响其他规则（跨日自动恢复）
            if (config.DRYX_NIGHT2159_STOP_ENABLED
                    and self._risk.today_pnl
                    <= -float(config.DRYX_NIGHT2159_STOP_LOSS_USD) + 1e-9
                    and not self._risk.rule_paused_today("dryx_night2159")):
                self._risk.mark_rule_paused_today("dryx_night2159")
                log.warning("DryX NIGHT2159 当日累计亏损 $%.2f >= $%.2f，今日停用该规则（其他规则照常）",
                            -self._risk.today_pnl,
                            float(config.DRYX_NIGHT2159_STOP_LOSS_USD))
                self._write({"event": "dryx_night2159_stop", "ts": round(time.time(), 3),
                             "slug": st.slug,
                             "today_pnl": round(self._risk.today_pnl, 4),
                             "limit_usd": float(config.DRYX_NIGHT2159_STOP_LOSS_USD),
                             "reason": "night2159_daily_loss"})
            # 连输倍投计数：有持仓的场次才计入（空场不写 settle，天然跳过）
            if pnl < 0:
                self.loss_streak += 1
            else:
                self.loss_streak = 0
            log.info("DryX 🎚 连输计数=%d · 本时段阈值=%d 场 · 下一场倍投 x%.1f",
                     self.loss_streak, self._mart_after(), self._size_mult())
            for rule, triggered in (("dryx_burst", st.burst_done),
                                    ("dryx_edgecross", st.ec_done),
                                    ("dryx_cross20", st.cross20_done),
                                    ("dryx_stable", st.stab_done),
                                    ("dryx_open60", st.open60_filled),
                                    ("dryx_late15", st.l15_done),
                                    ("dryx_cross15", st.cross15_done),
                                    ("dryx_jump", st.jump_done),
                                    ("dryx_lead_ma_rev", st.rev_done),
                                    ("dryx_early_edge", st.eedge_done),
                                    ("dryx_open_dn69", st.dn69_filled),
                                    ("dryx_open_dn20", st.dn20_done),
                                    ("dryx_g_short", st.gs_done)):
                if triggered:
                    streak = self._risk.record_rule_result(rule, pnl)
                    log.info("DryX %s 自身连输=%d · 下一场初始倍率 x%.1f",
                             rule.upper(), streak, self._size_mult(rule))
                    if (rule == "dryx_open_dn69"
                            and streak >= int(config.DRYX_OPENDN69_PAUSE_STREAK)):
                        self._risk.mark_rule_paused_today(rule)
                        log.warning("DryX OPEN-DN69 连输 %d 场 >= %d，今日停用该规则",
                                    streak, int(config.DRYX_OPENDN69_PAUSE_STREAK))
                    if (rule == "dryx_g_short"
                            and streak >= int(config.DRYX_GSHORT_LOSS_STREAK)):
                        self._risk.set_gshort_pause(config.DRYX_GSHORT_PAUSE_HOURS)
                        log.warning("DryX G-SHORT 连输 %d 场 >= %d，暂停 %.1f 小时",
                                    streak, int(config.DRYX_GSHORT_LOSS_STREAK),
                                    config.DRYX_GSHORT_PAUSE_HOURS)
                        self._write({
                            "event": "dryx_g_short_pause", "ts": round(time.time(), 3),
                            "slug": st.slug, "streak": streak,
                            "pause_hours": config.DRYX_GSHORT_PAUSE_HOURS,
                        })
        st.settled = True

    def _write(self, record):
        _jsonl_append(record)

    def _degrade_to_paper(self, detail):
        """下单因账户余额不足失败 → 立即转 TEST（纸面）模式。

        撤掉真实挂单、停真实下单，后续规则撮合全部走 PaperExec；
        已持有的真实份额保留在 st 上，本场结算仍按真实持仓（_settle 只读 st）。
        充值后重启引擎（deploy_restart / 计划任务）即恢复实盘。
        """
        log.critical("DryX 🧪 下单提示余额不足 → 切换 TEST 模式（纸面撮合）：%s", detail)
        try:
            if self.exec is not None:
                self.exec.cancel_all("switch_paper")
        except Exception as exc:
            log.warning("DryX TEST 切换前撤单失败：%s", exc)
        slug = self.state.slug if self.state else ""
        self._write({
            "event": "switch_paper", "ts": round(time.time(), 3),
            "slug": slug, "reason": "insufficient_balance",
            "detail": str(detail)[:300],
            "today_pnl": round(self._risk.today_pnl, 4),
        })
        try:
            (config.DATA_DIR / "test_mode.flag").write_text(
                json.dumps({"since": round(time.time(), 3), "slug": slug,
                            "reason": "insufficient_balance",
                            "detail": str(detail)[:300]}, ensure_ascii=False),
                encoding="utf-8")
        except OSError as exc:
            log.warning("DryX TEST 标志落盘失败：%s", exc)
        config.DRY_RUN = True
        from live_exec import PaperExec
        self.exec = PaperExec()
