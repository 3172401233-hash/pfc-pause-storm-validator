# pfc-pause-storm-validator

RoCE 网络 PFC（Priority-based Flow Control，IEEE 802.1Qbb 风格）暂停风暴
**离散时间片模拟器**：实现按优先级的 PFC 状态机与端口队列模型，输入优先级、
pause 帧、队列水位、headroom、端口速率和拥塞事件，逐时间片计算 pause 的
逐跳传播、pause 刷新、丢包/headroom 耗尽、死锁环与链路恢复，并输出暂停
风暴路径、耗尽端口和恢复顺序。

> **免责声明：本仓库中的所有 PFC PAUSE/XON 帧、数据帧、队列、速率与
> 事件均为软件模拟的抽象对象，不抓取、不发送、不解析任何真实网络报文，
> 也不与真实交换机/网卡交互。** 数值用于教学、算法验证与回归测试，
> 不代表任何具体厂商芯片的硬件行为。

## 为什么需要它

RoCE 依赖无损网络：接收端队列越过 XOFF 水位时向发送端回送 PFC PAUSE，
令其按优先级停止发送。当一个拥塞端口连续发送 pause 时，暂停会逐跳向上游
传播，形成**暂停风暴**；在环形拓扑中 pause 依赖可能成环，refresh 又不断
续期，最终形成 **PFC 死锁**。若 pause 传播期间的 in-flight 数据超过
`XOFF + headroom`，队列尾部丢包；headroom/控制缓冲耗尽后，连 PFC 控制帧
本身也可能被阻塞，导致上游“收不到 pause → 继续发送 → 更多丢包”的恶性
循环。本模拟器把上述过程变成确定性、可断言、可回归的时间片仿真。

## 环境与运行

- Python **3.8.2+**（代码仅使用标准库，无第三方依赖；已在 CPython 3.8.16
  与 Python 3.14 下分别运行全部测试）。

```bash
# 运行全部单元测试（45 个用例）
python -m unittest

# 等价的发现式运行方式
python -m unittest discover -s tests -v

# 运行全部内置演示场景并打印中文报告
python -m pfc_sim demo

# 运行单个场景，打印文本报告
python -m pfc_sim run scenarios/single_port.json

# 运行场景并导出完整 JSON 报告（含逐 tick trace / frames / log）
python -m pfc_sim run scenarios/headroom_exhausted.json --out report.json

# 只导出 JSON、不打印文本
python -m pfc_sim run scenarios/multi_priority.json --out mp.json --quiet
```

`run` 的场景参数既可以是文件路径，也可以是 `scenarios/` 下的场景名
（如 `single_port.json`）。

## 目录结构

```
pfc_sim/
  model.py          # 配置数据类、JSON 场景加载与校验、bps->B/tick 换算
  state_machine.py   # 单 (端口, 优先级) PFC 状态机：拥塞断言 FSM + 接收门控定时器
  engine.py          # 时间片引擎：相位调度、帧传播、队列服务、丢包、守恒记账
  analysis.py        # 风暴路径/死锁环/耗尽端口/恢复顺序分析 + 中文报告渲染
  cli.py             # `python -m pfc_sim run|demo`
  __main__.py
scenarios/
  single_port.json         # 4 端口链：单端口拥塞 -> 风暴传播 -> 恢复顺序
  ring_deadlock.json       # 4 端口环：循环死锁 + r3 出口链路恢复解环
  headroom_exhausted.json  # headroom 耗尽 -> refresh 控制帧被阻塞 -> 丢包
  multi_priority.json      # P3 拥塞暂停而 P4 完全不受影响（优先级隔离）
tests/               # 45 个 unittest 用例（状态机/单端口/环路/headroom/多优先级/事件/CLI）
README.md
```

## 模型约定

### 时间与单位

- 时间以整数 **tick（时间片）** 为单位，场景可用 `tick_us` 声明一个 tick
  的物理时长（默认 1 µs）。
- 队列水位、headroom、丢包均以**字节**计；端口速率以 **字节/tick** 计。
  JSON 中可直接给 `rate`（B/tick），或给 `rate_bps`（bit/s），加载时按
  `bytes_per_tick = rate_bps * tick_us / 8_000_000` 取整换算
  （100Gbps + 1µs = 12500 B/tick，25G = 3125，10G = 1250）。
- 所有随机过程均不存在：同一场景多次运行结果完全一致。

### 拓扑与方向

- `LinkConfig` 是**有向数据链路** `src -> dst`：数据从 `src` 端口队列发送，
  经 `delay` 个 tick 到达 `dst` 端口队列。
- PFC PAUSE 在同一链路上**反向**传播：当 `dst` 的某优先级队列在服务排空后
  仍高于 `xoff` 时，`dst` 生成 pause 帧（`sender=dst, receiver=src`），
  经 `delay` 后到达 `src`，武装 `src` 对该优先级的发送门控定时器。
- 每个端口至多一条入链路、一条出链路，因此拓扑是若干**有向路径（链）**或
  **有向环**，正好覆盖单端口拥塞链与 PFC 死锁环。
- 终端端口（无出链路）的队列按其 `rate` 排空到“目的端”（sink）；中间端口
  也可配置 `sink_rate` 表示额外的本地出口（如直连服务器/上行口），用于
  环场景中可恢复的拥塞根。

### 每个 tick 的相位（确定性顺序）

1. 执行本时刻的定时事件（拥塞/恢复/链路状态/外部注入 pause）。
2. 投递到期的 PauseFrame，更新接收端口的门控定时器（duration=0 即 XON 立即清零）。
3. 投递到期的数据 chunk，加入目的端口队列。
4. 施加外部注入流量（`injections`）。
5. **服务队列**：终端端口排空到 sink；中间端口在链路 up 且该优先级门控
   开放时按速率发送到出链路（可选本地 sink 先排空）。
6. **Headroom/硬限检查**：服务后水位超过 `xoff + headroom` 的部分按尾丢
   丢弃，标记该 `(端口, 优先级)` headroom 耗尽并记录首次耗尽 tick。
7. **PFC 状态机评估**：基于服务后的最终水位决定发 `assert`（首次越 XOFF）、
   `refresh`（按 `refresh_interval` 周期续期）或 `XON`（水位回落到
   `xoff` 以下的 `xon` 迟滞线）。
8. 所有门控定时器减 1，记录该 tick 的快照。

> 关键设计：PFC 阈值在**队列服务之后**评估。若一个端口能在同一 tick 内把
> 到达流量全部排空，期末水位为 0，就不会产生虚假 pause；只有持续过载
> （服务后仍积压）才触发 PFC。

### PFC 状态机

每个 `(port, priority)` 持有两个相互独立的轴（`pfc_sim.state_machine`）：

- **本地拥塞 FSM**：`NORMAL -> ASSERTING`（`water >= xoff` 发 assert），
  `ASSERTING -> NORMAL`（`water <= xon` 发 duration=0 的 XON）；滞回区间
  内保持断言，并每 `refresh_interval` 个 tick 发一帧 refresh，帧时长为
  `pause_duration`。校验保证 `xon <= xoff` 且 `refresh_interval <=
pause_duration`。
- **接收门控定时器**：收到 duration>0 的 pause 时
  `tx_timer = max(tx_timer, duration)`（refresh 续期/延长，较短帧不截断
  现有暂停）；收到 duration=0 立即清零；每 tick 末减 1。duration=D 的帧在
  tick `t` 送达后，恰好阻塞 `t..t+D-1` 共 D 个 tick 的发送。

PFC 按优先级独立：P3 的 pause 不会门控 P4 的发送（见
`scenarios/multi_priority.json` 与 `tests/test_multi_priority.py`）。

### Headroom 与控制帧阻塞

- 硬限 `limit = xoff + headroom`；超过硬限的字节计入 `bytes_dropped`。
- 场景开关 `control_blocking`（默认 `true`）：若生成 PFC 帧的
  `(端口, 优先级)` 在本 tick 已处于 headroom 耗尽状态，或对应链路 down，
  则该控制帧被标记 `blocked`、不进入传播队列，并写入
  `control_blocked_frames` 与日志 `control_blocked`。这模拟“缓冲/headroom
  耗尽后正常控制流量也被阻塞”的现象；`scenarios/headroom_exhausted.json`
  与 `tests/test_headroom.py` 用精确算术验证了该反馈。

### 死锁环与链路恢复

- 分析器从**已送达**的 pause 边构建传播图（方向为 pause 旅行方向
  `拥塞端口 -> 上游端口`）。出度至多 1，因此：
  - 无入边的发送方为风暴根，沿边得到**线性风暴路径**
    `[根, 上游1, ..., 末端端点]`；
  - 图中的有向环即为**死锁环**，报告环上各端口期末定时器：若全部 >0 且
    存在持续 refresh，则 `deadlocked_at_end=true`。
- 恢复事件 `recover`（清除端口速率/sink 覆盖）、`link_up`、`link_recover`
  （链路复位：置 up、取消该链路上在途 pause 帧、清零链路 src 端口门控）
  构成恢复锚点。分析器沿风暴路径按因果顺序生成 `recovery_order`：根端口
  通常先发出 XON（`via=xon`），末端无上游链路的端点以快照水位/门控清零
  （`via=snapshot`）计时。环场景中恢复根（事件目标）会把环路径旋转到
  根端口开头，得到 `r3 -> r2 -> r1 -> r0` 的解环顺序。

### 字节守恒

每个场景满足：

```
初始水位 + 注入字节 = 期末水位 + 丢包 + 沉底排空 + 期末在途数据字节
```

`Simulator.conservation_gap()` 返回差值；全部内置场景与测试均断言 gap=0。

## 场景 JSON 输入

顶层字段：`name`、`steps`、`tick_us`、`control_blocking`、`description`、
`ports`、`links`、`injections`、`events`。

`ports[]`：

| 字段 | 含义 |
| --- | --- |
| `port_id` / `node` | 端口唯一标识 / 所属节点名 |
| `rate` 或 `rate_bps` + `tick_us` | 每优先级队列服务/发送速率（B/tick 或 bit/s） |
| `priorities` | 该端口承载的 PFC 优先级列表（0..7），如 `[3,4]` |
| `xoff` / `xon` | 触发 pause 的高水位 / 解除 pause 的低水位（字节，需 `xon<=xoff`） |
| `headroom` | XOFF 之后可吸收的缓冲字节；硬限 = `xoff+headroom` |
| `pause_duration` | pause 帧请求的暂停时长（tick） |
| `refresh_interval` | 拥塞期间 refresh 帧周期（tick，需 `<= pause_duration`） |
| `initial_water` | `{"3": 300}` 初始队列水位（用于预置拥塞/环） |
| `sink_rate` | 可选本地出口排空速率（B/tick，环恢复根使用） |
| `priority_configs[]` | 按优先级覆盖阈值/时序/独立 `rate`（多优先级不同调度） |

`links[]`：`link_id`、`src`、`dst`、`delay`（tick，>=1）、`up`（初始是否通）。

`injections[]`：`port`、`priority`、`bytes_per_tick`、`start`、`end`（可选）。

`events[]`（按 `time` 排序执行，同刻按文件顺序）：

| `type` | 关键字段 | 语义 |
| --- | --- | --- |
| `congest` | `target=端口`，可选 `rate`（默认 0）、`sink_rate` | 在 `time` 降低/停止端口服务或本地出口 |
| `recover` | `target=端口` | 清除该端口全部速率覆盖（拥塞/链路恢复） |
| `link_down` / `link_up` | `target` 或 `link` | 链路断开/恢复 |
| `link_recover` | `target` 或 `link` | 链路复位：取消在途 pause、清零 src 门控 |
| `inject_pause` | `link`、`priority`、`duration`（0=XON） | 直接注入一帧外部 pause/XON（满足“输入 pause 帧”） |

也可以直接用 Python 构造 `Scenario/PortConfig/LinkConfig/Injection/SimEvent`
（见 `tests/` 中的用法）。

## 输出报告

文本报告由 `pfc_sim.analysis.format_report` 生成；`--out` 导出的 JSON 含：

- `metrics`：注入/逐跳发送/队列接收/沉底/丢包/期末水位/在途字节，以及
  pause 帧发送、送达、阻塞、取消计数与守恒相关量。
- `storm_paths[]`：每条暂停风暴路径——`ports`（pause 传播方向）、`links`、
  `priority`、`kind=linear|cyclic`、`first_tick/last_tick`、
  `frame_count/assert_frames/refresh_frames/xon_frames`、`cyclic`、
  `deadlocked_at_end`。
- `deadlock_rings[]`：死锁环端口顺序、链路、期末各端口定时器、
  `deadlocked_at_end`。
- `exhausted_ports[]`：耗尽端口及每优先级首次耗尽 tick、峰值水位、
  `xoff/headroom/overflow_limit`、累计丢包、期末水位。
- `control_blocked_frames[]`：被阻塞的控制帧（tick、端口、链路、优先级、
  类型、原因）。
- `recovery_order[]` / `recovery_waves[]`：沿风暴路径的恢复顺序与每端口
  `recover_tick`、`via=xon|snapshot|unrecovered`；另有 `recovery_steps`
  （快照清零明细）与 `unrecovered`（期末仍未恢复的 `(端口,优先级)`）。
- `frames[]`：每一帧 pause 的完整生命周期（发送/到达 tick、是否送达/阻塞/
  取消、原因）。
- `log[]`：逐 tick 事件流（`pause_sent/pause_delivered/control_blocked/
  drop/congestion/recovery/link_*`）。
- `trace[]`：每个 tick、每个端口、每个优先级的水位、门控定时器、断言状态、
  headroom 用量、累计/当 tick 丢包与发送字节、pause 收发计数。

## Python API 示例

```python
from pfc_sim import load_scenario, Simulator, analyze, run_scenario

# 方式一：从 JSON 运行并得到带报告的结果
result = run_scenario("scenarios/single_port.json")
print(result.report["recovery_order"])

# 方式二：细粒度控制
scenario = load_scenario("scenarios/ring_deadlock.json")
sim = Simulator(scenario)
result = sim.run()
report = analyze(result)
assert sim.conservation_gap(result) == 0
print(report["storm_paths"])
print(report["deadlock_rings"])
print(report["exhausted_ports"])
print(report["recovery_order"])

# 方式三：用字典临时构造场景
result = run_scenario({
    "name": "mini",
    "steps": 20,
    "ports": [
        {"port_id": "h", "rate": 1000, "priorities": [3], "xoff": 1000},
        {"port_id": "sw", "rate": 100, "priorities": [3], "xoff": 20,
         "headroom": 50, "pause_duration": 8, "refresh_interval": 2},
    ],
    "links": [{"link_id": "l", "src": "h", "dst": "sw", "delay": 1}],
    "injections": [{"port": "h", "priority": 3, "bytes_per_tick": 120}],
    "events": [{"time": 5, "type": "congest", "target": "sw", "rate": 0}],
})
```

## 测试覆盖

`python -m unittest` 共 45 个用例，分组如下：

- `tests/test_state_machine.py`：XOFF 断言、XON 迟滞、refresh 节奏、
  门控定时器逐 tick 递减、XON 立即清零、refresh max 语义、链路恢复清门、
  配置校验。
- `tests/test_single_port.py`：单端口拥塞的精确传播时序（t=5 发帧、
  delay=1、t=6 门控关闭且零发送）、refresh 间隔与持续暂停、4 跳链风暴路径
  与 `dst -> sw2 -> sw1 -> h1` 恢复顺序、期末全清。
- `tests/test_ring.py`：4 节点纯环预置水位形成持久死锁（环检测、期末定时器
  全正、refresh 计数、t≥1 零数据发送）、恢复前中段死锁、带 sink 恢复的
  环按 `r3 -> r2 -> r1 -> r0` 解环且 1200B 全部经 sink 排出。
- `tests/test_headroom.py`：精确算术（注入 2400B、丢包 2130B、首次耗尽
  t=1、峰值 270、4 帧控制帧被阻塞、上游始终未被暂停、守恒差 0）以及随仓
  headroom 场景的完整故事。
- `tests/test_multi_priority.py`：P3 风暴而 P4 零 pause、P4 门控恒开、
  P4 sink 精确收到 1960B。
- `tests/test_events.py`：外部注入 pause/XON 的时长语义、link_down/up 停发
  与恢复突发、`link_recover` 取消在途帧并清门控。
- `tests/test_scenarios.py` / `tests/test_cli.py`：四个 JSON 场景全部可
  加载/运行/守恒；CLI `run`/`demo`/`--out`/错误路径与中文报告内容。

## 建模边界

- 这是**时间片、字节计数、单队列每优先级**的抽象模型，不模拟真实帧格式、
  量子（quantum=512bit）编码、调度仲裁、多路径路由、多端口扇出/汇聚或
  交换机共享缓冲的精细排队；速率按每优先级队列独立计。
- “headroom 耗尽即阻塞控制帧”是为复现题述现象而设的**显式可开关规则**，
  真实设备中控制帧的丢包/延迟取决于具体实现。
- 环死锁的自然解除需要环外出口（如 `sink_rate` 恢复）或显式链路复位
  （`link_recover`）；纯闭环、无出口、无复位时 refresh 会维持永久死锁，
  这与 PFC 死锁的工程认知一致。
- 所有输出均为模拟结果；如需对接真实网络，请使用真实遥测与厂商工具，
  不要把本仓库的数值当作实测结论。
