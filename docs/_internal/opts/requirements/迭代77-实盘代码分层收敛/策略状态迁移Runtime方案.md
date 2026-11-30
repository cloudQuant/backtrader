# 迭代 77：取消回测持久状态与实盘策略状态迁移 Runtime

> 2026-11-30 用户已进一步确认“按方案实施代码迁移”；状态：**开发完成 / 本地验证通过；Windows 与 SimNow 未验收**。本文是当前迭代 77 的增补方案；与早前 D62-04b2、I77-26/27 及 L0 状态保留方案冲突时，以本文为准。历史记录和冻结证据不改写。

## 1. 决定与范围

1. 普通回测不需要策略目录持久状态。取消回测和实盘订单共用递增序号的要求，不因目录相同共享身份、锁、序号或文件；回测订单继续使用框架原有 `Order.ref`，不新增其他持久编号。
2. `backtrader/_strategy_state` 的策略本地持久状态实现迁入 `bt_api_runtime`，旧目录退役。Runtime 持有身份、持久序号、原子文件、审计、锁及相关文件协议；BT 只保留需要操作 BT 对象的投影和经明确设计的公开调用端口。不得简单复制两份状态实现。
3. 本次目标是 `_strategy_state` 及其调用闭包。`backtrader/brokers/btapi_state` 的 pending、waiting、snapshot、Gateway 业务状态及 CLI 不因目录迁移自动全部搬走：逐符号清点，状态持久化共同基础归 Runtime，BT 交易状态投影及既有 owner 按实际责任设计，新增迁移必须有明确目标。通知 journal、SDK、Gateway、Risk、Execution 的既定权威边界不变。
4. 取消回测共享**不取消实盘本地序号**。实盘 pending、waiting、Gateway 等若依赖其连续性，仍须维持原身份、顺序、去重、恢复和并发约束。
5. 用户已明确授权按本方案实施代码迁移、同步调用方/测试/文档并验收；原“只修改计划”的限制由本次确认替代。未授权自动升级真实策略目录、重置高水位、清空未决记录、重新执行已消费的交易调用或操作账户。

## 2. 背景与已替代合同

迭代 62 的 D62-04b2 曾要求同目录/UUID 的回测和实盘共用序号，`768747fe4` 因此给 `BackBroker` 增加可选 `strategy_dir`；迭代 77 的 `135033bf8` 将共享代码抽到 `_strategy_state`。当前默认 `strategy_dir=None` 不创建状态，但启动仍构造状态接口；非空目录会初始化/读取身份与序号，首次身份初始化还涉及空的 pending/waiting 同伴文件。上述是迁移前源码事实；本轮已移除此回测状态路径。

本决定替代 D62-04b2 对回测/实盘共享序号的要求，以及迭代 77 中“非空 `strategy_dir` 的回测保留持久身份/序号”“回测 L0 默认状态实现”“所有基础 Direct 不依赖 Runtime”的相应表述；不追溯改写历史签收。历史测试通过不等于新目标已完成。

## 3. 目标设计与依赖

### 3.1 回测

- 删除 `BackBroker` 的策略目录持久化参数及其语义、`_local_sequence`、状态端口注册与生命周期、`_open_local_sequence` 以及 `submit` 写入 `local_seq` 的路径。`strategy_dir` 旧参数是破坏性变更，应按参数系统验证为明确不支持，不能静默接受后写盘或暗中改变语义；同步所有活动调用方、文档、示例和测试。
- 保持回测本来的 `Order.ref`、订单通知、成交、现金、持仓及多 Feed 时钟行为。无策略目录身份初始化、状态文件读写、Runtime/SDK 实盘模块导入及跨运行持久序号；测试通过受控路径监测实际文件访问，而不只检查最终目录为空。
- `backtrader/channel.py` 的同名内存 `_strategy_states` 是不同功能，不在删除范围。用户策略自行管理的其他文件不属于本方案所称框架状态。

### 3.2 实盘与 Runtime

- 实盘状态接口由应用/Runtime 组合根显式装配，Direct、Gateway 以及状态初始化/恢复/管理入口凡使用本状态能力均须具有匹配版本 Runtime。缺包、版本和端口预检须在状态写入及交易相关副作用前完成；逐调用链说明此前允许的只读行为并验证失败后已取得资源的清理。未安装、未注入、初始化失败、身份校验失败或资源释放不确定时，按既有安全合同明确失败或保留资源；不得静默跳过持久状态、恢复或写入准入。无状态的其他路径是否存在须逐调用链证明，不预先承诺其可交易。
- 默认回测和 BT 基础包不声明 Runtime 强制安装依赖。Runtime 当前已依赖 BT，禁止增加 BT 安装元数据对 Runtime 的反向硬依赖形成环；通过惰性公开接口/依赖注入组合，验证两包导入顺序、生命周期和清理。涉及实盘的可选安装方式、版本范围与错误信息在实现前冻结，版本号在候选构建时依据实际接口变化确定，不假定既定候选已发布。
- Runtime 管理本地状态，不因此取得 provider 事实、账户授权或 Gateway/Risk/Execution 权威。Runtime 可位于策略进程负责本地状态；监督者保持既有受限角色，不因迁移取得状态写者或交易权限。策略进程状态写者与监督进程自身控制目录写者分列。
- `sequence.py` 的 `restore_ref_basis()` 当前直接操作 BT `OrderBase.refbasis`：Runtime 保管持久高水位和跨进程序号，BT 或明确的 BT 公开适配器负责框架 ref 投影；恢复须在创建相关订单前完成，设计并验证多 session 启动及恢复与订单构造并发边界，不能假定仅串行化恢复调用就能阻止其他线程构造订单。覆盖高水位不倒退、重启、子类 shadow、类型与锁，不能令 Runtime 底层隐式反向依赖 BT 私有对象。Gateway 消费者现有精确 `SequenceAllocator` 类型检查必须迁移到唯一可信新类型或经验证的受信端口，不能放宽身份校验。
- 现有 `read_strategy_identity`、异常、CLI 与监督 first-init/read 契约逐项登记新 owner 和调用方。CLI 可以迁移或由受支持入口转接，依 D7 同步改写全部活动调用者，不要求保留旧 Python 导入壳；但真实状态文件的可读取性、错误语义和监督权限必须验收。

## 4. 文件协议、升级与回退

迁移前以脱敏合成样本及现有公开测试，冻结 `identity.json`（UUID、主机/目录、账户绑定、模式和版本）、`sequence.json`（local_seq 与 ref 高水位）、`pending.json`、`waiting_orders.json`、审计、持仓快照、Gateway 状态及相关锁文件的实际路径、schema、类型与调用协议。涉及状态的精确目录、CLI、旧 reader/writer 及权限以代码盘点为准；无根据不改文件名或 schema。

- 已有同目录回测曾消耗的历史高水位视为既有状态：实盘升级从可信持久高水位继续，允许存在历史空洞，不能归零、回收或据此推断订单来源。旧 identity、pending、waiting、snapshot 与 UNKNOWN 不得丢弃或自动判定完成。
- 优先实现新 Runtime 对旧格式的读取与续写；确需转换时先形成离线可检查、幂等、失败关闭的版本迁移方案，验证全部相关文件的一致性、崩溃中断和恢复，未知版本拒绝。历史上仅由回测初始化且尚未绑定账户的目录，实盘仍须遵循显式 first_init、空仓及账户绑定校验，不得借迁移绕过或自动清理，并以旧文件样本验证。不得对活动策略目录自动移动、复制、重建、覆盖或删除。
- 保留或经验证等价替代原子写、根协调锁及 `coordination → run → identity → store/audit` 锁顺序、权限、身份与 mode 检查。POSIX 与 Windows 锁/ACL 分别验证；不将本地锁声称为跨主机或网络文件系统保证。
- 升级和回退必须由部署者确认策略停止与锁释放后执行，旧、新 writer 不得并发写同一目录。逐版本记录 BT、Runtime、合同包、SDK 制品及旧数据互读能力；回退必须先证明旧版本可安全读取新写入格式，否则禁止直接回退并给出不修改原目录的恢复处理步骤。不得自行处理 retained host。

## 5. 任务卡（已进入实施）

| ID | 任务 | 交付及检查 |
|---|---|---|
| I77-S01 | 盘点跨仓调用与协议 | 列出 `_strategy_state` 全部符号、BT/Runtime/合同包、CLI、动态导入、示例、测试、异常与类型身份；固定各数据和锁的 owner、路径、schema、初始化/恢复时序。 |
| I77-S02 | 回测移除状态 | 删除 BackBroker 上述参数、端口和持久分配逻辑；迁移活动消费者；保留常规订单/ref 行为，旧参数明确报错。 |
| I77-S03 | Runtime 唯一状态实现 | 迁移 atomic、coordination、windows、audit、identity、companions、sequence 和实际需要的公共读取能力；BT ref 适配留框架。确认安装依赖、无循环导入及异常唯一身份。 |
| I77-S04 | 实盘接线与接口 | 同步 `brokers/btapi_state`、Gateway stream/projection、Store gateway 配置、BT 顶层只读入口、Runtime first-init/监督、CLI、示例及测试；受信类型/端口和关闭顺序明确。缺失 Runtime/端口时安全失败。 |
| I77-S05 | 存量恢复与并发 | 旧文件互读、现有高水位接续、未决恢复、锁顺序、权限、双进程竞争、故障注入及中断升级/回退证明；不触碰真实目录。 |
| I77-S06 | 统一验收 | 重新构建匹配候选并执行 §6；记录源码、fake、隔离安装、Windows 与 SimNow 的独立证据和缺口；最终由用户验收。 |

## 6. 验收矩阵

| 场景 | 必需证据 |
|---|---|
| 回测隔离 | 默认及 LIGHT 导入、空 run、订单/撤单/通知、多 Feed、重复运行；无 `_strategy_state`、Runtime、SDK 实盘导入；不读写框架策略状态，不分配持久 `local_seq`，不改变实盘目录字节或高水位；旧参数明确拒绝。 |
| 实盘恢复 | Direct/Gateway 的首启、重启、已有历史高水位、并发分配、身份/账户/mode 不匹配、未知/损坏 schema、pending/waiting/snapshot 与 UNKNOWN 的延续；不得因回测脱钩而删除任何现存状态。 |
| 锁与升级 | 独立进程同目录互斥、重绑/归档竞争、写入中断与恢复、旧新 writer 禁止并发；锁顺序、超时、权限，POSIX/Windows 分别记录。 |
| 组合与缺包 | BT 单独安装可运行回测；显式安装 Runtime 后实盘状态入口可组合；缺包、缺端口、错误版本与初始化失败明确报错并 fail-closed；CLI、公开 reader、精确类型、异常映射、打包/导入来源及清理顺序有效。 |
| 回归与发布 | BT 订单、通知、成交、持仓、cash 与 Direct/Gateway FAKE；Runtime Session、监督和受限 first-init；隔离 wheel/sdist 从真实候选验证依赖和入口。SimNow 第一套 `30001/30011` 与 Windows PowerShell 5.1/ACL 证据分开记录，未执行标 NOT_RUN。 |

历史同目录共享序号测试按新合同改写或退役，不能把旧金样通过冒充新验收；任何历史接受的真实调用和冻结证据不重跑、不改写。整体开发完成后按统一候选执行，不以文档完成或源码迁移冒充账户验收。


## 7. 本次实施落点与接口冻结

本阶段基于已完成本地验收的 run_control 检查点继续：Backtrader `62dddf1ff`（实现 `dbed8289b`）、Runtime `278d2cc`、SDK 调用方 `1877b397`。该阶段 5128/1278/725/66 项源码分组及 244 项安装包检查仅属于旧候选，不能计为本阶段通过。

| 项目 | 本次确定接口 / owner | 约束 |
|---|---|---|
| 通用策略状态 | `bt_api_runtime.strategy_state`，`STATE_API_VERSION = 1` | 唯一 atomic、coordination、windows、audit、identity、companions、sequence 实现；无 BT 对象依赖。 |
| 持久序号 | Runtime `SequenceAllocator` | read/allocate/observe_ref、UUID、目录绑定、文件 schema 和高水位保留；删除操作 BT 的 `restore_ref_basis`。 |
| BT ref 投影 | `backtrader.order.restore_order_ref_basis(high_water) -> int` 与 `OrderRefError.code` | 与 OrderBase 构造取号共用进程锁；严格非负 int、拒绝 bool，拒绝 refbasis 子类 shadow；不回退。相关订单必须在恢复完成后创建，不追溯修改已有对象。 |
| 实盘适配 | `backtrader.brokers.btapi_state` 中明确的 BT 适配 | 精确识别 Runtime 唯一 SequenceAllocator，读取高水位并调用框架公开接口；框架错误映射既有状态错误，不放松 Gateway type/UUID/path 检查。 |
| 身份读取 | Runtime `strategy_state.identity_port.read_strategy_identity` / `RuntimeIdentityReader` | 直接返回合同包唯一 IdentityRead/IdentityState/UnitIdentity；五态与只读语义保留，无另一份 DTO。 |
| 中立合同 | `bt_api_run_contracts` | 保留协议和 DTO；移除依赖 BT 旧入口的 BacktraderIdentityReader 适配器，不改成合同包反向依赖 Runtime。 |
| BT 根入口 | 删除 `backtrader.read_strategy_identity` | 调用者迁移到 Runtime 的公开 reader，不保留旧目录或导入转发壳。 |
| CLI | 保留 `python -I -m backtrader.brokers.btapi_state gateway-init` | CLI 仍含 Gateway/BT 状态组合，内部使用 Runtime 持久基础；监督端的严格 receipt、身份复读、inode/hostname、限权和清理合同不变。 |
| 版本与安装 | 本轮候选 BT 2.2.0 / Runtime 0.4.0 / Contracts 0.3.0 | Runtime 要求 BT>=2.2,<3 与 Contracts>=0.3；BT 基础分发不增加 Runtime 硬依赖。使用实盘状态需显式安装匹配 Runtime，预检 API exact-int 1 与所需符号，缺失不回退。 |

仅删除 BackBroker 参数声明不足以拒绝旧参数：当前参数系统会丢弃未知 kwargs，因此实现须在进入参数处理前显式检查 `strategy_dir`，包括显式传入 None。回测只保留原有进程内 Order.ref，仍可在同一进程连续递增；不承诺每次 run 从 1 开始。

新的共享锁保护“恢复高水位”和“构造订单取号”的线性化点，恢复读取在 Runtime、框架 counter 变更在 BT；不把进程内锁宣称为跨进程 Order.ref 权威。跨进程持久 local_seq 与各策略 run/coordination 锁仍由 Runtime 承担。

## 8. 开发与验收记录

2026-11-30：S01 已完成 BT 侧 10 模块、18 个外部调用文件及跨仓 reader/CLI/类型检查的静态盘点；S02–S04 的代码与调用方已迁移，旧目录及旧 reader/回测端口删除。S05 已补齐合法旧目录经 Direct 的 first-init/空仓/UNKNOWN 恢复与顺序回退互读；S06 已完成新候选源码回归、隔离发行包及真实旧包互读验证，结果见[本轮实施与验收](策略状态迁移实施与验收-2026-11-30.md)；Windows/SimNow 单列 NOT_RUN。真实策略目录、账户和 retained host 未触碰。

### 8.1 开发细节与部署切换

- `BackBroker(strategy_dir=...)`（包括 None）及 `set_param("strategy_dir", ...)` 均报 TypeError；手工给动态 `p` 添加同名属性不启用任何状态功能。
- 所有显式 `DirectBtApiStore.start()`（包括 market-data-only）、autostart、Gateway start、初始化 CLI，以及 package calendar seed 写入前都检查 Runtime 状态 API。普通无 autostart/seed 的 Direct 构造仅准备本地内存，不代表可无 Runtime 启动。ServiceReadOnlyStore 和回测不要求 Runtime。
- Order.ref 恢复和普通构造共锁；fork 子进程重建本地锁。外部直接改计数器、并发定义或修改 refbasis 子类不属于该同步合同；进程内 ref 与 Runtime 跨进程 local_seq 的职责不同。
- RunStatusWriter 复用 Runtime.strategy_state.atomic，删除 run_control/_file_io.py 的重复文件实现；文件 schema 保留，JSON 空白排版不构成协议。
- 部署时停止并确认旧 writer/锁已释放，备份完整策略目录，整套安装匹配版本，再按既有 first-init/账户绑定/恢复准入启动。历史 UNKNOWN、pending/waiting 及高水位保持，不自动清理。发现异常时停止新 writer，保留目录和诊断；回退仅使用已验证可互读的整套旧制品，未证明互读时保留现场并处理恢复，不复制空状态覆盖。下述合成演练不授权操作真实目录或 retained host。

### 8.2 最终结果

BT 综合 5162 passed/7 skipped、策略 1278 passed；Runtime 745 passed/1 skipped；Contracts 118 passed；SDK 66 passed/1 skipped。安装 core/SDK × default/LIGHT 共 224 passed/2 skipped，四探针与两环境 pip check 均通过。跳过项及 26 项既有 mypy 错误、平台/账户缺口和提交信息见本轮验收记录。全部实现及关联文档已本地提交，未推远端。
