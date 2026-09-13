# 架构说明

## 业务目标

对电子科技大学「云中成电」当前登录账号**已绑定**的寝室，周期查询剩余电费；将采样写入本地历史；当金额 ≤ 阈值时，向订阅邮箱发送提醒。可选 Web 仪表盘与容器内刷凭据。

## 运行时拓扑

```text
┌─ roominfo (runtime image) ──────────────────────────────┐
│  webapp.py  Flask :8080                                 │
│    ├─ Token 登录 / 仪表盘 / Chart.js                    │
│    ├─ /api/status|latest|history|analytics|events|query │
│    └─ /api/auth/start|stop|status                       │
│  monitor.py  schedule 线程                               │
│    └─ getInfo.UESTCLogin → /site/bedroom                │
│         ├─ history.py (SQLite samples + events)         │
│         └─ emailSend (阈值告警)                         │
│  ONLINE_BROWSER_REFRESH=false  （Plan A）               │
└───────────────────────┬─────────────────────────────────┘
                        │ volume: ./data
                        │  session · history.db · auth_status
┌───────────────────────▼─────────────────────────────────┐
│  roominfo-auth (auth image, profile)                    │
│  Xvfb :99 · x11vnc · websockify/noVNC :6080             │
│  auth_worker.py → bootstrap_headful_playwright          │
│  install_browser_auth → data/.uestc_session.json        │
└─────────────────────────────────────────────────────────┘
```

## 数据流（查询）

```text
schedule / POST /api/query
    │
    ▼
MonitorService.query_once
    │  恢复 ONLINE_SESSION_FILE Cookie
    │  （主容器不启用浏览器刷新）
    ▼
GET https://online.uestc.edu.cn/site/bedroom
    │  e=0, d={ fjh, syje, sydl }
    ▼
HistoryStore.add_sample  (+ 可选 recharge 事件)
    │
    ├─ 高于阈值 → 日志
    └─ 低于阈值 → SMTP 邮件 + alert 事件
```

## 门户接口

| 项 | 值 |
|----|-----|
| 方法 | `GET` |
| URL | `https://online.uestc.edu.cn/site/bedroom` |
| 鉴权 | 门户 Cookie；部分场景附加 `token` 头 |
| 成功 | `{ "e": 0, "d": { "fjh", "syje", "sydl" } }` |

旧地址 `eportal.uestc.edu.cn/.../queryRoomInfo.do` **已废弃**。

当前接口**不接受任意房间号**，只返回账号绑定寝室。

## 鉴权优先级（login）

1. 已保存的 session 文件 / Cookie 且 `/site/bedroom` 验证通过  
2. 本机 / auth 容器 `ONLINE_BROWSER_REFRESH=true` 时，用 Playwright state 刷新  
3. 账号密码 CAS 登录（`encrypt.js` + 可选 MFA 引导）  

**主服务 Plan A 关闭第 2 步**，避免在无 GUI / 高风险 IP 上进入 MFA 死循环。

## 为何要 Plan A + 可选 auth 容器

实测：纯 `requests` 走完微信/短信后，IDAS 风险模型仍可能再次要求 MFA。  
真实 Chromium 完成“信任此浏览器”后导出的 Cookie，在服务器上可稳定查询一段时间。

| 角色 | 职责 |
|------|------|
| 主容器 `roominfo` | 只读 session、定时查询、历史、邮件、仪表盘 |
| 按需 `roominfo-auth` | noVNC 完成 MFA，写回共享 session |
| 本机工具 | 仍可用 `bootstrap_browser` / `refresh_credentials` |

## 组件职责

| 模块 | 职责 |
|------|------|
| `webapp.py` / `main.py` | Flask 仪表盘 + 调度线程入口 |
| `monitor.py` | 查询、写历史、发邮件 |
| `history.py` | SQLite samples / events |
| `analytics.py` | 稳健日耗估计、充值/断采过滤、MAD 异常抑制、滚动回测/自动校准、阈值到达预测 |
| `auth_control.py` | 刷凭据状态与 compose 启停（可选） |
| `auth_worker.py` | auth 容器内有头登录 worker |
| `getInfo.py` | 登录态、查询、session 持久化 |
| `emailSend.py` | SMTP 发送（默认 465 SSL） |
| `env.py` | 环境 / `.env` 配置 |
| `browser_session.py` | CDP / Playwright / headful 会话 |
| `bootstrap_browser.py` | 本机可见浏览器首次引导 |
| `refresh_credentials.py` | 本机自动刷新并导出 |
| `index.py` | 兼容入口 → `webapp` |

## Web 鉴权

- `WEB_AUTH_TOKEN` 非空：登录页或 `Authorization: Bearer <token>`  
- 空 token：仅建议内网调试（仪表盘会提示）  
- Compose 默认绑定 `127.0.0.1:3032`（dashboard）与 `127.0.0.1:3033`（noVNC）

## 仪表盘分析

- 图表支持综合双轴趋势、余额趋势、电量趋势、日用电、日花费五种模式。
- 日用电 / 日花费按相邻有效采样的下降量累计；余额或电量上升视为充值 / 重置边界，不会抵消已发生的消耗。
- `GET /api/analytics` 最多读取最近 90 天历史，但不会固定使用整个范围。模型在 `5/7/10/14/21/30/45/60/90` 天候选窗口中动态选择可信度最高的一段，因此图表的 24h / 7d / 30d / 全部筛选仍不会干扰预测。
- 动态窗口同时评估有效采样覆盖率、有效日比例、长断点比例、walk-forward 下一日耗用误差，以及整个窗口相对最近 5 个有效日的消费状态漂移。历史缺失、假期低用量或旧生活状态不会因为时间更长而自动获得更高权重。
- 选定窗口后再按日聚合消耗率、忽略超过 6 小时的断采区间，以 MAD 限制异常日影响，并在 `2/3/5/7/10/14` 天半衰期候选中做 walk-forward 回测选择近期权重；误差近似等价时优先 5 天先验，避免噪声过拟合。
- API 同时返回动态窗口大小、有效日数、覆盖率、回测 MAE/MAPE、选中的半衰期、置信度、预测区间与预计耗尽时间；余额预测以 `LOW_BALANCE_THRESHOLD` 为目标值，而不是错误地外推到 0 元。
- 当有效历史不足时返回低置信度或不预测，避免用少量采样制造过度精确的结果。
- 当余额仍高于静态阈值、余额预测为中/高置信度且预计在 `PREDICTIVE_ALERT_DAYS` 内跌到阈值时，监控提前发送趋势预警；`PREDICTIVE_ALERT_COOLDOWN_HOURS` 防止重复邮件。
- 趋势图直接标注充值、低余额、趋势预警、查询失败、会话异常事件；高频失败事件会做短窗口折叠，避免标记淹没曲线。
- 会话失效沿用 NAS 已验证的连续失败 grace：失败窗口与最近通知时间写入 `data/session_failure_state.json`，容器重启不会把 12 小时等待窗口清零。

## 限制与风险

- 学校可随时吊销会话或再次要求 MFA  
- Session 泄露 = 账号门户权限泄露  
- 邮件依赖第三方 SMTP 可达性  
- noVNC 暴露面等同于远程桌面，务必 loopback / 短时 / 隧道  

## 扩展点

- 多收件人：在 `data.json` 增加数组元素  
- 改阈值 / 间隔：改 `.env` 后重启容器  
- `AUTH_MODE=docker` + 挂载 docker.sock：可从仪表盘直接起 auth（进阶，注意安全）  
