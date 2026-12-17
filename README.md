# Polymarket BTC 5m Engine & Prediction

这是一个针对 **Polymarket 5 分钟 BTC 涨跌二元市场** 的量化研究与交易引擎。

## 核心模块

- **信号引擎**：多规则并行（交叉、回撤反转、错价回补、末段收敛等），带同侧去重、连输暂停、时段闸门等风控；
- **回测框架**：逐秒回放历史行情，严格按规则重新触发，区分因果触发与事后筛选；
- **实时看板**：规则级盈亏、连赢连输、时段分布、拒单原因归因；
- **波动状态门控**：基于波动率与特征一致率的入场过滤，输出拒绝原因便于归因。

其中有些思路或模块来自 GitHub 上公开的仓库，借鉴并直接使用于这个代码库中。

## 项目结构

```text
polymarket-btc-5m-engine/
├─ README.md
├─ LICENSE                  # MIT 或 Apache-2.0
├─ .gitignore
├─ requirements.txt
├─ engine.py                # 主引擎
├─ config.py                # 参数定义
├─ runtime_params.py        # 热改参数边界
├─ feed.py                  # 行情接入
├─ live_exec.py             # 下单执行
├─ slot_gate.py             # 时段闸门
├─ dashboard.py / dashboard.html   # 看板，实时显示交易过程,请激活本地访问地址
├─ backtest/                # 回测脚本
├─ research/                # 形态画像、归因分析
├─ yuce/                    # 预测模型与 regime gate
├─ docs/
│  ├─ STRATEGY.md           # 规则说明
│  ├─ FINDINGS.md           # 已验证结论（含负期望的）
│  └─ ARCHITECTURE.md
└─ data/
   └─ .gitkeep              # 只留占位，数据不进仓库
```

## 项目定位

本项目定位是 **研究工具**：大部分公开结论是负期望的，代码价值在于提供一套可复现的验证方法论，而不是一个可直接盈利的机器人。

## 版权与使用

本项目不设版权限制，采用 [The Unlicense](LICENSE) 协议，已贡献至公共领域。任何人都可以自由使用、复制、修改、合并、发布、分发、再许可或销售本软件，无需署名或保留版权声明。

