"""运行时可调参数：看板写入 data/runtime_params.json，引擎轮询后生效。

覆盖反转/仓位/风控开关，改参无需重启进程。
"""
from __future__ import annotations

import json
import os
import time

import config

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                    "data", "runtime_params.json")

BOUNDS = {
    # ----- 基础执行参数（DryX 仍在用；仅 mode=dry 时看板可热改）-----
    "SHARES": (1.0, 100.0),
    "MIN_BUY_PRICE": (0.01, 0.10),
    "TAKER_FEE_RATE": (0.01, 0.15),
    "MIN_ORDER_SHARES": (1.0, 20.0),
    "MIN_ORDER_NOTIONAL": (0.5, 10.0),
    # ----- DryX 执行闸门（看板可热改） -----
    "DRYX_SPREAD_MAX": (0.0, 0.30),
    "DRYX_DEPTH_MIN": (0.0, 200.0),
    "DRYX_LATE_TAKE_SECONDS": (200.0, 299.5),
    "DRYX_MA_BREAK_EDGE_MIN": (0.0, 0.20),
    "DRYX_DIPBUY_EDGE_MIN": (0.0, 0.40),
    "DRYX_DIPBUY_PRICE": (0.01, 0.60),
    "DRYX_DIPBUY_SHARES": (1.0, 100.0),
    "DRYX_DIPBUY_CROSS_WINDOW": (5.0, 120.0),
    "DRYX_DIPBUY_CANCEL_SECONDS": (30.0, 299.0),
    "DRYX_DIPBUY_EARLY_CANCEL_ASK": (0.0, 0.60),
    "DRYX_LEAD_FLAT_TICKS": (1.0, 60.0),
    "DRYX_EBRK_EDGE_MIN": (0.0, 0.40),
    "DRYX_EBRK_CROSSES": (1.0, 10.0),
    "DRYX_EBRK_HOLD_TICKS": (1.0, 60.0),
    "DRYX_EBRK_USD": (0.5, 50.0),
    "DRYX_OBRK_CROSSES": (3.0, 15.0),
    "DRYX_OBRK_HOLD_TICKS": (1.0, 60.0),
    "DRYX_OBRK_USD": (0.5, 50.0),
    "DRYX_GAPCROSS_MAX_ELAPSED": (60.0, 299.0),
    # ----- v62_33：末段禁开仓 + MA_BREAK 价差持续过滤 -----
    "DRYX_TAKER_CUTOFF_SECONDS": (0.0, 299.0),
    "DRYX_MA_BREAK_SPREAD_MAX": (0.0, 0.30),
    "DRYX_MA_BREAK_SPREAD_SECONDS": (0.0, 20.0),
    # ----- v62_34：DIPBUY 成交后的反向对冲 -----
    "DRYX_DIPBUY_HEDGE_PRICE": (0.05, 0.95),
    "DRYX_DIPBUY_HEDGE_SHARES": (1.0, 50.0),
    # ----- v62_35：BREAK05 最小破位幅度 -----
    "DRYX_BREAK05_MIN_BREACH": (0.0, 0.20),
    "DRYX_BREAK05_MAX_ASK": (0.01, 0.99),
    "DRYX_EBRK_MAX_ASK": (0.01, 0.99),
    "DRYX_OBRK_MAX_ASK": (0.01, 0.99),
    # ----- 手工下单（看板盘口按钮）-----
    "DRYX_MANUAL_ENABLED": (0.0, 1.0),
    "DRYX_MANUAL_MAKER_SHARES": (1.0, 100.0),
    "DRYX_MANUAL_TAKER_USD": (0.5, 100.0),
    "DRYX_MANUAL_LOW_ASK": (0.0, 1.0),
    "DRYX_MANUAL_MAKER_SHARES_LOW": (1.0, 100.0),
    # ----- 双开窗口规则（DUAL25）-----
    "DRYX_DUAL25_MAX_SECONDS": (0.0, 299.0),
    "DRYX_DUAL25_WINDOW": (5.0, 120.0),
    "DRYX_DUAL25_CROSSES": (2.0, 20.0),
    "DRYX_DUAL25_PRICE": (0.01, 0.99),
    "DRYX_DUAL25_SHARES": (1.0, 100.0),
    "DRYX_DUAL25_CANCEL_SECONDS": (0.0, 299.0),
    # ----- DUAL25 对冲切换：一侧成交后另一侧改挂高价 -----
    "DRYX_X25_HEDGE_PRICE": (0.2, 0.99),
    "DRYX_X25_HEDGE_SHARES": (1.0, 100.0),
    # ----- RETRACE：0交叉 lead 跌破开盘前5拍最低 → maker 反向 -----
    "DRYX_RETRACE_SECONDS": (0.0, 299.0),
    "DRYX_RETRACE_OFFSET": (0.0, 0.5),
    "DRYX_RETRACE_SHARES": (1.0, 100.0),
    "DRYX_RETRACE_MIN_DROP": (0.0, 0.5),
    # ----- 晚段15交叉规则（LATE15）-----
    "DRYX_LATE15_ARM_SECONDS": (0.0, 299.0),
    "DRYX_LATE15_CROSSES": (1.0, 40.0),
    "DRYX_LATE15_PEAK_MAX": (0.1, 0.99),
    "DRYX_LATE15_HOLD_TICKS": (1.0, 60.0),
    "DRYX_LATE15_SHARES": (1.0, 100.0),
    "DRYX_LATE15_MAX_ASK": (0.01, 0.99),
    # ----- v62_36：OBRK 最小破峰幅度 -----
    "DRYX_OBRK_MIN_BREACH": (0.0, 0.20),
    # ----- v62_37：GAPCROSS 交叉门槛 + 同向去重 -----
    "DRYX_GAPCROSS_MIN_CROSSES": (0.0, 10.0),
    "DRYX_SIDE_DEDUP_SECONDS": (0.0, 60.0),
    # ----- v62_38：禁止向下摊平 -----
    "DRYX_NO_AVERAGE_DOWN": (0.0, 1.0),
    "DRYX_NO_AVERAGE_DOWN_EPS": (0.0, 0.20),
    # ===== v62_39：全量 DryX 策略参数（看板可改，下一场边界生效）=====
    # ----- LEAD 120s 追买 -----
    "DRYX_MIN_SECONDS": (0.0, 299.0),
    "DRYX_ASK_MIN": (0.50, 0.99),
    "DRYX_LEAD_TAKER_MIN_ASK": (0.0, 0.99),
    "DRYX_SHARES": (1.0, 100.0),
    "DRYX_LEAD_LOW_MAKER": (0.0, 1.0),
    "DRYX_LEAD_LOW_PRICE": (0.01, 0.99),
    "DRYX_LEAD_LOW_SHARES": (1.0, 100.0),
    "DRYX_LEAD_TAKER_ENABLED": (0.0, 1.0),
    "DRYX_RETRY_SECONDS": (0.0, 60.0),
    "DRYX_MAKER_PRICE": (0.05, 0.99),
    "DRYX_MAKER_SHARES": (1.0, 100.0),
    "DRYX_TAKER_REJECT_MAKER": (0.0, 1.0),
    "DRYX_LEAD_MA_MAKER_MIN": (0.0, 0.99),
    "DRYX_LEAD_MA_MAKER_MAX": (0.0, 0.99),
    "DRYX_LEAD_MA_REV_ENABLED": (0.0, 1.0),
    "DRYX_LEAD_MA_REV_MIN": (0.0, 0.99),
    "DRYX_LEAD_MA_REV_MAX": (0.0, 0.99),
    # ----- ZC-LATE：0 交叉末段追击（R2）-----
    "DRYX_ZC_LATE_ENABLED": (0.0, 1.0),
    "DRYX_ZC_LATE_START": (0.0, 299.0),
    "DRYX_ZC_LATE_END": (0.0, 299.0),
    "DRYX_ZC_LATE_MIN_DIFF": (0.0, 1.0),
    "DRYX_ZC_LATE_MAX_ASK": (0.01, 0.99),
    "DRYX_ZC_LATE_SHARES": (1.0, 100.0),
    "DRYX_LEAD_HEDGE_MAX_PRICE": (0.10, 0.99),
    "DRYX_LEAD_HEDGE_PRICE": (0.01, 0.90),
    "DRYX_LEAD_HEDGE_SHARES": (1.0, 100.0),
    # ----- ZERO_CROSS -----
    "DRYX_ZERO_CROSS_SECONDS": (0.0, 299.0),
    "DRYX_ZERO_CROSS_HIGH_ASK": (0.50, 0.99),
    "DRYX_ZERO_CROSS_PRICE": (0.10, 0.99),
    "DRYX_ZERO_CROSS_SHARES": (1.0, 100.0),
    "DRYX_ZERO_CROSS_HOLD_SECONDS": (0.0, 120.0),
    # ----- 启动与末段 -----
    "DRYX_WARMUP_SKIP_SECONDS": (0.0, 120.0),
    "DRYX_LATE_TAKE_MAX_ASK": (0.50, 0.99),
    "DRYX_LATE_TAKE_USD": (1.0, 50.0),
    "DRYX_MANY_CROSS_CROSSES": (0.0, 30.0),
    "DRYX_MANY_CROSS_SECONDS": (0.0, 299.0),
    "DRYX_MANY_CROSS_USD": (1.0, 50.0),
    # ----- CROSS9 / CROSS15 / CROSS20 -----
    "DRYX_CROSS9_CROSSES": (1.0, 40.0),
    "DRYX_CROSS9_SHARES": (1.0, 100.0),
    "DRYX_CROSS9_HEDGE_PRICE": (0.01, 0.90),
    "DRYX_CROSS9_HEDGE_SHARES": (1.0, 100.0),
    "DRYX_CROSS15_CROSSES": (1.0, 50.0),
    "DRYX_CROSS15_USD": (1.0, 100.0),
    "DRYX_CROSS15_DEADLINE_SECONDS": (10.0, 299.0),
    "DRYX_CROSS15_ASK_MIN": (0.01, 0.99),
    "DRYX_CROSS15_ASK_MID_MAX": (0.01, 0.99),
    "DRYX_CROSS15_ASK_HIGH_MIN": (0.01, 0.99),
    "DRYX_CROSS15_ASK_HIGH_MAX": (0.01, 0.99),
    # ----- 晚段急变 JUMP（180–238s 连续两拍 Δmid≥0.10 + ask≤0.60）-----
    "DRYX_JUMP_START": (0.0, 299.0),
    "DRYX_JUMP_END": (0.0, 300.0),
    "DRYX_JUMP_DELTA": (0.01, 0.50),
    "DRYX_JUMP_MAX_ASK": (0.01, 0.99),
    "DRYX_JUMP_MIN_CROSSES": (0.0, 100.0),
    "DRYX_JUMP_SHARES": (1.0, 100.0),
    "DRYX_EDGEJUMP_START": (0.0, 299.0),
    "DRYX_EDGEJUMP_END": (0.0, 300.0),
    "DRYX_EDGEJUMP_DELTA": (0.01, 0.60),
    "DRYX_EDGEJUMP_DELTA_MAX": (0.01, 0.60),
    "DRYX_EDGEJUMP_MAX_ASK": (0.01, 0.99),
    "DRYX_EDGEJUMP_SHARES": (1.0, 100.0),
    "DRYX_SPIKERET_START_SECONDS": (0.0, 300.0),
    "DRYX_SPIKERET_RISE_WINDOW": (1.0, 30.0),
    "DRYX_SPIKERET_RISE_MIN": (0.05, 0.90),
    "DRYX_SPIKERET_PEAK_MIN": (0.20, 0.99),
    "DRYX_SPIKERET_RETRACE_SECONDS": (1.0, 120.0),
    "DRYX_SPIKERET_RETRACE_MIN": (0.05, 0.90),
    "DRYX_SPIKERET_ASK_LO": (0.10, 0.99),
    "DRYX_SPIKERET_ASK_HI": (0.10, 0.99),
    "DRYX_SPIKERET_SHARES": (1.0, 100.0),
    "DRYX_RECOVER55_START": (0.0, 300.0),
    "DRYX_RECOVER55_END": (0.0, 300.0),
    "DRYX_RECOVER55_LOW": (0.01, 0.60),
    "DRYX_RECOVER55_HIGH": (0.10, 0.99),
    "DRYX_RECOVER55_WINDOW": (1.0, 120.0),
    "DRYX_RECOVER55_SHARES": (1.0, 100.0),
    "DRYX_HIGHREVOK_END": (0.0, 300.0),
    "DRYX_HIGHREVOK_PEAK_MIN": (0.50, 0.99),
    "DRYX_HIGHREVOK_RETRACE_MIN": (0.05, 0.80),
    "DRYX_HIGHREVOK_ASK_LO": (0.05, 0.95),
    "DRYX_HIGHREVOK_ASK_HI": (0.05, 0.99),
    "DRYX_HIGHREVOK_SHARES": (1.0, 100.0),
    "DRYX_FIRSTCROSS_LO": (0.0, 300.0),
    "DRYX_FIRSTCROSS_HI": (0.0, 300.0),
    "DRYX_FIRSTCROSS_MID_MIN": (0.30, 0.99),
    "DRYX_FIRSTCROSS_END": (0.0, 300.0),
    "DRYX_FIRSTCROSS_SHARES": (1.0, 100.0),
    "DRYX_NIGHT2159_START": (0.0, 300.0),
    "DRYX_NIGHT2159_EDGE_MIN": (0.05, 1.0),
    "DRYX_NIGHT2159_SHARES": (1.0, 100.0),
    "DRYX_NIGHT2159_STOP_LOSS_USD": (1.0, 100.0),
    "DRYX_LATE290_SECONDS": (0.0, 299.0),
    "DRYX_LATE290_END": (0.0, 300.0),
    "DRYX_LATE290_MIN_ASK": (0.01, 0.99),
    "DRYX_LATE290_MAX_ASK": (0.01, 0.99),
    "DRYX_LATE290_SHARES": (1.0, 100.0),
    "DRYX_QUIET4_QUIET_SECONDS": (0.0, 299.0),
    "DRYX_QUIET4_WINDOW_END": (0.0, 300.0),
    "DRYX_QUIET4_CROSSES": (1.0, 30.0),
    "DRYX_QUIET4_MAX_ASK": (0.01, 0.99),
    "DRYX_QUIET4_SHARES": (1.0, 100.0),
    "DRYX_CROSS20_CROSSES": (1.0, 50.0),
    "DRYX_CROSS20_SHARES": (1.0, 100.0),
    # ----- 交叉>10 + ask 历史高点≤阈值 → lead 均线峰 maker（CROSS10M）-----
    "DRYX_CROSS10M_SECONDS": (0.0, 299.0),
    "DRYX_CROSS10M_CROSSES": (1.0, 50.0),
    "DRYX_CROSS10M_ASK_HIGH_MAX": (0.10, 0.99),
    "DRYX_CROSS10M_SHARES": (5.0, 100.0),
    "DRYX_CROSS10M_CANCEL_SECONDS": (5.0, 299.0),
    "DRYX_CROSS10M_HEDGE_PRICE": (0.01, 0.90),
    "DRYX_CROSS10M_HEDGE_SHARES": (5.0, 100.0),
    # ----- 单交叉规则（ONECROSS）-----
    "DRYX_ONECROSS_ARM_SECONDS": (0.0, 299.0),
    "DRYX_ONECROSS_CROSSES": (1.0, 10.0),
    "DRYX_ONECROSS_HOLD_TICKS": (1.0, 60.0),
    "DRYX_ONECROSS_SHARES": (1.0, 100.0),
    "DRYX_ONECROSS_MIN_ASK": (0.50, 0.99),
    # ----- ZC_HEDGE -----
    "DRYX_ZC_HEDGE_MID_PRICE": (0.30, 0.95),
    "DRYX_ZC_HEDGE_MAX_PRICE": (0.30, 0.99),
    "DRYX_ZC_HEDGE_GAP_LO": (0.0, 0.50),
    "DRYX_ZC_HEDGE_GAP_HI": (0.0, 0.50),
    "DRYX_ZC_HEDGE_SHARES": (1.0, 100.0),
    # ----- BREAK05 -----
    "DRYX_BREAK05_SHARES": (1.0, 100.0),
    "DRYX_BREAK05_THRESHOLD": (0.0, 1.0),   # 已废弃（改用建仓快照最低 ask），保留可读
    # ----- MA_BREAK -----
    "DRYX_MA_BREAK_SECONDS": (0.0, 299.0),
    "DRYX_MA_BREAK_USD": (1.0, 100.0),
    "DRYX_MA_BREAK_MAX_TRADES": (1.0, 20.0),
    "DRYX_MA_BREAK_MAX_SHARES": (1.0, 200.0),
    "DRYX_MA_BREAK_HEDGE_MIN_SHARES": (1.0, 100.0),
    "DRYX_MA_BREAK_HEDGE_PRICE": (0.01, 0.90),
    "DRYX_MA_BREAK_HEDGE_SHARES": (1.0, 100.0),
    # ----- GAPCROSS -----
    "DRYX_GAPCROSS_SECONDS": (1.0, 299.0),
    "DRYX_GAPCROSS_SHARES": (1.0, 100.0),
    "DRYX_GAPCROSS_HEDGE_PRICE": (0.01, 0.90),
    "DRYX_GAPCROSS_HEDGE_SHARES": (1.0, 100.0),
    "DRYX_GAPCROSS_RETRY_MAX": (0.0, 5.0),
    "DRYX_GAPCROSS_RETRY_SECONDS": (0.5, 30.0),
    "DRYX_GAPCROSS_RETRY_MAX_ASK": (0.5, 0.99),
    "DRYX_GAPCROSS_MAKER_FALLBACK": (0.0, 1.0),
    "DRYX_GAPCROSS_MAKER_OFFSET": (0.0, 0.10),
    "DRYX_GAPCROSS_MAKER_HOLD": (1.0, 120.0),
    # ----- CROSS100B -----
    "DRYX_CROSS100B_GAP_SECONDS": (10.0, 299.0),
    "DRYX_CROSS100B_T1_MAX_SECONDS": (0.0, 299.0),
    "DRYX_CROSS100B_OLD_LEAD_MAX_ASK": (0.30, 0.99),
    "DRYX_CROSS100B_OLD_LEAD_BREACH_SECONDS": (0.0, 60.0),
    "DRYX_CROSS100B_ENTRY_MAX_ASK": (0.30, 0.99),
    "DRYX_CROSS100B_SHARES": (1.0, 100.0),
    "DRYX_CROSS100B_RETRY_MAX": (0.0, 5.0),
    "DRYX_CROSS100B_RETRY_SECONDS": (0.5, 30.0),
    "DRYX_CROSS100B_RETRY_BUMP": (0.0, 0.10),
    "DRYX_CROSS100B_RETRY_MAX_ASK": (0.30, 0.99),
    "DRYX_GAPCROSS_RETRY_BUMP": (0.0, 0.20),
    # ----- START_EDGE / EDGECROSS / LOWEDGE -----
    "DRYX_START_EDGE_SECONDS": (0.0, 120.0),
    "DRYX_START_EDGE_MIN": (0.0, 0.49),
    "DRYX_START_EDGE_SHARES": (1.0, 100.0),
    "DRYX_EDGECROSS_MIN_EDGE": (0.0, 0.49),
    "DRYX_EDGECROSS_SECONDS": (0.0, 120.0),
    "DRYX_EDGECROSS_SHARES": (1.0, 100.0),
    "DRYX_LOWEDGE_INIT_MAX": (0.0, 0.20),
    "DRYX_LOWEDGE_SECONDS": (0.0, 299.0),
    "DRYX_LOWEDGE_EDGE": (0.0, 0.49),
    "DRYX_LOWEDGE_USD": (1.0, 50.0),
    "DRYX_LOWEDGE_MAX_ASK": (0.01, 0.99),
    # ----- LATE98：末段 270s 后 lead ask<0.98 → taker lead 5 份 -----
    "DRYX_LATE98_SECONDS": (180.0, 299.0),
    "DRYX_LATE98_SECONDS2": (180.0, 299.0),
    "DRYX_LATE98_MAX_ASK": (0.5, 0.99),
    "DRYX_LATE98_SHARES": (1.0, 100.0),
    "DRYX_LATE98_SHAPE_TICKS": (1.0, 10.0),
    "DRYX_LATE98_MIN_STABLE_TICKS": (0.0, 60.0),
    "DRYX_LATE98_MIN_STABLE_SECONDS": (0.0, 120.0),
    "DRYX_LATE98_SPIKE_CHECK": (0.0, 1.0),
    "DRYX_LATE98_SPIKE_SECONDS": (2.0, 30.0),
    "DRYX_LATE98_SPIKE_MAX_RISE": (0.02, 0.9),
    # ----- 连输倍投（马丁） -----
    "DRYX_MART_MAX_MULT": (1.0, 20.0),
    "DRYX_MART_START_SHIFT": (0.0, 5.0),
    "DRYX_MART_T1_AFTER": (1.0, 20.0),
    "DRYX_MART_T2_AFTER": (1.0, 20.0),
    "DRYX_MART_T3_AFTER": (1.0, 20.0),
    "DRYX_MART_T4_AFTER": (1.0, 20.0),
    "DRYX_MART_T5_AFTER": (1.0, 20.0),
    # ----- STABLE：15s 落后方 + 15~150s 无新交叉 → 150s 后新交叉 taker 该方 5 份 -----
    "DRYX_STABLE_SECONDS": (0.0, 120.0),
    "DRYX_STABLE_LOCK_SECONDS": (60.0, 299.0),
    "DRYX_STABLE_MAX_ASK": (0.5, 0.99),
    "DRYX_STABLE_SHARES": (1.0, 100.0),
    # ----- LEADDROP：某侧 15s 内自滚动高点回落 ≥0.60 → taker 反向 5 份 -----
    "DRYX_LEADDROP_WINDOW": (5.0, 60.0),
    "DRYX_LEADDROP_DELTA": (0.10, 0.95),
    "DRYX_LEADDROP_MIN_PEAK": (0.5, 0.99),
    "DRYX_LEADDROP_MAX_ASK": (0.5, 0.99),
    "DRYX_LEADDROP_SHARES": (1.0, 100.0),
    # ----- BURST：密集交叉→沉寂→突破前高三段式 -----
    "DRYX_BURST_ARM_SECONDS": (0.0, 120.0),
    "DRYX_BURST_ARM_CROSSES": (2.0, 10.0),
    "DRYX_BURST_SETTLE_SECONDS": (60.0, 200.0),
    "DRYX_BURST_CUTOFF_SECONDS": (180.0, 299.0),
    "DRYX_BURST_BREAK_EDGE": (0.0, 0.20),
    "DRYX_BURST_BREAK_TICKS": (1.0, 30.0),
    "DRYX_BURST_MAX_ASK": (0.01, 0.99),
    "DRYX_BURST_SHARES": (1.0, 100.0),
    # ----- 开盘窄幅偏离 + 0 交叉 45s 强斜率（OPEN45）-----
    "DRYX_OPEN45_EDGE_LO": (0.0, 0.49),
    "DRYX_OPEN45_EDGE_HI": (0.0, 0.49),
    "DRYX_OPEN45_SECONDS": (0.0, 299.0),
    "DRYX_OPEN45_SLOPE_MIN": (1.0, 3.0),
    "DRYX_OPEN45_SHARES": (1.0, 100.0),
    "DRYX_OPEN45_MAX_ASK": (0.5, 0.99),
    # ----- 开盘5秒快照 + 60s lead确认（OPEN60）-----
    "DRYX_OPEN60_SNAPSHOT_SECONDS": (1.0, 30.0),
    "DRYX_OPEN60_MIN_EDGE": (0.0, 0.50),
    "DRYX_OPEN60_SECONDS": (5.0, 299.0),
    "DRYX_OPEN60_ENTRY_DEADLINE": (5.0, 300.0),
    "DRYX_OPEN60_MIN_MID": (0.50, 0.99),
    "DRYX_OPEN60_MAX_ASK": (0.01, 0.99),
    "DRYX_OPEN60_USD": (1.0, 100.0),
    # ----- 开盘20s首拍 down 领先（OPEN-DN20）-----
    "DRYX_OPEN_DN_SECONDS": (1.0, 60.0),
    "DRYX_OPEN_DN_MIN_ASK": (0.01, 0.99),
    "DRYX_OPEN_DN_SHARES": (1.0, 100.0),
    "DRYX_OPENDN69_WINDOW_SECONDS": (0.0, 60.0),
    "DRYX_OPENDN69_MIN_EDGE": (0.05, 0.50),
    "DRYX_OPENDN69_MIN_ASK": (0.50, 0.99),
    "DRYX_OPENDN69_PRICE": (0.01, 0.99),
    "DRYX_OPENDN69_SHARES": (1.0, 100.0),
    "DRYX_OPENDN69_HEDGE_PRICE": (0.01, 0.99),
    "DRYX_OPENDN69_HEDGE_SHARES": (1.0, 100.0),
    "DRYX_OPENDN69_CANCEL_SECONDS": (0.0, 120.0),
    "DRYX_OPENDN69_PAUSE_STREAK": (1, 10),
    # ----- 开盘20s内 lead 首触 edge（EARLY-EDGE）-----
    "DRYX_EARLY_EDGE_SECONDS": (1.0, 60.0),
    "DRYX_EARLY_EDGE_EDGE": (0.05, 0.50),
    "DRYX_EARLY_EDGE_SHARES": (1.0, 100.0),
    # ----- 资金与风控 -----
    "DRYX_TARGET_USD": (1.0, 100.0),
    "DRYX_DAILY_LOSS_LIMIT": (1.0, 1000.0),
}

BOOL_KEYS = (
    # ===== DryX 策略开关（看板可改，下一场边界生效）=====
    "DRYX_START_EDGE_ENABLED",
    "DRYX_EDGECROSS_ENABLED",
    "DRYX_LATE98_ENABLED",
    "DRYX_BURST_ENABLED",
    "DRYX_LOWEDGE_ENABLED",
    "DRYX_OPEN45_ENABLED",
    "DRYX_OPEN60_ENABLED",
    "DRYX_OPEN_DN_ENABLED",
    "DRYX_OPENDN69_ENABLED",
    "DRYX_EARLY_EDGE_ENABLED",
    "DRYX_LEAD_HOLD_GUARD",
    "DRYX_LEAD_HEDGE_ENABLED",
    "DRYX_ZERO_CROSS_ENABLED",
    "DRYX_ZC_HEDGE_ENABLED",
    "DRYX_GAPCROSS_ENABLED",
    "DRYX_CROSS100B_ENABLED",
    "DRYX_EBRK_ENABLED",
    "DRYX_OBRK_ENABLED",
    "DRYX_BREAK05_ENABLED",
    "DRYX_DIPBUY_ENABLED",
    "DRYX_DIPBUY_HEDGE_ENABLED",
    "DRYX_MA_BREAK_ENABLED",
    "DRYX_MA_BREAK_PRICE_GUARD",
    "DRYX_MA_BREAK_HEDGE_ENABLED",
    "DRYX_CROSS9_ENABLED",
    "DRYX_CROSS15_ENABLED",
    "DRYX_JUMP_ENABLED",
    "DRYX_EDGEJUMP_ENABLED",
    "DRYX_SPIKERET_ENABLED",
    "DRYX_RECOVER55_ENABLED",
    "DRYX_HIGHREVOK_ENABLED",
    "DRYX_FIRSTCROSS_ENABLED",
    "DRYX_NIGHT2159_ENABLED",
    "DRYX_NIGHT2159_STOP_ENABLED",
    "DRYX_LATE290_ENABLED",
    "DRYX_LATE290_IGNORE_CUTOFF",
    "DRYX_LATE290_IGNORE_SAME_SIDE",
    "DRYX_LATE290_IGNORE_DEDUP",
    "DRYX_QUIET4_ENABLED",
    "DRYX_QUIET4_IGNORE_SAME_SIDE",
    "DRYX_CROSS100B_IGNORE_SAME_SIDE",
    "DRYX_LATE98_IGNORE_SAME_SIDE",
    "DRYX_QUIET4_IGNORE_DEDUP",
    "DRYX_CROSS20_ENABLED",
    "DRYX_CROSS10M_ENABLED",
    "DRYX_ONECROSS_ENABLED",
    "DRYX_DUAL25_ENABLED",
    "DRYX_X25_HEDGE_ENABLED",
    "DRYX_RETRACE_ENABLED",
    "DRYX_LATE15_ENABLED",
    "DRYX_LATE15_IGNORE_CUTOFF",
    "DRYX_MANY_CROSS_ENABLED",
    "DRYX_MANY_CROSS_IGNORE_CUTOFF",
    "DRYX_LATE_TAKE_ENABLED",
    "DRYX_LATE_TAKE_IGNORE_CUTOFF",
    "DRYX_LATE98_ENABLED",
    "DRYX_LATE98_IGNORE_CUTOFF",
    "DRYX_LATE98_SHAPE_CHECK",
    "DRYX_MART_ENABLED",
    "DRYX_MART_GLOBAL_ENABLED",
    "DRYX_BURST_MART_ENABLED",
    "DRYX_STABLE_ENABLED",
    "DRYX_STABLE_IGNORE_CUTOFF",
    "DRYX_LEADDROP_ENABLED",
    "DRYX_LEADDROP_IGNORE_CUTOFF",
    "DRYX_SAME_SIDE_NO_ADD",
)

_mtime = None
_pending = None      # v62_39 暂存：等市场边界提交，避免场内换规则


def defaults():
    """以当前 config（含环境变量覆盖）为默认值。"""
    values = {key: float(getattr(config, key)) for key in BOUNDS}
    values.update({key: bool(getattr(config, key)) for key in BOOL_KEYS})
    return values


def read():
    """读取参数文件，缺失或损坏时回落到 config 当前值。"""
    values = defaults()
    try:
        with open(PATH, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return values, None
    for key, (low, high) in BOUNDS.items():
        try:
            value = float(data.get(key, values[key]))
        except (TypeError, ValueError):
            continue
        values[key] = min(max(value, low), high)
    for key in BOOL_KEYS:
        if key in data:
            values[key] = bool(data[key])
    return values, data.get("updated")


def validate(payload):
    """校验看板提交的参数，返回 (values, error)。"""
    values = read()[0]
    for key, (low, high) in BOUNDS.items():
        if key not in payload:
            continue
        try:
            value = float(payload[key])
        except (TypeError, ValueError):
            return None, f"{key} 必须是数字"
        if not low <= value <= high:
            return None, f"{key} 需在 {low:g}~{high:g} 之间"
        values[key] = value
    for key in BOOL_KEYS:
        if key in payload:
            values[key] = bool(payload[key])
    return values, None


def write(values):
    """原子写入参数文件，返回落盘内容。"""
    payload = {key: round(float(values[key]), 4)
               for key in BOUNDS if key in values}
    payload.update({key: bool(values[key])
                    for key in BOOL_KEYS if key in values})
    payload["updated"] = round(time.time(), 3)
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    os.replace(tmp, PATH)
    return payload


def ensure():
    """首次启动时落一份当前值，保证看板始终有可读数据。"""
    if not os.path.exists(PATH):
        write(defaults())


def _diff(values):
    """返回 values 与当前 config 的差异描述列表。"""
    changed = []
    for key, value in values.items():
        old = getattr(config, key, None)
        if old is None:
            continue
        if isinstance(value, bool):
            if bool(old) != value:
                changed.append(f"{key}:{int(bool(old))}->{int(value)}")
        else:
            if abs(float(old) - value) > 1e-9:
                changed.append(f"{key}:{float(old):g}->{value:g}")
    return changed


def refresh():
    """引擎每拍调用：文件有变化时只做暂存，等下一场边界由 commit() 落到 config。"""
    global _mtime, _pending
    try:
        mtime = os.path.getmtime(PATH)
    except OSError:
        _mtime = None
        return False
    if mtime == _mtime:
        return False
    _mtime = mtime
    values, _ = read()
    diff = _diff(values)
    if diff:
        _pending = values
        print("[params] staged（下一场生效）" + ", ".join(diff), flush=True)
    return True


def commit():
    """市场边界调用：把暂存参数落到 config 模块，返回生效的变更描述。"""
    global _pending
    if not _pending:
        return []
    values, _pending = _pending, None
    changed = []
    for key, value in values.items():
        old = getattr(config, key, None)
        if old is None:
            continue
        if isinstance(value, bool):
            if bool(old) != value:
                setattr(config, key, int(value))
                changed.append(f"{key}:{int(bool(old))}->{int(value)}")
        else:
            if abs(float(old) - value) > 1e-9:
                setattr(config, key, value)
                changed.append(f"{key}:{float(old):g}->{value:g}")
    if changed:
        print("[params] commit（本场生效）" + ", ".join(changed), flush=True)
    return changed
