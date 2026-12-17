"""bazhuAi · BTC 5 分钟市场 dry 模式配置。"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"

DRY_RUN = os.getenv("DRY_RUN", "true").lower() != "false"
TICK_SECONDS = float(os.getenv("TICK_SECONDS", "0.25"))

MARKET_SLUG_PREFIX = os.getenv("MARKET_SLUG_PREFIX", "btc-updown-5m")
GAMMA_URL = "https://gamma-api.polymarket.com/markets"
CLOB_REST = "https://clob.polymarket.com"
CLOB_WS = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
BTC_API = os.getenv("BTC_API", "https://data-api.binance.vision/api/v3/aggTrades")  # BTC 成交明细（Binance aggTrades，仅看板轨迹用，不参与下单）
BTC_WS = os.getenv("BTC_WS", "wss://data-stream.binance.vision/ws/btcusdt@trade")  # BTC 实时成交流（优先于 REST 轮询）
DRYX_BTC_TWAP_WINDOW = float(os.getenv("DRYX_BTC_TWAP_WINDOW", "60"))  # TWAP 平滑窗口（秒）
DRYX_BTC_MIN_HALF_USD = float(os.getenv("DRYX_BTC_MIN_HALF_USD", "8"))  # BTC 曲线自适应纵轴的最小半区间（USD）
DRYX_BTC_ADAPT_PAD = float(os.getenv("DRYX_BTC_ADAPT_PAD", "1.35"))    # BTC 曲线自适应纵轴留白（极值占半区间比例）

EARLY_EDGE_SECONDS = int(os.getenv("EARLY_EDGE_SECONDS", "15"))  # 前 15s 要求 edge
MAX_ENTRY_ELAPSED = int(os.getenv("MAX_ENTRY_ELAPSED", "60"))   # 最晚建仓时间
ENTRY_EDGE_ONLY = int(os.getenv("ENTRY_EDGE_ONLY", "0"))  # 1=全程要求 edge>=EDGE_MIN 才入场（无 edge 永不入，适配实盘 feed 发现延迟）；0=原逻辑（前 EARLY_EDGE_SECONDS 要求 edge，之后 fallback 买领先方）
EDGE_MIN = float(os.getenv("EDGE_MIN", "0.09"))
ENTRY_PRICE_MAX = float(os.getenv("ENTRY_PRICE_MAX", "0.62"))  # 入场 ask 上限，超过放弃建仓
REVERSAL_CONFIRM_SECONDS = float(os.getenv("REVERSAL_CONFIRM_SECONDS", "20"))  # 反转需持续低于阈值的秒数
REVERSAL_GRID_COOLDOWN = float(os.getenv("REVERSAL_GRID_COOLDOWN", "0"))  # 反转后暂停网格的秒数（0=不暂停）
REVERSAL_LEAD_SWITCH = int(os.getenv("REVERSAL_LEAD_SWITCH", "1"))  # 1=反转后 lead 切到新方向
REVERSAL_NO_GAP = int(os.getenv("REVERSAL_NO_GAP", "1"))  # 1=反转后不做 gap 补差
REVERSAL_NO_OPP_LOCK = int(os.getenv("REVERSAL_NO_OPP_LOCK", "1"))  # 1=反转后不挂反侧锁
REVERSAL_BLOCK_SAME_SIDE = int(os.getenv("REVERSAL_BLOCK_SAME_SIDE", "0"))  # 1=反转后禁止在新 lead 侧继续加仓
REVERSAL_CANCEL_SAME_SIDE_LOCKS = int(os.getenv("REVERSAL_CANCEL_SAME_SIDE_LOCKS", "0"))  # 1=反转时撤掉新方向上的旧低价锁（已变成同向追跌单）
REVERSAL_PRICE_GUARD = int(os.getenv("REVERSAL_PRICE_GUARD", "0"))  # 1=反转成交价高于上限则放弃反转
REVERSAL_MAX_PRICE = float(os.getenv("REVERSAL_MAX_PRICE", "0.60"))  # 允许执行反转的最高买价
LAG_GUARD_MID = float(os.getenv("LAG_GUARD_MID", "0.75"))  # 领先方 mid 达到该值后禁止买入落后方
PAIR_RECONCILE_SECONDS = float(os.getenv("PAIR_RECONCILE_SECONDS", "0"))  # 单腿成交后另一腿的宽限秒数；0=永不撤单/补扫（保留挂着等成交）；>0=超时后补扫或放弃
PAIR_RECONCILE_SLIP = float(os.getenv("PAIR_RECONCILE_SLIP", "0.03"))  # 距挂单价多少以内才愿意 taker 补扫（仅 PAIR_RECONCILE_SECONDS>0 时生效）
FIRST_SHARES = float(os.getenv("FIRST_SHARES", "20"))  # 首笔建仓
SHARES = float(os.getenv("SHARES", "10"))              # 后续每次 taker / 锁单
MIN_ORDER_SHARES = int(os.getenv("MIN_ORDER_SHARES", "5"))
MIN_ORDER_NOTIONAL = float(os.getenv("MIN_ORDER_NOTIONAL", "1.0"))
LOW_PRICE_THRESHOLD = float(os.getenv("LOW_PRICE_THRESHOLD", "0.20"))
TAKER_FEE_RATE = float(os.getenv("TAKER_FEE_RATE", "0.05"))  # 每份 0.05*p*(1-p)
MAX_SPREAD = float(os.getenv("MAX_SPREAD", "0.10"))  # 买卖价差超过此值不建仓

TREND_MAKER_OFFSET = float(os.getenv("TREND_MAKER_OFFSET", "0.02"))  # 趋势侧 maker=ask-0.02
LOCK_OFFSET = float(os.getenv("LOCK_OFFSET", "0.04"))      # 趋势反侧 maker=1-ask-0.04
REVERSAL_LOCK_EXTRA = float(os.getenv("REVERSAL_LOCK_EXTRA", "0.05"))  # 反转后反侧锁单再让出的空间
REVERSAL_OPP_LOCK_MAX = float(os.getenv("REVERSAL_OPP_LOCK_MAX", "0.80"))  # 反转后趋势腿达到该价即暂停反侧锁单
REVERSAL_PCT = float(os.getenv("REVERSAL_PCT", "0.05"))    # 首次反转回撤
GRID_PCT = float(os.getenv("GRID_PCT", "0.10"))            # 顺势加仓涨幅
THETA = float(os.getenv("THETA", "0.85"))                  # 触顶停手价
STOP_LOCK_PRICE = float(os.getenv("STOP_LOCK_PRICE", "0.05"))   # 停手对冲挂单价
STOP_LOCK_SHARES = float(os.getenv("STOP_LOCK_SHARES", "20"))   # 停手对冲份数
FINAL_PRICE_MAX = float(os.getenv("FINAL_PRICE_MAX", "0.99"))   # 触顶最后一笔的买入价上限
PROFIT_TARGET = float(os.getenv("PROFIT_TARGET", "0"))          # 浮盈达到该金额即撤单强平，0=关闭
TAKE_PROFIT_MIN_SHARES = float(os.getenv("TAKE_PROFIT_MIN_SHARES", "0"))  # 止盈持仓门槛：双边总股数>=该值才触发止盈，0=不设门槛（轻仓让利润奔跑）
STOP_CANCEL_LOCKS = int(os.getenv("STOP_CANCEL_LOCKS", "1"))    # 1=触顶停手时撤销全部未成交挂单
STOP_CANCEL_LAGGING = int(os.getenv("STOP_CANCEL_LAGGING", "0"))  # 1=触顶停手只撤落后方挂单
STOP_DELAY_CLOSE = int(os.getenv("STOP_DELAY_CLOSE", "0"))  # 1=触顶不立即强平，保留 entry_lock 继续在低位接反侧，延迟到结算/达双侧浮盈阈值再落袋
STOP_DELAY_LOCK_PROFIT = float(os.getenv("STOP_DELAY_LOCK_PROFIT", "0"))  # >0=延迟期间双侧结算浮盈(min股数-cost)达该值且按买一价可盈利时强平落袋；0=纯持有到结算
STOP_DRAWDOWN_EXIT_ENABLED = int(os.getenv("STOP_DRAWDOWN_EXIT_ENABLED", "0"))  # 1=停手后重仓腿自峰值回撤达标即按买一价撤腿
STOP_DRAWDOWN_PCT = float(os.getenv("STOP_DRAWDOWN_PCT", "0.10"))  # 停手后回撤阈值（价格绝对值，如 0.10=10美分）
STOP_FINAL_ADD_GUARD = int(os.getenv("STOP_FINAL_ADD_GUARD", "0"))  # 1=触顶最后一笔加仓受价格上限约束
STOP_FINAL_ADD_MAX_PRICE = float(os.getenv("STOP_FINAL_ADD_MAX_PRICE", "0.75"))  # 最后一笔允许的最高买价
STOP_EXIT_CANCEL_LOCKS = int(os.getenv("STOP_EXIT_CANCEL_LOCKS", "0"))  # 1=停手/回撤离场时撤掉所有剩余低价锁，避免崩盘途中接刀
STOP_PROTECTIVE_KEEP_LEAD_LOCKS = int(os.getenv("STOP_PROTECTIVE_KEEP_LEAD_LOCKS", "1"))  # 1=lead触边停手时，若整单亏损且lead腿数落后，保留lead侧maker低吸单 并 撤opp侧maker单（避免opp腿数继续增加扩大亏损）
STOP_REBALANCE_MAX_PRICE = float(os.getenv("STOP_REBALANCE_MAX_PRICE", "0.85"))  # protective停手后补腿：lead ask<=此价则taker补，否则maker挂此价
STOP_DEAD_LEG_EXIT = int(os.getenv("STOP_DEAD_LEG_EXIT", "0"))  # 1=停手瞬间按买一价平掉已无救的重仓腿
STOP_DEAD_LEG_PRICE = float(os.getenv("STOP_DEAD_LEG_PRICE", "0.20"))  # 重仓腿 mid 低于该值视为无救
ENTRY_STOP_ENABLED = int(os.getenv("ENTRY_STOP_ENABLED", "0"))  # 1=入场后持仓侧跌破触发价即离场
ENTRY_STOP_SHADOW = int(os.getenv("ENTRY_STOP_SHADOW", "1"))  # 1=影子模式，只记录不卖出
ENTRY_STOP_TRIGGER = float(os.getenv("ENTRY_STOP_TRIGGER", "0.45"))  # 持仓侧 mid 触发止损的价格
ENTRY_STOP_MIN_ELAPSED = float(os.getenv("ENTRY_STOP_MIN_ELAPSED", "60"))  # 最短持有秒数，避免开盘毛刺
LATE_ENTRY_ENABLED = int(os.getenv("LATE_ENTRY_ENABLED", "0"))  # 1=60s 未入场后允许高 edge 补入场
LATE_ENTRY_EDGE = float(os.getenv("LATE_ENTRY_EDGE", "0.20"))  # 补入场要求的最小 edge
LATE_ENTRY_SHARES = float(os.getenv("LATE_ENTRY_SHARES", "10"))  # 补入场份数
LATE_ENTRY_MAX_PRICE = float(os.getenv("LATE_ENTRY_MAX_PRICE", "0.90"))  # 补入场允许的最高买价（高 edge 必然高价格）
LOCK_DYNAMIC_THRESHOLD = float(os.getenv("LOCK_DYNAMIC_THRESHOLD", "0.70"))  # 入场价高于此值时锁单改挂 (1-价)/2 单腿
MIN_BUY_PRICE = float(os.getenv("MIN_BUY_PRICE", "0.05"))  # 买入价低于此值时按此价买入
FIXED_LOCKS = tuple(float(x) for x in
                    os.getenv("FIXED_LOCKS", "0.22,0.09").split(",") if x.strip())
REVERSAL_SHARES = float(os.getenv("REVERSAL_SHARES", "30"))  # 反转对冲份数（首笔 1.5 倍）

# DryX 领先方追买策略
DRYX_MIN_SECONDS = float(os.getenv("DRYX_MIN_SECONDS", "120"))  # 锚点（末次交叉或开盘）后最短等待秒数
DRYX_ASK_MIN = float(os.getenv("DRYX_ASK_MIN", "0.85"))         # 领先方 ask 达到该值才 take
DRYX_LEAD_TAKER_MIN_ASK = float(os.getenv("DRYX_LEAD_TAKER_MIN_ASK", "0.90"))  # LEAD taker 价格下限（0.85~0.90 档历史 86 笔胜率 80%、净亏 $27，抬高下限过滤；0=关闭）
DRYX_SHARES = float(os.getenv("DRYX_SHARES", "5"))              # 每次 take 份数
# LEAD 低吸：不再追高 taker，改为在 lead 侧挂便宜 maker，只在假摔砸价时成交
#   实测（19 天、631 场触发）：0.45–0.80 各档全部负期望，假摔多为真反转 → 默认关闭
DRYX_LEAD_LOW_MAKER = int(os.getenv("DRYX_LEAD_LOW_MAKER", "0"))      # 1=开启低吸 maker
DRYX_LEAD_LOW_PRICE = float(os.getenv("DRYX_LEAD_LOW_PRICE", "0.55"))  # 低吸挂单价
DRYX_LEAD_LOW_SHARES = float(os.getenv("DRYX_LEAD_LOW_SHARES", "5"))   # 低吸份数
# LEAD 追高 taker 总开关（实测全量 389 笔 −$46.78、ROI −2.6%，默认关闭）
DRYX_LEAD_TAKER_ENABLED = int(os.getenv("DRYX_LEAD_TAKER_ENABLED", "0"))
# 手工下单（看板盘口按钮）：maker 固定份数（现价-0.01）/ taker 固定美元（市价）
DRYX_MANUAL_ENABLED = int(os.getenv("DRYX_MANUAL_ENABLED", "1"))
DRYX_MANUAL_MAKER_SHARES = float(os.getenv("DRYX_MANUAL_MAKER_SHARES", "5"))
DRYX_MANUAL_TAKER_USD = float(os.getenv("DRYX_MANUAL_TAKER_USD", "1.0"))
DRYX_MANUAL_LOW_ASK = float(os.getenv("DRYX_MANUAL_LOW_ASK", "0.05"))  # 挂单价低于该值时改用低档份数
DRYX_MANUAL_MAKER_SHARES_LOW = float(os.getenv("DRYX_MANUAL_MAKER_SHARES_LOW", "10"))
DRYX_RETRY_SECONDS = float(os.getenv("DRYX_RETRY_SECONDS", "2"))  # 下单失败后的重试冷却秒数（未成交不锁死本场）
DRYX_LEAD_HOLD_GUARD = int(os.getenv("DRYX_LEAD_HOLD_GUARD", "1"))  # 120s 追买前检查：lead 方已有仓位则不动作（防高位加仓，0=恢复旧行为）
DRYX_MAKER_PRICE = float(os.getenv("DRYX_MAKER_PRICE", "0.95"))    # taker 被拒后改挂 maker 的委托价
DRYX_MAKER_SHARES = float(os.getenv("DRYX_MAKER_SHARES", "5"))     # maker 委托份数
# taker 被拒后是否补挂 0.95 maker（0=不挂：实测 10 笔胜率 90% < 95% 保本线，负期望）
DRYX_TAKER_REJECT_MAKER = int(os.getenv("DRYX_TAKER_REJECT_MAKER", "0"))
# LEAD-MA maker 允许挂出的价格带（实测 0.80–0.85 档胜率 90% 高于保本线；0.70–0.80 档仅 28.6%）
DRYX_LEAD_MA_MAKER_MIN = float(os.getenv("DRYX_LEAD_MA_MAKER_MIN", "0.80"))
DRYX_LEAD_MA_MAKER_MAX = float(os.getenv("DRYX_LEAD_MA_MAKER_MAX", "0.85"))
# LEAD-MA-REV：lead 方 ask 峰值（向下取整到分）落在该区间时，taker 买 lead 方
# （基础份数 DRYX_SHARES=5，沿用通用最小下单/倍投规则；与均线峰值无关，也不要求当前 ask≥0.85）
DRYX_LEAD_MA_REV_ENABLED = int(os.getenv("DRYX_LEAD_MA_REV_ENABLED", "1"))
DRYX_LEAD_MA_REV_MIN = float(os.getenv("DRYX_LEAD_MA_REV_MIN", "0.70"))
DRYX_LEAD_MA_REV_MAX = float(os.getenv("DRYX_LEAD_MA_REV_MAX", "0.76"))
DRYX_LEAD_MA_REV_PRICE_TOL = float(os.getenv("DRYX_LEAD_MA_REV_PRICE_TOL", "0.02"))  # 现价需贴近峰值价的容差（防接飞刀）
DRYX_LEAD_MA_REV_SLIP = float(os.getenv("DRYX_LEAD_MA_REV_SLIP", "0.05"))  # 本规则独立滑点上限（FAK 拒单率 80%）
# 120s 追买（前有交叉）成交均价 ≤ 阈值时，反向挂便宜 maker 对冲
DRYX_LEAD_HEDGE_ENABLED = int(os.getenv("DRYX_LEAD_HEDGE_ENABLED", "1"))
DRYX_LEAD_HEDGE_MAX_PRICE = float(os.getenv("DRYX_LEAD_HEDGE_MAX_PRICE", "0.90"))  # 追买成交均价 ≤ 该值才挂
DRYX_LEAD_HEDGE_PRICE = float(os.getenv("DRYX_LEAD_HEDGE_PRICE", "0.05"))          # 反向 maker 挂单价
DRYX_LEAD_HEDGE_SHARES = float(os.getenv("DRYX_LEAD_HEDGE_SHARES", "5"))           # 反向 maker 份数
DRYX_ZERO_CROSS_ENABLED = int(os.getenv("DRYX_ZERO_CROSS_ENABLED", "1"))       # 0 交叉强趋势挂单开关
DRYX_ZERO_CROSS_SECONDS = float(os.getenv("DRYX_ZERO_CROSS_SECONDS", "240"))  # 开盘后最少等待秒数
DRYX_ZERO_CROSS_HIGH_ASK = float(os.getenv("DRYX_ZERO_CROSS_HIGH_ASK", "0.95"))  # 历史前高必须大于该值
DRYX_ZERO_CROSS_PRICE = float(os.getenv("DRYX_ZERO_CROSS_PRICE", "0.95"))     # 领先方 maker 挂单价
DRYX_ZERO_CROSS_SHARES = float(os.getenv("DRYX_ZERO_CROSS_SHARES", "5"))      # 领先方 maker 份数
DRYX_ZERO_CROSS_HOLD_SECONDS = float(os.getenv("DRYX_ZERO_CROSS_HOLD_SECONDS", "15"))  # 挂单保留秒数，超时未成交即撤单终止
DRYX_WARMUP_SKIP_SECONDS = float(os.getenv("DRYX_WARMUP_SKIP_SECONDS", "30"))  # 启动保护：半场启动(elapsed超此值)的市场只观察不下单
DRYX_LATE_TAKE_ENABLED = int(os.getenv("DRYX_LATE_TAKE_ENABLED", "1"))        # 末段无建仓补单开关
DRYX_LATE_TAKE_SECONDS = float(os.getenv("DRYX_LATE_TAKE_SECONDS", "285"))    # 该秒数后开始补单
DRYX_LATE_TAKE_MAX_ASK = float(os.getenv("DRYX_LATE_TAKE_MAX_ASK", "0.95"))   # 领先方 ask 必须低于该值
DRYX_LATE_TAKE_USD = float(os.getenv("DRYX_LATE_TAKE_USD", "1.0"))            # 补单预算（taker 最低 $1）
DRYX_MANY_CROSS_ENABLED = int(os.getenv("DRYX_MANY_CROSS_ENABLED", "0"))      # 0=停用（回测 -3.64 / ROI -13.5%）
DRYX_MANY_CROSS_CROSSES = int(os.getenv("DRYX_MANY_CROSS_CROSSES", "10"))     # 交叉次数 ≥ 该值才触发
DRYX_MANY_CROSS_SECONDS = float(os.getenv("DRYX_MANY_CROSS_SECONDS", "290"))  # 该秒数后开始下单
DRYX_MANY_CROSS_USD = float(os.getenv("DRYX_MANY_CROSS_USD", "1.0"))          # taker 预算（最低 $1）
# 晚段补单/多交叉本身就是 285s/290s 触发，默认豁免 240s 末段禁开仓，否则永远不会下单
DRYX_LATE_TAKE_IGNORE_CUTOFF = int(os.getenv("DRYX_LATE_TAKE_IGNORE_CUTOFF", "1"))    # 1=豁免 240s 末段禁开仓
DRYX_MANY_CROSS_IGNORE_CUTOFF = int(os.getenv("DRYX_MANY_CROSS_IGNORE_CUTOFF", "1"))  # 1=豁免 240s 末段禁开仓
# 末段追击 LATE98：270s 后 lead 侧 0 份、且 lead ask < 0.98 → taker lead 5 份（吃确定性，一局一次）
DRYX_LATE98_ENABLED = int(os.getenv("DRYX_LATE98_ENABLED", "1"))
DRYX_LATE98_SECONDS = float(os.getenv("DRYX_LATE98_SECONDS", "270"))          # 第一段：该秒数后开始监测
DRYX_LATE98_SECONDS2 = float(os.getenv("DRYX_LATE98_SECONDS2", "285"))        # 第二段：该秒数后再追一次（末段共 2 次 taker）
DRYX_LATE98_MAX_ASK = float(os.getenv("DRYX_LATE98_MAX_ASK", "0.80"))         # lead ask 必须 ≤ 该值（高价无赔率）
DRYX_LATE98_SHARES = float(os.getenv("DRYX_LATE98_SHARES", "5"))              # taker 份数
DRYX_LATE98_SHAPE_CHECK = int(os.getenv("DRYX_LATE98_SHAPE_CHECK", "1"))      # 1=该侧正在下跌（mid 低于前 N 拍最低）则不追
DRYX_LATE98_SHAPE_TICKS = int(os.getenv("DRYX_LATE98_SHAPE_TICKS", "3"))      # 形态过滤对比拍数
DRYX_LATE98_MIN_STABLE_TICKS = int(os.getenv("DRYX_LATE98_MIN_STABLE_TICKS", "0"))  # 已弃用（tick 速率不稳定），改用下面的秒数阈值
DRYX_LATE98_MIN_STABLE_SECONDS = float(os.getenv("DRYX_LATE98_MIN_STABLE_SECONDS", "3"))  # lead 方向需连续稳定秒数（0=关闭）
DRYX_LATE98_SPIKE_CHECK = int(os.getenv("DRYX_LATE98_SPIKE_CHECK", "1"))          # 1=尖峰过滤：该侧最近 N 秒急涨则不追
DRYX_LATE98_SPIKE_SECONDS = int(os.getenv("DRYX_LATE98_SPIKE_SECONDS", "2"))      # 尖峰观察窗口（秒）
DRYX_LATE98_SPIKE_MAX_RISE = float(os.getenv("DRYX_LATE98_SPIKE_MAX_RISE", "0.30"))  # 窗口内涨幅上限（超过视为诱多）
# 连输倍投（马丁）：其他规则按北京时段阈值放大入场与对冲腿份数，赢一场归零
#   08-12 连输 3 场后第 4 场 x2；12-16 连输 2 场后 x2；16-20 连输 4 场后 x2；
#   20-24 连输 5 场后 x2；00-08 连输 4 场后 x2；无持仓空场不计入连输
# BURST / EDGECROSS 特例：各按自身连输，输1场后下一场x2、连输2场后x3，以此类推；赢/平归零，未触发场跳过，不套用全局倍率上限
# CROSS20 特例：自身输1场仍x1，连输2场后下一场x2、连输3场后x3，以此类推；赢/平归零，未触发场跳过，不套用全局倍率上限
DRYX_MART_ENABLED = int(os.getenv("DRYX_MART_ENABLED", "0"))                # 默认关闭，需看板手动开启
DRYX_MART_MAX_MULT = float(os.getenv("DRYX_MART_MAX_MULT", "8"))            # 其他规则倍率上限（BURST 独立递增）
# 起倍连输场数统一后移 N 场（1=原“输1场起倍”改为“输2场起倍”，0=恢复原口径）
DRYX_MART_START_SHIFT = int(os.getenv("DRYX_MART_START_SHIFT", "1"))
# 全局连输倍投开关：0=暂停全局倍投，仅保留规则自身连输倍投（独立规则不受影响）
DRYX_MART_GLOBAL_ENABLED = int(os.getenv("DRYX_MART_GLOBAL_ENABLED", "0"))
# dryx_burst 自身连输倍投开关（0=恒 1 倍，不影响其他规则）
DRYX_BURST_MART_ENABLED = int(os.getenv("DRYX_BURST_MART_ENABLED", "0"))
DRYX_MART_T1_AFTER = int(os.getenv("DRYX_MART_T1_AFTER", "3"))              # 08-12 起倍连输场次
DRYX_MART_T2_AFTER = int(os.getenv("DRYX_MART_T2_AFTER", "2"))              # 12-16
DRYX_MART_T3_AFTER = int(os.getenv("DRYX_MART_T3_AFTER", "4"))              # 16-20
DRYX_MART_T4_AFTER = int(os.getenv("DRYX_MART_T4_AFTER", "5"))              # 20-24
DRYX_MART_T5_AFTER = int(os.getenv("DRYX_MART_T5_AFTER", "4"))              # 00-08
DRYX_LATE98_IGNORE_CUTOFF = int(os.getenv("DRYX_LATE98_IGNORE_CUTOFF", "1"))  # 1=豁免 240s 末段禁开仓
DRYX_LATE98_IGNORE_SAME_SIDE = int(os.getenv("DRYX_LATE98_IGNORE_SAME_SIDE", "0"))  # 1=豁免跨规则同侧禁加仓
# 0 交叉末段追击 ZC-LATE（R2 回测：210-270s、0交叉、领先幅度≥0.60、lead ask≤0.90）
DRYX_ZC_LATE_ENABLED = int(os.getenv("DRYX_ZC_LATE_ENABLED", "0"))   # 0=停用（回测 -14.11）
DRYX_ZC_LATE_START = float(os.getenv("DRYX_ZC_LATE_START", "210"))            # 最早判定秒数
DRYX_ZC_LATE_END = float(os.getenv("DRYX_ZC_LATE_END", "270"))                # 最晚判定秒数
DRYX_ZC_LATE_MIN_DIFF = float(os.getenv("DRYX_ZC_LATE_MIN_DIFF", "0.60"))     # 领先幅度 up-down 下限
DRYX_ZC_LATE_MAX_ASK = float(os.getenv("DRYX_ZC_LATE_MAX_ASK", "0.90"))       # lead ask 上限（赔率保护）
DRYX_ZC_LATE_SHARES = float(os.getenv("DRYX_ZC_LATE_SHARES", "5"))            # taker 份数
DRYX_ZC_LATE_IGNORE_CUTOFF = int(os.getenv("DRYX_ZC_LATE_IGNORE_CUTOFF", "1"))  # 1=豁免 240s 末段禁开仓
# 稳定单边晚段反转 STABLE：15s 时的落后方，若 [15s,150s) 期间始终没有新交叉 → 150s 后出现新交叉即 taker 5 份
DRYX_STABLE_ENABLED = int(os.getenv("DRYX_STABLE_ENABLED", "1"))
DRYX_STABLE_SECONDS = float(os.getenv("DRYX_STABLE_SECONDS", "15"))          # 快照起点：该秒数时记录落后方与交叉数
DRYX_STABLE_LOCK_SECONDS = float(os.getenv("DRYX_STABLE_LOCK_SECONDS", "150"))  # 无交叉窗口终点，也是触发起点
DRYX_STABLE_MAX_ASK = float(os.getenv("DRYX_STABLE_MAX_ASK", "0.85"))         # 触发时 ask 上限
DRYX_STABLE_SHARES = float(os.getenv("DRYX_STABLE_SHARES", "5"))              # taker 份数
DRYX_STABLE_IGNORE_CUTOFF = int(os.getenv("DRYX_STABLE_IGNORE_CUTOFF", "0"))  # 0=受 240s 末段禁开仓约束
# lead 崩跌 LEADDROP：某一侧在最近 N 秒内从滚动高点回落 ≥ 阈值 → taker 反向 5 份
DRYX_LEADDROP_ENABLED = int(os.getenv("DRYX_LEADDROP_ENABLED", "0"))
DRYX_LEADDROP_WINDOW = float(os.getenv("DRYX_LEADDROP_WINDOW", "15"))        # 滚动窗口秒数
DRYX_LEADDROP_DELTA = float(os.getenv("DRYX_LEADDROP_DELTA", "0.60"))        # 峰谷落差门槛（mid）
DRYX_LEADDROP_MIN_PEAK = float(os.getenv("DRYX_LEADDROP_MIN_PEAK", "0.60"))  # 该侧窗口内最高 mid 须 ≥ 该值
DRYX_LEADDROP_MAX_ASK = float(os.getenv("DRYX_LEADDROP_MAX_ASK", "0.75"))    # 反向侧 ask 上限（防追高）
DRYX_LEADDROP_SHARES = float(os.getenv("DRYX_LEADDROP_SHARES", "5"))         # taker 份数
DRYX_LEADDROP_IGNORE_CUTOFF = int(os.getenv("DRYX_LEADDROP_IGNORE_CUTOFF", "1"))  # 1=豁免 240s 末段禁开仓
# G-SHORT 倒V冲高失败反手做空：某侧 mid 冲高至 [PEAK_MIN, PEAK_MAX] 后，20s 内回落 >= DROP 且当前 mid <= KEEP_MIN，
# 确认倒V形态 → 反向 taker 买入。连输 3 场暂停 1 小时。
DRYX_GSHORT_ENABLED = int(os.getenv("DRYX_GSHORT_ENABLED", "0"))                # 默认关闭，先 dry-run 验证
DRYX_GSHORT_PEAK_MIN = float(os.getenv("DRYX_GSHORT_PEAK_MIN", "0.70"))          # 峰值下限（mid）
DRYX_GSHORT_PEAK_MAX = float(os.getenv("DRYX_GSHORT_PEAK_MAX", "0.90"))          # 峰值上限（mid）
DRYX_GSHORT_DROP = float(os.getenv("DRYX_GSHORT_DROP", "0.10"))                  # 从峰值回落幅度
DRYX_GSHORT_DROP_SECONDS = float(os.getenv("DRYX_GSHORT_DROP_SECONDS", "20"))    # 回落时间窗口（滚动）
DRYX_GSHORT_KEEP_MIN = float(os.getenv("DRYX_GSHORT_KEEP_MIN", "0.65"))          # 确认条件：跌后 mid <= 该值
DRYX_GSHORT_MAX_SECONDS = float(os.getenv("DRYX_GSHORT_MAX_SECONDS", "180"))     # 只在前 N 秒内触发
DRYX_GSHORT_MIN_PRICE = float(os.getenv("DRYX_GSHORT_MIN_PRICE", "0.25"))        # 反向买入最低价格
DRYX_GSHORT_SHARES = float(os.getenv("DRYX_GSHORT_SHARES", "2"))                 # 初始 taker 份数
DRYX_GSHORT_EXCLUDE_HOURS = [int(x) for x in os.getenv("DRYX_GSHORT_EXCLUDE_HOURS", "18").split(",") if x]  # 北京小时排除
DRYX_GSHORT_LOSS_STREAK = int(os.getenv("DRYX_GSHORT_LOSS_STREAK", "3"))         # 连输几场触发暂停
DRYX_GSHORT_PAUSE_HOURS = float(os.getenv("DRYX_GSHORT_PAUSE_HOURS", "1"))       # 暂停时长（小时）
DRYX_GSHORT_APPLY_MULT = int(os.getenv("DRYX_GSHORT_APPLY_MULT", "0"))           # 0=不倍投
# 平台维护/断流保护：盘口两侧 bid/ask/数量完全不动超过 N 秒 → 判为行情冻结（Polymarket 维护），
# 本场不再开仓，结算结果标记 invalid 且不计入今日盈亏与连输/连赢统计。
DRYX_FROZEN_GUARD = int(os.getenv("DRYX_FROZEN_GUARD", "1"))                     # 1=启用
DRYX_FROZEN_MAX_SECONDS = float(os.getenv("DRYX_FROZEN_MAX_SECONDS", "120"))     # 冻结判定秒数
# 平台维护查询：每场开始查一次 status.polymarket.com，维护中则整场不开仓且不计数
DRYX_STATUS_CHECK = int(os.getenv("DRYX_STATUS_CHECK", "1"))                     # 1=启用
DRYX_STATUS_URL = os.getenv("DRYX_STATUS_URL", "https://status.polymarket.com/summary.json")
DRYX_STATUS_TIMEOUT = float(os.getenv("DRYX_STATUS_TIMEOUT", "4"))               # 请求超时（秒）
# 公允定价 P_side 的 Platt 校准（fair_calib.py 拟合；只作用于买入方向，p_up 保持原始）
DRYX_FAIR_CAL_ENABLED = int(os.getenv("DRYX_FAIR_CAL_ENABLED", "1"))
DRYX_FAIR_CAL_A = float(os.getenv("DRYX_FAIR_CAL_A", "0.598938"))
DRYX_FAIR_CAL_B = float(os.getenv("DRYX_FAIR_CAL_B", "0.816655"))
# 全局时段跳过（北京开盘小时）：回测 01/07/17/18/20 合计 -49.15，加 00/04/08/15 合计 -75.48，整场不交易
DRYX_GLOBAL_SKIP_HOURS = [int(x) for x in os.getenv("DRYX_GLOBAL_SKIP_HOURS", "0,1,4,7,8,15,17,18,20").split(",") if x.strip()]
# 预测单 FORECAST150S：看板「预测」卡片 t=150s 的看多/看空 → taker $1 该方向
DRYX_FORECAST150S_ENABLED = int(os.getenv("DRYX_FORECAST150S_ENABLED", "1"))     # 1=启用
DRYX_FORECAST150S_NOTIONAL = float(os.getenv("DRYX_FORECAST150S_NOTIONAL", "1"))  # 中档单笔名义金额（美元）
DRYX_FORECAST150S_STRONG_PCT = float(os.getenv("DRYX_FORECAST150S_STRONG_PCT", "0.3"))  # ≥该涨跌幅 → taker 5 份
DRYX_FORECAST150S_WEAK_PCT = float(os.getenv("DRYX_FORECAST150S_WEAK_PCT", "0.1"))      # ≥该涨跌幅 → taker $1
DRYX_FORECAST150S_STRONG_SHARES = float(os.getenv("DRYX_FORECAST150S_STRONG_SHARES", "5"))
DRYX_FORECAST150S_TAKER_MAX_ASK = float(os.getenv("DRYX_FORECAST150S_TAKER_MAX_ASK", "0.9"))  # 中档护栏：该侧 ask 高于此值不下单
DRYX_FORECAST150S_RETRY_MAX = int(os.getenv("DRYX_FORECAST150S_RETRY_MAX", "2"))           # 下单失败后的最大重试次数
DRYX_FORECAST150S_RETRY_SECONDS = float(os.getenv("DRYX_FORECAST150S_RETRY_SECONDS", "2"))  # 失败后重试冷却秒数
DRYX_FORECAST150S_IGNORE_CUTOFF = int(os.getenv("DRYX_FORECAST150S_IGNORE_CUTOFF", "1"))  # 1=预测单豁免 240s 末段禁开仓
# 预测单唯一开仓逻辑：60–290s 逐 10s 预测首次出现模型门控 TRADE → 立即 taker 预测方向 5 份（失败共尝试 3 次）
# 若 145s 前没有 TRADE，则从 150s 起连续三次 agreement 时 taker 5 份该 agreement 的预测方向（成交本场即止）
DRYX_FORECAST_EARLY_ENABLED = int(os.getenv("DRYX_FORECAST_EARLY_ENABLED", "1"))
# 预测单允许开仓的最大 elapsed（秒）：覆盖 290s 档及下单/重试完成时间
DRYX_FORECAST_EARLY_CATCHUP_SECONDS = float(os.getenv("DRYX_FORECAST_EARLY_CATCHUP_SECONDS", "296"))
DRYX_FORECAST_ONLY = int(os.getenv("DRYX_FORECAST_ONLY", "1"))                   # 1=预测单独占（仅预测单 + EXTRA 放行规则，其它规则静默）
# 预测单独占模式下额外放行的规则（逗号分隔：stable,edgecross,cross100b,cross20）
# 这些规则仍受各自暂停时段与全局禁行时段约束
DRYX_FORECAST_EXTRA_RULES = [x.strip().lower() for x in os.getenv(
    "DRYX_FORECAST_EXTRA_RULES", "stable,edgecross,cross100b,cross20").split(",") if x.strip()]
# 双开窗口规则 DUAL25：135s 内任意 25s 窗口 ≥5 次交叉 → Up/Down 同时挂 maker 0.18 ×5
DRYX_DUAL25_ENABLED = int(os.getenv("DRYX_DUAL25_ENABLED", "1"))
DRYX_DUAL25_MAX_SECONDS = float(os.getenv("DRYX_DUAL25_MAX_SECONDS", "135"))  # 只在开盘该秒数内监测
DRYX_DUAL25_WINDOW = float(os.getenv("DRYX_DUAL25_WINDOW", "25"))             # 滚动窗口秒数
DRYX_DUAL25_CROSSES = int(os.getenv("DRYX_DUAL25_CROSSES", "5"))              # 窗口内交叉次数门槛
DRYX_DUAL25_PRICE = float(os.getenv("DRYX_DUAL25_PRICE", "0.18"))             # 两侧 maker 挂单价
DRYX_DUAL25_SHARES = float(os.getenv("DRYX_DUAL25_SHARES", "5"))              # 每侧份数
DRYX_DUAL25_CANCEL_SECONDS = float(os.getenv("DRYX_DUAL25_CANCEL_SECONDS", "60"))  # 触发交叉后该秒数内未成交撤单（0=不撤）
# DUAL25 对冲切换：一侧 0.18 成交后，撤掉另一侧 0.18 挂单，改挂本侧高价 maker 完成对冲
# 成本 0.18 + 0.75 = 0.93，结算必回 1.00 → 每份锁 0.07（5 份 = $0.35）
DRYX_X25_HEDGE_ENABLED = int(os.getenv("DRYX_X25_HEDGE_ENABLED", "1"))
DRYX_X25_HEDGE_PRICE = float(os.getenv("DRYX_X25_HEDGE_PRICE", "0.75"))       # 对冲侧 maker 挂单价
DRYX_X25_HEDGE_SHARES = float(os.getenv("DRYX_X25_HEDGE_SHARES", "5"))        # 对冲份数
# RETRACE：开盘 N 秒后仍 0 交叉，若当前 lead ask 跌破「开盘前5拍最低 lead ask」，
# 则在反方向挂 maker（价 = 1 - lead_ask - OFFSET）× SHARES，一局一次，失败冷却重试
DRYX_RETRACE_ENABLED = int(os.getenv("DRYX_RETRACE_ENABLED", "1"))
DRYX_RETRACE_SECONDS = float(os.getenv("DRYX_RETRACE_SECONDS", "135"))        # 最早触发秒数
DRYX_RETRACE_OFFSET = float(os.getenv("DRYX_RETRACE_OFFSET", "0.02"))         # 挂单价 = 1 - lead_ask - offset
DRYX_RETRACE_SHARES = float(os.getenv("DRYX_RETRACE_SHARES", "5"))            # 份数
DRYX_RETRACE_MIN_DROP = float(os.getenv("DRYX_RETRACE_MIN_DROP", "0.08"))     # 跌幅门槛：lead ask 须比开盘前5拍最低低≥该值才触发（过滤小幅回调）
DRYX_CROSS9_ENABLED = int(os.getenv("DRYX_CROSS9_ENABLED", "0"))              # 交叉>N 突破均线前高 taker + 反向对冲开关（v62_27 停用）
DRYX_CROSS9_CROSSES = int(os.getenv("DRYX_CROSS9_CROSSES", "9"))              # 交叉次数 > 该值才触发（默认 >9，即 ≥10）
DRYX_CROSS9_SHARES = float(os.getenv("DRYX_CROSS9_SHARES", "5"))              # 领先方 taker 份数
DRYX_CROSS9_HEDGE_PRICE = float(os.getenv("DRYX_CROSS9_HEDGE_PRICE", "0.05"))   # 反向 maker 对冲挂单价（固定）
DRYX_CROSS9_HEDGE_SHARES = float(os.getenv("DRYX_CROSS9_HEDGE_SHARES", "10"))   # 反向 maker 对冲份数（反向持仓少于领先方时才挂）
# 交叉≥N 后 新 lead 均线破旧 lead 均线峰 → taker（每场一次）
DRYX_CROSS15_ENABLED = int(os.getenv("DRYX_CROSS15_ENABLED", "1"))
DRYX_CROSS15_CROSSES = int(os.getenv("DRYX_CROSS15_CROSSES", "15"))            # 交叉次数门槛（≥）
DRYX_CROSS15_USD = float(os.getenv("DRYX_CROSS15_USD", "3.0"))                # taker 名义金额
DRYX_CROSS15_DEADLINE_SECONDS = float(os.getenv("DRYX_CROSS15_DEADLINE_SECONDS", "180"))  # 该秒数后禁用（仅 180s 内可开仓）
# 允许的 ask 区间：0.60–0.70 或 0.80–0.90，区间外不下单
DRYX_CROSS15_ASK_MIN = float(os.getenv("DRYX_CROSS15_ASK_MIN", "0.60"))
DRYX_CROSS15_ASK_MID_MAX = float(os.getenv("DRYX_CROSS15_ASK_MID_MAX", "0.70"))
DRYX_CROSS15_ASK_HIGH_MIN = float(os.getenv("DRYX_CROSS15_ASK_HIGH_MIN", "0.80"))
DRYX_CROSS15_ASK_HIGH_MAX = float(os.getenv("DRYX_CROSS15_ASK_HIGH_MAX", "0.90"))
# JUMP：180–238s 内连续两拍 |ΔUp mid| ≥ 0.10，突发方向 ask ≤ 0.60 → taker 5 份（一场一次）
# 238s 截止天然早于 240s 末段禁开仓，留 2s 余量；价差/深度沿用全局闸门（spread≤0.03、depth≥5）
DRYX_JUMP_ENABLED = int(os.getenv("DRYX_JUMP_ENABLED", "1"))
DRYX_JUMP_START = float(os.getenv("DRYX_JUMP_START", "180"))
DRYX_JUMP_END = float(os.getenv("DRYX_JUMP_END", "238"))
DRYX_JUMP_DELTA = float(os.getenv("DRYX_JUMP_DELTA", "0.10"))
DRYX_JUMP_MAX_ASK = float(os.getenv("DRYX_JUMP_MAX_ASK", "0.60"))
DRYX_JUMP_MIN_CROSSES = int(os.getenv("DRYX_JUMP_MIN_CROSSES", "11"))
DRYX_JUMP_SHARES = float(os.getenv("DRYX_JUMP_SHARES", "5"))
# EDGEJUMP：210–240s 内相邻两拍 |Δedge| ≥ DELTA → taker 当时 lead 5 份（一场一次，ask≤0.95，平注不倍投）
DRYX_EDGEJUMP_ENABLED = int(os.getenv("DRYX_EDGEJUMP_ENABLED", "1"))
DRYX_EDGEJUMP_START = float(os.getenv("DRYX_EDGEJUMP_START", "210"))
DRYX_EDGEJUMP_END = float(os.getenv("DRYX_EDGEJUMP_END", "240"))
DRYX_EDGEJUMP_DELTA = float(os.getenv("DRYX_EDGEJUMP_DELTA", "0.35"))
DRYX_EDGEJUMP_DELTA_MAX = float(os.getenv("DRYX_EDGEJUMP_DELTA_MAX", "0.45"))
DRYX_EDGEJUMP_MAX_ASK = float(os.getenv("DRYX_EDGEJUMP_MAX_ASK", "0.95"))
DRYX_EDGEJUMP_SHARES = float(os.getenv("DRYX_EDGEJUMP_SHARES", "5"))
# SPIKERET：30s后 5s内 |差| 跳升≥0.35 且峰值≥0.70 → 15s内回落≥0.25 → mid 翻转首拍买新 lead（ask 0.65~0.75）5 份
DRYX_SPIKERET_ENABLED = int(os.getenv("DRYX_SPIKERET_ENABLED", "1"))
DRYX_SPIKERET_START_SECONDS = float(os.getenv("DRYX_SPIKERET_START_SECONDS", "30"))
DRYX_SPIKERET_RISE_WINDOW = float(os.getenv("DRYX_SPIKERET_RISE_WINDOW", "5"))
DRYX_SPIKERET_RISE_MIN = float(os.getenv("DRYX_SPIKERET_RISE_MIN", "0.35"))
DRYX_SPIKERET_PEAK_MIN = float(os.getenv("DRYX_SPIKERET_PEAK_MIN", "0.70"))
DRYX_SPIKERET_RETRACE_SECONDS = float(os.getenv("DRYX_SPIKERET_RETRACE_SECONDS", "15"))
DRYX_SPIKERET_RETRACE_MIN = float(os.getenv("DRYX_SPIKERET_RETRACE_MIN", "0.25"))
DRYX_SPIKERET_ASK_LO = float(os.getenv("DRYX_SPIKERET_ASK_LO", "0.65"))
DRYX_SPIKERET_ASK_HI = float(os.getenv("DRYX_SPIKERET_ASK_HI", "0.75"))
DRYX_SPIKERET_SHARES = float(os.getenv("DRYX_SPIKERET_SHARES", "5"))
# RECOVER55：30–240s 内某侧 mid 跌到 ≤0.20 → 30s 内回升到 ≥0.55，首次触及那拍按该侧 ask taker 5 份
DRYX_RECOVER55_ENABLED = int(os.getenv("DRYX_RECOVER55_ENABLED", "0"))   # 0=停用（用户要求停用）
DRYX_RECOVER55_START = float(os.getenv("DRYX_RECOVER55_START", "30"))
DRYX_RECOVER55_END = float(os.getenv("DRYX_RECOVER55_END", "240"))
DRYX_RECOVER55_LOW = float(os.getenv("DRYX_RECOVER55_LOW", "0.20"))
DRYX_RECOVER55_HIGH = float(os.getenv("DRYX_RECOVER55_HIGH", "0.55"))
DRYX_RECOVER55_WINDOW = float(os.getenv("DRYX_RECOVER55_WINDOW", "30"))
DRYX_RECOVER55_SHARES = float(os.getenv("DRYX_RECOVER55_SHARES", "5"))
# HIGHREVOK：已于 v62 移除（与 G-SHORT 方向相反，回测 ROI -9.9%）。参数保留仅供回滚，默认关闭
DRYX_HIGHREVOK_ENABLED = int(os.getenv("DRYX_HIGHREVOK_ENABLED", "0"))
DRYX_HIGHREVOK_END = float(os.getenv("DRYX_HIGHREVOK_END", "240"))
DRYX_HIGHREVOK_PEAK_MIN = float(os.getenv("DRYX_HIGHREVOK_PEAK_MIN", "0.80"))
DRYX_HIGHREVOK_RETRACE_MIN = float(os.getenv("DRYX_HIGHREVOK_RETRACE_MIN", "0.20"))
DRYX_HIGHREVOK_ASK_LO = float(os.getenv("DRYX_HIGHREVOK_ASK_LO", "0.72"))
DRYX_HIGHREVOK_ASK_HI = float(os.getenv("DRYX_HIGHREVOK_ASK_HI", "0.80"))
DRYX_HIGHREVOK_SHARES = float(os.getenv("DRYX_HIGHREVOK_SHARES", "5"))
# FIRSTCROSS：60–90s 首次交叉（开盘温和、EDGECROSS 未激活）→ 新领先方 mid 首次≥0.65 买 ask 5 份，240s 前，一场一次
DRYX_FIRSTCROSS_ENABLED = int(os.getenv("DRYX_FIRSTCROSS_ENABLED", "1"))
DRYX_FIRSTCROSS_LO = float(os.getenv("DRYX_FIRSTCROSS_LO", "60"))
DRYX_FIRSTCROSS_HI = float(os.getenv("DRYX_FIRSTCROSS_HI", "90"))
DRYX_FIRSTCROSS_MID_MIN = float(os.getenv("DRYX_FIRSTCROSS_MID_MIN", "0.65"))
DRYX_FIRSTCROSS_END = float(os.getenv("DRYX_FIRSTCROSS_END", "240"))
DRYX_FIRSTCROSS_SHARES = float(os.getenv("DRYX_FIRSTCROSS_SHARES", "5"))
# NIGHT2159：仅 21:00–21:59 开盘；60s 后首次 |up-down|≥0.35 → taker 落后方 5 份，持有到结算
# 风控：当日累计亏损 ≥ $4 → 停止当日交易（次日自动恢复；先结算再判断）
DRYX_NIGHT2159_ENABLED = int(os.getenv("DRYX_NIGHT2159_ENABLED", "0"))   # 0=停用（3天 9笔 0胜率 -13.82）
DRYX_NIGHT2159_START = float(os.getenv("DRYX_NIGHT2159_START", "60"))
DRYX_NIGHT2159_EDGE_MIN = float(os.getenv("DRYX_NIGHT2159_EDGE_MIN", "0.35"))
DRYX_NIGHT2159_SHARES = float(os.getenv("DRYX_NIGHT2159_SHARES", "5"))
DRYX_NIGHT2159_STOP_ENABLED = int(os.getenv("DRYX_NIGHT2159_STOP_ENABLED", "1"))
DRYX_NIGHT2159_STOP_LOSS_USD = float(os.getenv("DRYX_NIGHT2159_STOP_LOSS_USD", "4"))
# LATE290：290s 起领先方 ask 落在 0.75–0.95 → taker 5 份，持有到结算（一场一次，平注不倍投）
DRYX_LATE290_ENABLED = int(os.getenv("DRYX_LATE290_ENABLED", "0"))   # 0=停用（回测 -1.65 / edge -0.16）
DRYX_LATE290_SECONDS = float(os.getenv("DRYX_LATE290_SECONDS", "290"))
DRYX_LATE290_END = float(os.getenv("DRYX_LATE290_END", "299.5"))
DRYX_LATE290_MIN_ASK = float(os.getenv("DRYX_LATE290_MIN_ASK", "0.75"))
DRYX_LATE290_MAX_ASK = float(os.getenv("DRYX_LATE290_MAX_ASK", "0.95"))
DRYX_LATE290_SHARES = float(os.getenv("DRYX_LATE290_SHARES", "5"))
DRYX_LATE290_IGNORE_CUTOFF = int(os.getenv("DRYX_LATE290_IGNORE_CUTOFF", "1"))
DRYX_LATE290_IGNORE_SAME_SIDE = int(os.getenv("DRYX_LATE290_IGNORE_SAME_SIDE", "1"))
DRYX_LATE290_IGNORE_DEDUP = int(os.getenv("DRYX_LATE290_IGNORE_DEDUP", "1"))
# QUIET4_REV：开盘 Up 领先、前 60s 零交叉、60–120s 内第 4 次交叉 → taker Down 5 份，持有到结算
DRYX_QUIET4_ENABLED = int(os.getenv("DRYX_QUIET4_ENABLED", "1"))
DRYX_QUIET4_QUIET_SECONDS = float(os.getenv("DRYX_QUIET4_QUIET_SECONDS", "60"))
DRYX_QUIET4_WINDOW_END = float(os.getenv("DRYX_QUIET4_WINDOW_END", "120"))
DRYX_QUIET4_CROSSES = int(os.getenv("DRYX_QUIET4_CROSSES", "4"))
DRYX_QUIET4_MAX_ASK = float(os.getenv("DRYX_QUIET4_MAX_ASK", "0.95"))
DRYX_QUIET4_SHARES = float(os.getenv("DRYX_QUIET4_SHARES", "5"))
DRYX_QUIET4_IGNORE_SAME_SIDE = int(os.getenv("DRYX_QUIET4_IGNORE_SAME_SIDE", "1"))
DRYX_QUIET4_IGNORE_DEDUP = int(os.getenv("DRYX_QUIET4_IGNORE_DEDUP", "1"))
# 交叉从 N-1→N 那一拍锁定当时 lead → taker 该方向；失败后按原方向每2秒重试（每场一次）
DRYX_CROSS20_ENABLED = int(os.getenv("DRYX_CROSS20_ENABLED", "1"))
DRYX_CROSS20_CROSSES = int(os.getenv("DRYX_CROSS20_CROSSES", "20"))           # 触发交叉次数（默认20）
DRYX_CROSS20_SHARES = float(os.getenv("DRYX_CROSS20_SHARES", "5"))            # taker 基础份数
# 交叉>10 且全场 ask 历史高点≤0.68：lead 现 ask 创新高 → 按 lead 均线历史最高挂 maker 5 份；
# 成交后在反向 0.08 挂 maker 5 份（每场一次，超时撤单）
DRYX_CROSS10M_ENABLED = int(os.getenv("DRYX_CROSS10M_ENABLED", "1"))
DRYX_CROSS10M_SECONDS = float(os.getenv("DRYX_CROSS10M_SECONDS", "120"))       # 最早判定秒数
DRYX_CROSS10M_CROSSES = int(os.getenv("DRYX_CROSS10M_CROSSES", "10"))          # 交叉次数须大于
DRYX_CROSS10M_ASK_HIGH_MAX = float(os.getenv("DRYX_CROSS10M_ASK_HIGH_MAX", "0.68"))  # 前旧 ask 高点上限
DRYX_CROSS10M_SHARES = float(os.getenv("DRYX_CROSS10M_SHARES", "5"))           # maker 份数
DRYX_CROSS10M_CANCEL_SECONDS = float(os.getenv("DRYX_CROSS10M_CANCEL_SECONDS", "60"))  # 未成交撤单秒数
DRYX_CROSS10M_HEDGE_PRICE = float(os.getenv("DRYX_CROSS10M_HEDGE_PRICE", "0.08"))     # 反向 maker 价格
DRYX_CROSS10M_HEDGE_SHARES = float(os.getenv("DRYX_CROSS10M_HEDGE_SHARES", "5"))      # 反向 maker 份数
# 单交叉规则：130s 时仅 1 次交叉 → 其后新交叉的新 lead ask 突破旧 lead 均线峰并保持 N 拍 → taker 5 份
# ONECROSS：已于 v62 移除（独立倍投与 G-SHORT 平注风控冲突，12-07 倍投单日 -14.27）。参数保留仅供回滚，默认关闭
DRYX_ONECROSS_ENABLED = int(os.getenv("DRYX_ONECROSS_ENABLED", "0"))
DRYX_ONECROSS_ARM_SECONDS = float(os.getenv("DRYX_ONECROSS_ARM_SECONDS", "130"))   # 武装判定秒数
DRYX_ONECROSS_CROSSES = int(os.getenv("DRYX_ONECROSS_CROSSES", "1"))              # 武装时要求的交叉次数
DRYX_ONECROSS_HOLD_TICKS = int(os.getenv("DRYX_ONECROSS_HOLD_TICKS", "10"))        # 突破后连续保持拍数
DRYX_ONECROSS_SHARES = float(os.getenv("DRYX_ONECROSS_SHARES", "5"))              # taker 份数
DRYX_ONECROSS_MIN_ASK = float(os.getenv("DRYX_ONECROSS_MIN_ASK", "0.75"))         # 入场 ask 下限（过滤弱突破）
DRYX_ZC_HEDGE_ENABLED = int(os.getenv("DRYX_ZC_HEDGE_ENABLED", "0"))          # 无交叉 120s 建仓后反向对冲开关
DRYX_ZC_HEDGE_MID_PRICE = float(os.getenv("DRYX_ZC_HEDGE_MID_PRICE", "0.70"))  # 建仓价≤此值留 GAP_LO，否则留 GAP_HI
DRYX_ZC_HEDGE_MAX_PRICE = float(os.getenv("DRYX_ZC_HEDGE_MAX_PRICE", "0.85"))  # 建仓价>此值不对冲
DRYX_ZC_HEDGE_GAP_LO = float(os.getenv("DRYX_ZC_HEDGE_GAP_LO", "0.10"))       # 对冲价 = 1 - 建仓价 - 该值
DRYX_ZC_HEDGE_GAP_HI = float(os.getenv("DRYX_ZC_HEDGE_GAP_HI", "0.05"))       # 建仓价较高时的利润留成
DRYX_ZC_HEDGE_SHARES = float(os.getenv("DRYX_ZC_HEDGE_SHARES", "5"))          # 对冲 maker 份数
DRYX_BREAK05_ENABLED = int(os.getenv("DRYX_BREAK05_ENABLED", "0"))            # 领先跌破建仓最低 ask 反向 taker 扫单开关（默认关闭）
DRYX_BREAK05_THRESHOLD = float(os.getenv("DRYX_BREAK05_THRESHOLD", "0.50"))   # 【已停用】原固定阈值，现改用建仓时快照的领先方最低 ask
DRYX_BREAK05_SHARES = float(os.getenv("DRYX_BREAK05_SHARES", "5"))            # 反向 taker 份数
# v62_35 最小破位幅度：lead ask 须比建仓快照的最低 ask 再低至少该值才触发（0=旧行为，1~2 分属于单拍插针噪声）
DRYX_BREAK05_MIN_BREACH = float(os.getenv("DRYX_BREAK05_MIN_BREACH", "0.02"))
DRYX_BREAK05_MAX_ASK = float(os.getenv("DRYX_BREAK05_MAX_ASK", "0.40"))        # 反向扫单的 ask 上限（只扫“便宜”的反向）
# v62_36 OBRK 最小破峰幅度：ask 须高于均线峰至少该值才算破峰（0=旧行为；回测 Δ=0.02 最优）
DRYX_OBRK_MIN_BREACH = float(os.getenv("DRYX_OBRK_MIN_BREACH", "0.02"))
# v62_37 GAPCROSS：必须已有 ≥N 次真实交叉才计算间隔（避免“首次交叉”被当成巨大间隔）
DRYX_GAPCROSS_MIN_CROSSES = int(os.getenv("DRYX_GAPCROSS_MIN_CROSSES", "2"))
# v62_37 同向去重：同一方向在 N 秒内已成交则其他规则让路（0=关闭）
DRYX_SIDE_DEDUP_SECONDS = float(os.getenv("DRYX_SIDE_DEDUP_SECONDS", "10"))
# v62_38 禁止向下摊平：该侧已有持仓且当前 mid 低于该侧持仓均价-ε → 拒绝同向 taker（0=关闭）
DRYX_NO_AVERAGE_DOWN = int(os.getenv("DRYX_NO_AVERAGE_DOWN", "1"))
DRYX_NO_AVERAGE_DOWN_EPS = float(os.getenv("DRYX_NO_AVERAGE_DOWN_EPS", "0.02"))
# 跨规则同侧禁加仓：本场该侧已有成交后，其它规则不再同侧 taker（同一规则分段/重试仍允许；0=关闭）
DRYX_SAME_SIDE_NO_ADD = int(os.getenv("DRYX_SAME_SIDE_NO_ADD", "1"))
DRYX_MA_BREAK_ENABLED = int(os.getenv("DRYX_MA_BREAK_ENABLED", "0"))            # 120s后产生新交叉：新lead均线破对侧(旧lead)均线峰 taker $2 开关（可重复：每次新交叉后均线仍破对侧峰则继续扫）
DRYX_MA_BREAK_SECONDS = float(os.getenv("DRYX_MA_BREAK_SECONDS", "120"))        # 时间门槛：需 elapsed≥该值 且 该值之后发生过交叉
DRYX_MA_BREAK_USD = float(os.getenv("DRYX_MA_BREAK_USD", "2"))                  # taker 名义金额
DRYX_MA_BREAK_MAX_TRADES = int(os.getenv("DRYX_MA_BREAK_MAX_TRADES", "1"))      # 同一方向最多成交笔数（1=只做首笔）
DRYX_MA_BREAK_MAX_SHARES = float(os.getenv("DRYX_MA_BREAK_MAX_SHARES", "10"))   # 同一方向累计份数上限
DRYX_MA_BREAK_PRICE_GUARD = int(os.getenv("DRYX_MA_BREAK_PRICE_GUARD", "1"))    # 1=再买同一方向时 ask 必须 ≥ 该侧已成交均价（不追跌）
DRYX_MA_BREAK_EDGE_MIN = float(os.getenv("DRYX_MA_BREAK_EDGE_MIN", "0.01"))     # 破峰最小边际：新lead均线须 > 对侧均线峰 + 该值才触发（MA_BREAK/CROSS15 共用；防 0.0001 噪声触发接刀）
# v62_33 B：价差持续过滤——成交前 N 秒内每一拍价差都必须 ≤ 阈值才放行（0=关闭）。
# 与 DRYX_SPREAD_MAX(单拍闸门) 互补：单拍闸门只看成交那一拍，拦不住「前几拍盘口已失真、成交拍刚恢复」的情况。
DRYX_MA_BREAK_SPREAD_MAX = float(os.getenv("DRYX_MA_BREAK_SPREAD_MAX", "0.10"))
DRYX_MA_BREAK_SPREAD_SECONDS = float(os.getenv("DRYX_MA_BREAK_SPREAD_SECONDS", "4"))
# 公允定价（数字期权近似）：读 btc_feed 的 btc_ticks_*.jsonl，算 P_up 与 edge
DRYX_FAIR_ENABLED = int(os.getenv("DRYX_FAIR_ENABLED", "1"))        # 1=计算并在 status/taker_buy 日志中记录公允价字段
DRYX_FAIR_EDGE_GATE = int(os.getenv("DRYX_FAIR_EDGE_GATE", "0"))    # 1=启用 edge 闸门（fair_edge < MIN_EDGE 则拒绝下单）；0=只记录不拦截
DRYX_FAIR_MIN_EDGE = float(os.getenv("DRYX_FAIR_MIN_EDGE", "0.02")) # edge 闸门阈值：P_side - ask - fee 低于该值则拒绝下单
DRYX_FAIR_FEE = float(os.getenv("DRYX_FAIR_FEE", "0.05"))           # 手续费系数（与回测一致：fee = 系数 × price × (1-price)）
DRYX_FAIR_SIGMA_MINUTES = int(os.getenv("DRYX_FAIR_SIGMA_MINUTES", "60"))  # σ 估计窗口（1 分钟收盘根数）
# 时段闸门（PolyEdgeFinder 时段统计）：按当前 5m 槽强度缩放仓位，只降杠杆、不改方向、不阻断
DRYX_SLOT_GATE_COEF = int(os.getenv("DRYX_SLOT_GATE_COEF", "0"))   # 1=启用（读 data/slot_gate.json 的 coef）；0=关闭（恒 1.0）
DRYX_SLOT_GATE_MAX_AGE = float(os.getenv("DRYX_SLOT_GATE_MAX_AGE", "1800"))  # 数据超过该秒数未刷新则回退 1.0
# σ 估计方法：rolling=滚动 60bar 年化（原 fair.py）；garch=GARCH(1,1) 一步预测（α/β 固定，ω 由滚动目标方差解出，O(1)/tick）。
# 回测（因果口径，11-25~12-12）：+2c edge 门槛下 OOS 净盈亏 rolling -$16.03 → garch +$1.94；Brier 更低。数据不足时自动降级 rolling。
DRYX_FAIR_SIGMA_METHOD = os.getenv("DRYX_FAIR_SIGMA_METHOD", "garch")
DRYX_FAIR_GARCH_ALPHA = float(os.getenv("DRYX_FAIR_GARCH_ALPHA", "0.08"))   # GARCH α（新息权重，1m 加密典型 0.06~0.10）
DRYX_FAIR_GARCH_BETA = float(os.getenv("DRYX_FAIR_GARCH_BETA", "0.91"))     # GARCH β（持久权重，α+β≈0.99）
DRYX_FAIR_GARCH_OMEGA_WIN = int(os.getenv("DRYX_FAIR_GARCH_OMEGA_WIN", "1440"))  # ω 目标方差窗口（分钟），1440=1 日
# v62_33 A：末段禁开仓——elapsed ≥ 该秒数后 DryX 规则不再开新 taker 仓（0=关闭；GAPCROSS 另有独立截止）。
# 依据：晚段赔率结构差（样本内 ≥240s 共 43 笔、30 胜仍净亏 9.7）。
DRYX_TAKER_CUTOFF_SECONDS = float(os.getenv("DRYX_TAKER_CUTOFF_SECONDS", "240"))
# MA_BREAK 建仓后的反向便宜保护：同侧累计份数达阈值 → 反向 maker @0.05（每场一次）
DRYX_MA_BREAK_HEDGE_ENABLED = int(os.getenv("DRYX_MA_BREAK_HEDGE_ENABLED", "1"))
DRYX_MA_BREAK_HEDGE_MIN_SHARES = float(os.getenv("DRYX_MA_BREAK_HEDGE_MIN_SHARES", "3"))  # 累计份数门槛
DRYX_MA_BREAK_HEDGE_PRICE = float(os.getenv("DRYX_MA_BREAK_HEDGE_PRICE", "0.05"))        # 反向 maker 价
DRYX_MA_BREAK_HEDGE_SHARES = float(os.getenv("DRYX_MA_BREAK_HEDGE_SHARES", "10"))        # 反向 maker 份数
# 低吸 DIPBUY：初始偏离 edge0≥阈值 且 已发生交叉 → 初始落后方 maker 固定价×份数（每场一次）
DRYX_DIPBUY_ENABLED = int(os.getenv("DRYX_DIPBUY_ENABLED", "1"))
DRYX_DIPBUY_EDGE_MIN = float(os.getenv("DRYX_DIPBUY_EDGE_MIN", "0.10"))  # 开盘第一拍 |mid-0.5| 门槛
DRYX_DIPBUY_PRICE = float(os.getenv("DRYX_DIPBUY_PRICE", "0.18"))        # maker 挂单价
DRYX_DIPBUY_SHARES = float(os.getenv("DRYX_DIPBUY_SHARES", "5"))         # maker 份数
# v62_34：低吸成交后的反向对冲——低吸 maker 成交即挂反方向 maker（默认 0.65×5），每场一次
DRYX_DIPBUY_HEDGE_ENABLED = int(os.getenv("DRYX_DIPBUY_HEDGE_ENABLED", "1"))
DRYX_DIPBUY_HEDGE_PRICE = float(os.getenv("DRYX_DIPBUY_HEDGE_PRICE", "0.65"))
DRYX_DIPBUY_HEDGE_SHARES = float(os.getenv("DRYX_DIPBUY_HEDGE_SHARES", "5"))
DRYX_DIPBUY_CROSS_WINDOW = float(os.getenv("DRYX_DIPBUY_CROSS_WINDOW", "40"))  # 交叉须发生在开盘前该秒数内才激活，否则本场不激活
DRYX_DIPBUY_CANCEL_SECONDS = float(os.getenv("DRYX_DIPBUY_CANCEL_SECONDS", "175"))  # 挂单后到该秒数仍未成交则撤单（按市场绝对时间）
DRYX_DIPBUY_EARLY_CANCEL_ASK = float(os.getenv("DRYX_DIPBUY_EARLY_CANCEL_ASK", "0.30"))  # 反向 lead ask 低于该值时提前撤低吸单（避免接飞刀；0=关闭）
# 领先方横盘监测：lead 方 ask 连续 N 拍（引擎 tick 0.25s）维持同一价 → 写 dryx_lead_flat 事件（只观察不下单）
DRYX_LEAD_FLAT_TICKS = int(os.getenv("DRYX_LEAD_FLAT_TICKS", "5"))
# 交叉偶数规则 EBRK：edge0≥阈值 + 总交叉≥N 且为偶数（偶数次交叉后当前lead回到初始方）
# + 当前lead==初始lead，lead方ask突破该侧均线历史高点后连续 N 拍不破 → taker $N（每场一次）
DRYX_EBRK_ENABLED = int(os.getenv("DRYX_EBRK_ENABLED", "0"))
DRYX_EBRK_EDGE_MIN = float(os.getenv("DRYX_EBRK_EDGE_MIN", "0.09"))   # 开盘第一拍 |mid-0.5| 门槛
DRYX_EBRK_CROSSES = int(os.getenv("DRYX_EBRK_CROSSES", "2"))          # 交叉次数下限（武装点为≥N的偶数）
DRYX_EBRK_HOLD_TICKS = int(os.getenv("DRYX_EBRK_HOLD_TICKS", "8"))    # 突破后连续不破拍数（0.25s/拍）
DRYX_EBRK_USD = float(os.getenv("DRYX_EBRK_USD", "1.0"))              # taker 名义金额
DRYX_EBRK_MAX_ASK = float(os.getenv("DRYX_EBRK_MAX_ASK", "0.62"))      # 成交 ask 上限（高于此价不扫，避免高胜率被高成本吃掉）
# 奇交叉规则 OBRK：总交叉≥N 且为奇数（奇数次交叉后当前lead为初始落后方；1次交叉不算故下限3）
# + 当前lead==初始落后方，lead方ask突破该侧均线历史高点后连续 N 拍不破 → taker $N（每场一次）
DRYX_OBRK_ENABLED = int(os.getenv("DRYX_OBRK_ENABLED", "0"))
DRYX_OBRK_CROSSES = int(os.getenv("DRYX_OBRK_CROSSES", "3"))          # 交叉次数下限（武装点为≥N的奇数：3/5/7…）
DRYX_OBRK_HOLD_TICKS = int(os.getenv("DRYX_OBRK_HOLD_TICKS", "8"))    # 突破后连续不破拍数（0.25s/拍）
DRYX_OBRK_USD = float(os.getenv("DRYX_OBRK_USD", "1.0"))              # taker 名义金额
DRYX_OBRK_MAX_ASK = float(os.getenv("DRYX_OBRK_MAX_ASK", "0.58"))      # 成交 ask 上限（v62_70：0.60→0.58，0.60 档历史 19 笔胜率 26% 净亏 $33，四天全负）
# 晚段15交叉规则 LATE15：230s 时交叉≥15 且最高均线峰≤0.65 → 其后新 lead ask 连续 N 拍高于该峰 → taker 5（该侧0仓）
DRYX_LATE15_ENABLED = int(os.getenv("DRYX_LATE15_ENABLED", "0"))   # 0=停用（回测 -17.32）
DRYX_LATE15_ARM_SECONDS = float(os.getenv("DRYX_LATE15_ARM_SECONDS", "230"))   # 判定/快照秒数
DRYX_LATE15_CROSSES = int(os.getenv("DRYX_LATE15_CROSSES", "15"))             # 判定时要求的交叉次数
DRYX_LATE15_PEAK_MAX = float(os.getenv("DRYX_LATE15_PEAK_MAX", "0.65"))        # 最高均线峰上限
DRYX_LATE15_HOLD_TICKS = int(os.getenv("DRYX_LATE15_HOLD_TICKS", "10"))       # 突破后连续保持拍数
DRYX_LATE15_SHARES = float(os.getenv("DRYX_LATE15_SHARES", "5"))              # taker 份数
DRYX_LATE15_IGNORE_CUTOFF = int(os.getenv("DRYX_LATE15_IGNORE_CUTOFF", "1"))  # 1=豁免 240s 末段禁开仓
DRYX_LATE15_MAX_ASK = float(os.getenv("DRYX_LATE15_MAX_ASK", "0.90"))         # 成交 ask 上限（高于此价不追）
# 交叉间隔 >N 秒后的“长间隔上穿”：taker 新 lead 5 份 → 反向 maker 0.08×5
DRYX_GAPCROSS_ENABLED = int(os.getenv("DRYX_GAPCROSS_ENABLED", "0"))
DRYX_GAPCROSS_SECONDS = float(os.getenv("DRYX_GAPCROSS_SECONDS", "100"))
DRYX_GAPCROSS_SHARES = float(os.getenv("DRYX_GAPCROSS_SHARES", "5"))
DRYX_GAPCROSS_HEDGE_PRICE = float(os.getenv("DRYX_GAPCROSS_HEDGE_PRICE", "0.08"))
DRYX_GAPCROSS_HEDGE_SHARES = float(os.getenv("DRYX_GAPCROSS_HEDGE_SHARES", "5"))
DRYX_GAPCROSS_MAX_ELAPSED = float(os.getenv("DRYX_GAPCROSS_MAX_ELAPSED", "240"))  # 触发截止：超过该秒数不再开新 taker（末段闪崩插针保护）
# GAPCROSS 重试：首次 FAK 因盘口无深度被拒（order_reject）后，按当前 ask 重试，避免丢单
DRYX_GAPCROSS_RETRY_MAX = int(os.getenv("DRYX_GAPCROSS_RETRY_MAX", "2"))        # 最多重试次数
DRYX_GAPCROSS_RETRY_SECONDS = float(os.getenv("DRYX_GAPCROSS_RETRY_SECONDS", "2"))  # 重试间隔秒数
DRYX_GAPCROSS_RETRY_MAX_ASK = float(os.getenv("DRYX_GAPCROSS_RETRY_MAX_ASK", "0.90"))  # 重试价格上限（防追高）
# GAPCROSS 执行兜底：FAK 被拒（盘口无深度）→ 立即改挂 maker 等成交；重试时可抬价
DRYX_GAPCROSS_MAKER_FALLBACK = int(os.getenv("DRYX_GAPCROSS_MAKER_FALLBACK", "1"))  # 1=启用 maker 兜底
DRYX_GAPCROSS_MAKER_OFFSET = float(os.getenv("DRYX_GAPCROSS_MAKER_OFFSET", "0.01"))  # 兜底挂单价=ask-该值
DRYX_GAPCROSS_MAKER_HOLD = float(os.getenv("DRYX_GAPCROSS_MAKER_HOLD", "15"))        # 兜底挂单保留秒数，超时撤单
DRYX_GAPCROSS_RETRY_BUMP = float(os.getenv("DRYX_GAPCROSS_RETRY_BUMP", "0.03"))      # 重试时允许在 ask 上抬价
# CROSS100B：≥N 秒不交叉的区间（旧 lead ask 全程没到 0.85）+ 交叉发生 → taker 新 lead 5 份（平注，不倍投）
DRYX_CROSS100B_ENABLED = int(os.getenv("DRYX_CROSS100B_ENABLED", "1"))
DRYX_CROSS100B_GAP_SECONDS = float(os.getenv("DRYX_CROSS100B_GAP_SECONDS", "100"))      # 相邻交叉最小间隔（首次交叉以开盘为 t1）
DRYX_CROSS100B_T1_MAX_SECONDS = float(os.getenv("DRYX_CROSS100B_T1_MAX_SECONDS", "150"))  # 区间起点上限
DRYX_CROSS100B_OLD_LEAD_MAX_ASK = float(os.getenv("DRYX_CROSS100B_OLD_LEAD_MAX_ASK", "0.85"))  # 旧 lead 区间最高有效 ask 上限（严格小于）
DRYX_CROSS100B_OLD_LEAD_BREACH_SECONDS = float(os.getenv("DRYX_CROSS100B_OLD_LEAD_BREACH_SECONDS", "3"))  # 连续超阈多久才否决
DRYX_CROSS100B_ENTRY_MAX_ASK = float(os.getenv("DRYX_CROSS100B_ENTRY_MAX_ASK", "0.85"))      # 新 lead 入场 ask 上限
DRYX_CROSS100B_SHARES = float(os.getenv("DRYX_CROSS100B_SHARES", "5"))                    # 固定份数（不倍投）
# CROSS100B 执行兜底：FAK 被拒（盘口无深度）后按最新 ask 抬价重试，避免丢单
DRYX_CROSS100B_RETRY_MAX = int(os.getenv("DRYX_CROSS100B_RETRY_MAX", "2"))
DRYX_CROSS100B_RETRY_SECONDS = float(os.getenv("DRYX_CROSS100B_RETRY_SECONDS", "2"))
DRYX_CROSS100B_RETRY_BUMP = float(os.getenv("DRYX_CROSS100B_RETRY_BUMP", "0.02"))
DRYX_CROSS100B_RETRY_MAX_ASK = float(os.getenv("DRYX_CROSS100B_RETRY_MAX_ASK", "0.85"))
DRYX_CROSS100B_IGNORE_SAME_SIDE = int(os.getenv("DRYX_CROSS100B_IGNORE_SAME_SIDE", "1"))  # 1=豁免跨规则同侧禁加仓
DRYX_START_EDGE_ENABLED = int(os.getenv("DRYX_START_EDGE_ENABLED", "0"))      # 0=停用（用户要求停用）
DRYX_START_EDGE_SECONDS = float(os.getenv("DRYX_START_EDGE_SECONDS", "30"))   # 只在开盘后该秒数内判断（elapsed ≤ 该值）
DRYX_START_EDGE_MIN = float(os.getenv("DRYX_START_EDGE_MIN", "0.40"))         # edge=|up_mid-0.5| ≥ 该值才触发（与看板同口径）
DRYX_START_EDGE_SHARES = float(os.getenv("DRYX_START_EDGE_SHARES", "5"))      # taker 份数
# EDGECROSS：开盘前3拍最高 edge≥阈值，且开盘后 N 秒内发生首次交叉 → taker 开盘落后方（交叉后变领先方）
# 用交叉时刻该方 ask 市价买入，赌动量延续；与 START_EDGE 独立运行，一局一次，失败重试到窗口末。
DRYX_EDGECROSS_ENABLED = int(os.getenv("DRYX_EDGECROSS_ENABLED", "1"))
DRYX_EDGECROSS_MIN_EDGE = float(os.getenv("DRYX_EDGECROSS_MIN_EDGE", "0.15")) # 开盘前3拍最高 edge 门槛（回测：0.15/90s 27场63%胜率正收益）
DRYX_EDGECROSS_SECONDS = float(os.getenv("DRYX_EDGECROSS_SECONDS", "90"))     # 首次交叉须在该秒数内，且触发/重试窗口
DRYX_EDGECROSS_SHARES = float(os.getenv("DRYX_EDGECROSS_SHARES", "5"))        # taker 份数
# BURST：开盘 35s 内 crosses ≥ 3（密集波动）→ 进入沉寂等待期；待 elapsed≥135s 且仍 0 新交叉，
# 若当前 lead ask 连续 ≥BREAK_TICKS 拍高于"武装时刻该侧 ma_peak 快照 + BREAK_EDGE" → taker lead 5 份。
# 规则逻辑：密集波动→归拢沉寂→突然突破前高，赌动量延续。一局一次，失败冷却重试到 CUTOFF_SECONDS。
DRYX_BURST_ENABLED = int(os.getenv("DRYX_BURST_ENABLED", "0"))   # 0=停用（用户要求停用）
DRYX_BURST_ARM_SECONDS = float(os.getenv("DRYX_BURST_ARM_SECONDS", "35"))      # 武装窗口：elapsed ≤ 该值时 crosses 达标
DRYX_BURST_ARM_CROSSES = int(os.getenv("DRYX_BURST_ARM_CROSSES", "2"))         # 武装所需 crosses 阈值（≥ 即武装；回测：≥2 正收益，≥3 全亏）
DRYX_BURST_SETTLE_SECONDS = float(os.getenv("DRYX_BURST_SETTLE_SECONDS", "135")) # 二阶段达标边界：elapsed ≥ 该值
DRYX_BURST_CUTOFF_SECONDS = float(os.getenv("DRYX_BURST_CUTOFF_SECONDS", "260")) # 最晚触发截止秒数
DRYX_BURST_BREAK_EDGE = float(os.getenv("DRYX_BURST_BREAK_EDGE", "0.02"))      # 突破阈值：lead ask 须高于基线 + 该值才算有效突破
DRYX_BURST_BREAK_TICKS = int(os.getenv("DRYX_BURST_BREAK_TICKS", "8"))          # 连续突破拍数
DRYX_BURST_MAX_ASK = float(os.getenv("DRYX_BURST_MAX_ASK", "0.95"))             # ask 上限（避免极端高位 taker）
DRYX_BURST_SHARES = float(os.getenv("DRYX_BURST_SHARES", "5"))                  # taker 份数
# 低初始偏离→后期偏离：开盘第一拍 edge≤0.05，74s 后仍 0 交叉且当前 edge≥0.4 → taker $1（每场一次）
DRYX_LOWEDGE_ENABLED = int(os.getenv("DRYX_LOWEDGE_ENABLED", "1"))
DRYX_LOWEDGE_INIT_MAX = float(os.getenv("DRYX_LOWEDGE_INIT_MAX", "0.05"))      # 开盘第一拍 edge 上限
DRYX_LOWEDGE_SECONDS = float(os.getenv("DRYX_LOWEDGE_SECONDS", "74"))          # 最早判定秒数
DRYX_LOWEDGE_EDGE = float(os.getenv("DRYX_LOWEDGE_EDGE", "0.40"))              # 触发所需当前 edge
DRYX_LOWEDGE_USD = float(os.getenv("DRYX_LOWEDGE_USD", "1.0"))                 # taker 名义金额
DRYX_LOWEDGE_MAX_ASK = float(os.getenv("DRYX_LOWEDGE_MAX_ASK", "0.88"))        # 成交 ask 上限（高于此价不追，避免高价接回落后全损）
# 开盘窄幅偏离 + 0 交叉 45s 强斜率：开盘首拍 edge∈[LO,HI]、0 交叉满 45s、
# 领先方累计均线/该侧开盘首拍 mid ≥ 斜率门槛 → 领先方 taker 5 份（每场一次）
DRYX_OPEN45_ENABLED = int(os.getenv("DRYX_OPEN45_ENABLED", "0"))   # 0=停用（回测 -16.70）
DRYX_OPEN45_EDGE_LO = float(os.getenv("DRYX_OPEN45_EDGE_LO", "0.09"))          # 开盘首拍 edge 下限
DRYX_OPEN45_EDGE_HI = float(os.getenv("DRYX_OPEN45_EDGE_HI", "0.15"))          # 开盘首拍 edge 上限
DRYX_OPEN45_SECONDS = float(os.getenv("DRYX_OPEN45_SECONDS", "45"))            # 0 交叉后最早判定秒数
DRYX_OPEN45_SLOPE_MIN = float(os.getenv("DRYX_OPEN45_SLOPE_MIN", "1.3"))       # 领先方均线斜率门槛
DRYX_OPEN45_SHARES = float(os.getenv("DRYX_OPEN45_SHARES", "5"))               # taker 份数
DRYX_OPEN45_MAX_ASK = float(os.getenv("DRYX_OPEN45_MAX_ASK", "0.85"))          # ask 上限（0.70~0.85 档历史 4 笔全亏，抬高门槛过滤）
# OPEN60：开盘5秒首拍记录 mid/lead/edge 且 edge≥0.20；北京08:00-11:59开盘跳过；
# 60–65s内等待有效盘口：开盘lead仍领先、lead mid≥0.55且ask<0.99 → 基准$1 taker；超过65s放弃。
# 自身连输2场后按独立倍率放大（同 dryx_burst 机制，不做全局封顶）。
DRYX_OPEN60_ENABLED = int(os.getenv("DRYX_OPEN60_ENABLED", "1"))
DRYX_OPEN60_SNAPSHOT_SECONDS = float(os.getenv("DRYX_OPEN60_SNAPSHOT_SECONDS", "5"))
DRYX_OPEN60_MIN_EDGE = float(os.getenv("DRYX_OPEN60_MIN_EDGE", "0.20"))
DRYX_OPEN60_SECONDS = float(os.getenv("DRYX_OPEN60_SECONDS", "60"))
DRYX_OPEN60_ENTRY_DEADLINE = float(os.getenv("DRYX_OPEN60_ENTRY_DEADLINE", "65"))
DRYX_OPEN60_MIN_MID = float(os.getenv("DRYX_OPEN60_MIN_MID", "0.55"))
DRYX_OPEN60_MAX_ASK = float(os.getenv("DRYX_OPEN60_MAX_ASK", "0.99"))
DRYX_OPEN60_USD = float(os.getenv("DRYX_OPEN60_USD", "1.0"))                 # 基准 taker 名义金额（连输倍投按倍率放大）
# OPEN-DN20：开盘20s内第一拍 down 领先且 down ask≥0.55 → 按 ask taker 买 down 5 份；
# 北京 08:00-11:59、19:00-20:59 开盘跳过；超过20s才接入只观察；一局一次，不补仓不对冲。
DRYX_OPEN_DN_ENABLED = int(os.getenv("DRYX_OPEN_DN_ENABLED", "0"))   # 0=停用（3天 -40.30 最大亏损源）
DRYX_OPEN_DN_SECONDS = float(os.getenv("DRYX_OPEN_DN_SECONDS", "20"))
DRYX_OPEN_DN_MIN_ASK = float(os.getenv("DRYX_OPEN_DN_MIN_ASK", "0.55"))
DRYX_OPEN_DN_SHARES = float(os.getenv("DRYX_OPEN_DN_SHARES", "5"))
# OPEN-DN69：开盘窗口内 Down 领先、edge>0.20 且 Down ask>0.70 → 挂 Down 0.69 与 Up 0.10 各 5 份 maker
DRYX_OPENDN69_ENABLED = int(os.getenv("DRYX_OPENDN69_ENABLED", "1"))
DRYX_OPENDN69_WINDOW_SECONDS = float(os.getenv("DRYX_OPENDN69_WINDOW_SECONDS", "15"))
DRYX_OPENDN69_MIN_EDGE = float(os.getenv("DRYX_OPENDN69_MIN_EDGE", "0.20"))
DRYX_OPENDN69_MIN_ASK = float(os.getenv("DRYX_OPENDN69_MIN_ASK", "0.70"))
DRYX_OPENDN69_PRICE = float(os.getenv("DRYX_OPENDN69_PRICE", "0.48"))
DRYX_OPENDN69_SHARES = float(os.getenv("DRYX_OPENDN69_SHARES", "5"))
DRYX_OPENDN69_HEDGE_PRICE = float(os.getenv("DRYX_OPENDN69_HEDGE_PRICE", "0.10"))
DRYX_OPENDN69_HEDGE_SHARES = float(os.getenv("DRYX_OPENDN69_HEDGE_SHARES", "5"))
# 挂单 20s 未成交即撤单；连输 2 场当天停用该规则
DRYX_OPENDN69_CANCEL_SECONDS = float(os.getenv("DRYX_OPENDN69_CANCEL_SECONDS", "20"))
DRYX_OPENDN69_PAUSE_STREAK = int(os.getenv("DRYX_OPENDN69_PAUSE_STREAK", "2"))
# EARLY-EDGE：开盘20s内 lead 方先摸到 edge≥0.20 → 按 lead ask taker 买 5 份；
# 北京 08:00-11:59 开盘暂停；一局一次，不补仓；连输1场后下一场x2，规则同 dryx_burst。
DRYX_EARLY_EDGE_ENABLED = int(os.getenv("DRYX_EARLY_EDGE_ENABLED", "1"))
DRYX_EARLY_EDGE_SECONDS = float(os.getenv("DRYX_EARLY_EDGE_SECONDS", "20"))
DRYX_EARLY_EDGE_EDGE = float(os.getenv("DRYX_EARLY_EDGE_EDGE", "0.20"))
DRYX_EARLY_EDGE_SHARES = float(os.getenv("DRYX_EARLY_EDGE_SHARES", "5"))
DRYX_TARGET_USD = float(os.getenv("DRYX_TARGET_USD", "1.0"))            # 单笔目标金额
DRYX_DAILY_LOSS_LIMIT = float(os.getenv("DRYX_DAILY_LOSS_LIMIT", "50.0"))  # 每日已实现亏损停手限额
DRYX_SPREAD_MAX = float(os.getenv("DRYX_SPREAD_MAX", "0.03"))   # 进场允许的最大买卖价差（0=不限制）
DRYX_DEPTH_MIN = float(os.getenv("DRYX_DEPTH_MIN", "5.0"))      # ask 侧最少可成交份数（0=不限制）

STALE_SECONDS = float(os.getenv("STALE_SECONDS", "3.0"))
REDISCOVER_SECONDS = float(os.getenv("REDISCOVER_SECONDS", "15.0"))
# 旧市场最后 N 秒内把发现轮询压到 1s，避免新市场开盘后出现十几秒数据空白
REDISCOVER_FAST_SECONDS = float(os.getenv("REDISCOVER_FAST_SECONDS", "30.0"))
LOG_PATH = DATA_DIR / "bazhuai_dry.jsonl"
# 数据包分档：按北京时间每 N 小时一个 jsonl（如 bazhuai_live_20261129_16.jsonl）。
# 只在新市场开盘时切换文件，同一场数据始终写在同一份，便于看板按 slug 精确定位。
JSONL_ROTATE_HOURS = int(os.getenv("BAZHUAI_JSONL_ROTATE_HOURS", "8"))

# 实盘执行（仅 run.py --mode live 且三重确认通过时生效）
LIVE_SLIPPAGE = float(os.getenv("LIVE_SLIPPAGE", "0.03"))        # 买单滑点上限
LIVE_SELL_SLIPPAGE = float(os.getenv("LIVE_SELL_SLIPPAGE", "0.02"))  # 卖单滑点下限
