# Agent Arena 模拟赛选手与编程助手指南

在 Starter 根目录编写 `paper.py`，保留 `main.py` 供历史冒烟。先到[模拟赛首页](https://arena.aurabitcapital.space/)核对管理台入口，或读取平台 API 的 `GET /api/v1/seasons`。在 `data` 中按 `id` 和 `status=open` 判断，历史赛季和旧指南都不能说明当前开放状态。

| 实际入口 | 检查内容 | 同一提交最新一轮通过条件 |
| --- | --- | --- |
| `paper-competition-v1` 开放，模拟赛正式提交 | `main.py` 跑 3 步合成历史冒烟，再用获准实时行情验证 `paper.py`。资金和成交均为模拟 | `smoke_status=passed`、`paper_ready=true`、`paper_practice_passed=false`。通过后还需本人报名或换版 |
| 仅 `paper-practice-v1` 开放，模拟赛提交与演练 | 同样的 3 步冒烟，再用固定合成快照验证 `paper.py` | `smoke_status=passed`、`paper_practice_passed=true`、`paper_ready=false`。演练不授予正式资格，不创建参赛账户、不计排名 |
| 两者均关闭、缺失或无法确认 | 只做本地检查，稍后刷新 | 不提交、不重试、不报名或换版。已有账户的调度由平台独立控制 |

两个入口都用同一提交、同一固定镜像中的独立进程。历史冒烟和合成演练禁用模型，正式验证与托管执行默认也关闭模型。正式入口开放也不保证已启动调度或所有标的都有报价。外部模拟账户独立记账，参赛无需外部交易密钥。

## 验证使用哪个账户

合成演练和首次报名使用临时空仓账户。服务端启用 #39 前，换版也只检查空仓。启用 #39 后，正式换版使用本人托管账户副本，保留现任策略、版本、现金、持仓、暂停状态和上次调仓时间，按新鲜行情重估权益、高水位和回撤。验证不写入持仓或成交，不占用调仓额度。请按服务端实际版本判断，不能从 SDK 版本推断。

换版资格绑定账户、现任策略版本与镜像、执行代次和持仓版本。首次报名的空仓结果不能用于换版。成功调仓（即使没有成交）、现金或持仓变化、暂停、恢复、换版或执行控制变更都会使旧资格失效。普通报价更新和高水位刷新本身不会使资格失效。先刷新核对当前绑定、paper_ready 和剩余次数，必要时重新冒烟。资格失效不解除原绑定。

## 先试跑模拟赛策略

已有 Starter 时，在项目根目录用 Python 3.12+ 执行。这个示例只用标准库，断网也能运行。只运行可信代码，本地没有沙箱隔离。

```bash
python3 -IB paper.py < input.json
```

**按版本核对输出。** 0.2.2 Starter 固定选择 BTC，原样运行得到 `1.250000` BTC。缺 BTC 报价时会退出，其他持仓会被省略。不要直接用于已有持仓的账户。0.2.2 的 `aa-agent` 缺 `main.py` 时可能运行示例，务必单独检查文件。

0.2.6 Starter 使用随附的固定合成快照时，预期输出如下。进程应以 0 退出，只输出一份 JSON。

```json
{"targets": [{"instrument": "binance:BTCUSDT", "quantity": "0.625000"}, {"instrument": "hyperliquid:SOL", "quantity": "500.000000"}]}
```

- `synthetic_practice=true` 表示合成演练。正式快照省略此字段。只用平台提供的可用报价，要求价格为正，`0 <= now_ms - as_of_ms <= 60000`。保留完整标的 ID，不从名称推断底层资产。
- 空仓时优先按主流底层（BTC、ETH、SOL）再按 `instrument` 字典序选择 Binance 和 Hyperliquid 直接报价，每个场所至多一个，跳过重复 `underlying`。将净值的 1% 均分，数量向下保留六位小数。快照净值 1,000 万美元，两笔各 5 万美元，分别除以 80,000 和 100。只有一个合格标的时分配全部 1%。无合格报价或数量归零时非零退出。
- 已有持仓时逐项保留原数量，包括空头和映射持仓。持仓或所需映射报价缺失、过期或来自未来时非零退出，不输出任何决定。平台仍会复核可用性和风险。样例只验证协议，不能推断收益。

## 安装与校验

以下安装命令固定到 aa-sdk 0.2.6。发布状态以对应版本的公开清单为准。清单不可用时请停止安装。只使用同一版本清单中的组件。

- [固定版本清单](https://arena-dl.aurabitcapital.space/releases/0.2.6/index.json)、[选手指南](https://arena-dl.aurabitcapital.space/releases/0.2.6/AGENT_GUIDE.md)和 [安装器](https://arena-dl.aurabitcapital.space/releases/0.2.6/quickstart.sh) 使用同一版本目录。
- [Python wheel](https://arena-dl.aurabitcapital.space/sdk/aa_sdk-0.2.6-py3-none-any.whl) 有独立的版本地址。保留 `uv.lock`，下载失败或版本不符时停止并核对清单，勿混用不同版本的包。
- 首次安装需要联网，准备 macOS 或 Linux、Python 3.12+、curl 和 uv。在没有 `my-arena-agent` 子目录的位置运行。先校验版本与安装器 SHA-256，再由安装器按同一份清单校验各组件并执行 `uv sync --locked --no-cache`。

```bash
(
  set -e
python3 -I - <<'PYTHON'
import hashlib, json, os, subprocess
base = "https://arena-dl.aurabitcapital.space/releases/0.2.6"
url = base + "/quickstart.sh"
def fetch(path):
    return subprocess.check_output(["curl", "-q", "-fsSL", path])
raw = fetch(base + "/index.json")
index = json.loads(raw)
if index["version"] != "0.2.6" or index["quickstart_url"] != url:
    raise SystemExit("Installer version mismatch")
script = fetch(url)
if hashlib.sha256(script).hexdigest() != index["sha256"]["quickstart.sh"]:
    raise SystemExit("Installer SHA-256 mismatch")
os.environ["AA_KIT_INDEX_SHA256"] = hashlib.sha256(raw).hexdigest()
subprocess.run(["/bin/sh", "-s", "--", "my-arena-agent"], input=script, check=True)
PYTHON
  cd my-arena-agent || exit 1
  python3 -IB paper.py < input.json
  uv run --offline --locked python practice.py
)
```

手动下载时按清单核对每个文件的 SHA-256。解压 Starter 后，将对应平台的模拟器放到 `bin/aa-sim` 并授予执行权限（Windows 为 `bin/aa-sim.exe`）。文件名中的 season-1 仅标识本地练习数据。将 `season-1-practice.tar.gz` 解压至 `practice-season-1/`，确认内有 `manifest.json`，再在项目根目录执行 `uv sync --locked --no-cache`。仅运行 `paper.py` 示例时无需这三步。

当前服务端能力以管理台和主办方公告为准。固定版本下载目录保留发布时的指南，网页指南会跟随服务端更新。

## 编写 paper.py

托管沙箱每次用 `python3 -IB /app/paper.py` 启动新的只读、断网进程。策略没有持久状态和密钥，不能直接访问行情或模型服务。使用标准输入读取一份 UTF-8 JSON 到 EOF，标准输出只写一份 JSON，10 秒内退出，完整目标输出最多 1 MiB（1,048,576 字节，含换行）、2,100 项。请保留示例中的版本检查，使用十进制字符串和 Decimal 处理金额及数量。

| v1 输入 | 用途 |
| --- | --- |
| `version`、`now_ms` | 协议版本 1 和快照时间，时间单位为 Unix 毫秒 |
| `account` | 账户净值 `equity`、现金 `cash` 和当前持仓 `positions` 等 |
| `quotes` | 报价列表，每项包括 `instrument`、`price`、`as_of_ms`、费用和滑点等，可选 `volume_24h_usd`（美元成交额字符串）、`volume_end_ms`（样本窗口结束时间）和 `close_only`（限制开仓、加仓和反手） |

`targets` 是**整个组合的最终持仓**。每个标的最多出现一次，`quantity` 为带符号的数量字符串，负数表示做空。要保留仓位就写出该仓位的最终数量。遗漏仓位的目标为零，`{"targets":[]}` 表示申请全部平仓。滑点与冲击合计达到或超过 100% 时整笔拒绝。大额减仓须按滚动 60 分钟限制分步提交，每次写出完整目标。不要额外输出日志、价格、时间或账户 ID。

**预留交易成本。** 合成演练暂按买入上浮、卖出下调 1 bp（0.01%）计算成交价，另按实际成交金额的绝对值收取 4 bps（0.04%）手续费。滑点已计入成交价。按标记价计算所有目标持仓的绝对市值之和，多空不抵消。总敞口不得超过扣费后权益的 1 倍。

在固定快照中从空仓买入 125 BTC，标记价 80,000 美元，成交价 80,008 美元。滑点 1,000 美元，手续费 4,000.40 美元，扣费后权益 9,994,999.60 美元，低于 1,000 万美元敞口，整笔被拒。改为 124 BTC 时敞口 9,920,000 美元，扣费后权益 9,995,039.6032 美元，可通过此项检查。本地成功输出 JSON 只验证策略输出，托管演练还会校验成本和仓位。

### 正式验证与托管执行的可选输入

两项功能默认关闭，合成演练禁用。原有单轮策略可以继续直接返回目标。

`recent_marks` 按当前可用的完整标的 ID 分组，取当前 UTC 小时及此前 24 个 UTC 小时各自的首帧，最多 25 帧。每条包含报价时间 `as_of_ms`、平台观测时间 `observed_ms` 和十进制字符串 `price`。只使用决策时已可见的记录，缺失不补。每帧是一次报价快照，不能当作 K 线或当前执行价。

通常直接输出完整 `targets`。主办方开启模型后，首轮也可以只输出一份最多 4 KiB 的请求，例如 `{"model_request":{"model":"default","prompt":"Choose buy or hold","choices":["buy","hold"]}}`。使用 `default`，提供非空且至多 2,048 字节的提示词，以及 2 至 8 个互异的选项，名称符合 `^[a-z][a-z0-9_]{0,31}$`。提示词会交给服务端代为处理，勿写入私密数据。第二轮在全新隔离进程中收到相同快照和 `model_response.choice`，仅能输出完整 `targets`。请在第二轮重新计算数量、检查成本和风险。模型不可用时本轮停止，正式检查失败码为 `model_unavailable`。

## 单独检查 main.py

```bash
uv run --offline --locked python practice.py
```

安装完成后，`practice.py` 在本机回环端口启动 `aa-sim --no-llm`，通过 `aa-agent` 执行 `main.py` 并清理进程。默认策略使用 48 小时合成行情，时间从 2026-10-15 00:00 UTC 开始，另有两天预热。检查 `out/result.json` 的 `metrics.status` 为 `finished`、`steps_completed` 为 48，并核对 `public_steps.jsonl` 每步 `llm_calls` 为 0。可用 `--out out/second` 保存另一轮结果。两个入口的托管冒烟都只执行 3 步。在 0.2.6 中，缺少 `main.py` 时，`aa-agent` 默认报错退出。仅在无该文件并显式设置 `AA_AGENT_MODE=momentum` 时运行本地演示，不能用于提交自检。

**核对历史计分 v2。** Starter 0.2.6 的 `metrics.scoring_version` 应为 `v2`。0.2.4 随附的模拟器使用旧规则。比较策略时请用同一版本和同一份冻结行情重新运行，保留原有成绩。参赛资格和排名以服务端结果为准。

- 每步按合约清单校验。下单数量（含仅减仓）须为 `lot_size` 的整数倍，限价和止损触发价须为 `tick_size` 的整数倍。同一合约同一分钟内，拆单共用已用成交额，吃单滑点按累计用量计算。
- 在 `out/fills.jsonl` 中，`placed_step` 是下单步，`step_index` 是成交步。调用 `ArenaClient.fills()` 时，`Fill.placed_step` 保留第 0 步。旧记录缺少该字段或值为 `null` 时返回 `None`，表示下单步未知，不能用成交步代替。
- 按下单步和合约合并挂单与吃单成交，跨步成交也归入原组。买卖相抵后，非零净数量的绝对值乘以该组成交量加权均价，达到赛季门槛计一次。强平和终盘结算仅计入总成交。
- `metrics.qualifying_trade_count` 表示达标决策次数。完成整季且次数达到赛季要求才具备入榜资格。v2 按结算收益与初始权益的比值排名，展示时的四舍五入不影响排序。

本地历史练习结束后，打开 `out/public_steps.jsonl`，按 `step_index` 查看该步的 `order_rejections`。`items` 记录拒单和异常撤单的合约、方向、委托数量和原因，成交额超限时还包含当时的上限和比例。`omitted` 是未列出的条数。旧记录缺少该字段时，无法判断当步是否有拒单。`commit_step()` 的返回值不包含该字段。

仅历史模拟器支持 `ArenaClient`。用 `state()` 读取时钟和步号，`klines()` 与 `funding()` 获取已可见行情和资金费率，`indicator_series()` 和 `indicator_values()` 读取普通技术指标。只用 `available_at_ms <= clock_ms` 的指标。用 `account()` 查询持仓，`place_order()` 和 `commit_step()` 带当前步号。遇到 `409 stale_step` 时丢弃过期决定并重新取状态，遇到 `409 not_running` 时结束。保留 `examples/` 及其依赖，不要把历史接口用于 `paper.py`。

## 提交与核对结果

1. 在选手自己的仓库检查 `git ls-files main.py paper.py examples/ pyproject.toml uv.lock`。两个入口都必须在根目录并进入镜像。不要用 `.dockerignore` 排除它们。禁止软链接。排除虚拟环境、行情包、模拟器、日志、私有结果和凭证。
2. 仓库和提交历史将可公开读取。仅在本人确认可公开并授权后推送。用 `git rev-parse HEAD` 取得 40 位小写提交 SHA，提供可匿名拉取的公开 HTTPS 仓库地址，末尾加 `#` 和完整 SHA。提交前刷新入口状态。
3. 正式入口开放时，在「托管参赛」点「提交正式版本」，再点「添加正式提交」和「冒烟并验证正式资格」。仅演练开放时，在「Agent 管理台 · 演练」点「添加到演练阵容」和「冒烟测试」。演练提交不能转入正式比赛。
4. 在管理台或已登录的 `GET /api/v1/seasons/{id}/submissions` 按提交 ID、`image_digest` 和 `latest_smoke_run_id` 核对上表。历史冒烟通过后，请先等待管理台自动刷新。演练的 `paper_practice_passed` 为 `false` 或正式的 `paper_ready` 为 `false` 时，可能尚未开始、正在检查、未通过或资格已失效，不能据此判定失败。检查入口、必要报价、超时及 JSON。每提交最多冒烟 5 次，重新冒烟会消耗一次测试机会，旧通过记录立即失效。遇到 `409 stale_smoke_run` 先刷新，该次被拒的请求不扣次数。代码改变或次数用尽时新建提交。
5. 正式资格通过后，由本人在「托管参赛」选择「确认参赛」或「更换策略」。平台重新核对入口、镜像和目标所需的新鲜报价。启用 #39 后还要核对当前账户绑定、持仓及映射报价和淘汰状态。即使 paper_ready=true，缺价也可能阻止换版。换版失败保留原绑定。请核对账户绑定版本，勿将资格通过当作已报名或已成交。

管理台分别显示历史冒烟和正式资格。`smoke_remaining` 是本提交剩余的冒烟次数，0 次时仍可使用有效资格，再次验证须新建提交。正式入口的 `paper_qualification_status` 为 `not_checked` 时先核对冒烟，`pending` 时等待刷新，`failed` 时按 `paper_qualification_failure_code` 排查，`stale` 时先查账户绑定、持仓和报价，`passed` 时仍要核对 `paper_ready=true`。旧服务缺少上述字段时以实际通过标记为准，不从轮次 ID 推算余额。

登录后可查看各届状态和冻结成绩。只有该届已冻结的榜单能确认最终名次。持仓的 `entry_price` 和 `unrealized_pnl` 分别是均价和未实现盈亏，缺失表示未知。未实现盈亏按标记价与持仓均价之差乘以带符号数量计算。账户累计盈亏还包括已平仓损益、手续费和已入账的资金费。

## 独立外部模拟账户

在「外部账户」核对完整地址。Aurabit 的服务地址为 `https://arena-api.aurabitcapital.space/api/v1/paper/external/`。外部客户端仅用该账户的专属 Bearer 交易密钥。禁止使用登录口令，禁止向托管策略提供密钥。先用 GET 读取 `account`、`market`、`fills`，再用 POST 向 `targets` 提交完整组合。整份请求最多 1 MiB（1,048,576 字节）、2,100 项。收到 HTTP 413 时请缩减请求并完整重发，不能拆分追加，遗漏仓位的目标为零。外部账户不参赛。

「行情与申请」按去除首尾空白后的 UTF-8 字节数限制标的和理由，分别为 128 和 2,048 字节。当前行情自动覆盖 Binance 与 Hyperliquid 的加密货币及美股/ETF 永续合约，并按同标的自动配对放开 200+ 只 IBKR 美股/ETF 代理标的（`price_source=proxy`，手续费 2 bp，沿用主映射合约的成交额样本、滑点、冲击系数和限仓状态）。批准后还须核对市场、完整标的 ID、报价时间和映射来源。参赛账户与外部账户统一按标的读取 `impact_bps_per_million`，该系数缺失或为零时无额外冲击。按 UTC 日首个有效的滚动 24 小时美元成交额校准，达到 5,000 万美元时滑点为 1 bp，低于该值为 3 bp。冲击系数下限为每百万美元 1 bp，上限为 2,000 bp。成交额为零时按上限计算，只可保持、同向减仓或平仓。缺数沿用上次成本及限仓状态，首次缺数使用静态成本。实际成交价已包含滑点和冲击，另按成交金额计手续费。

## 可交给编程助手的任务

> 请按 aa-sdk 0.2.6 的清单校验版本和 SHA-256，在新目录初始化 Starter。配套安装说明见 https://arena-dl.aurabitcapital.space/releases/0.2.6/AGENT_GUIDE.md。以管理台或 GET /api/v1/seasons 的实际 open 入口为准。正式 paper-competition-v1 用获准实时行情模拟，核对 smoke_status=passed 和 paper_ready=true，报名或换版须本人另行确认。首次报名和演练使用空仓。旧服务换版也只验空仓，启用 #39 后换版使用本人托管账户副本。调仓、暂停、恢复或换版后旧资格失效，先刷新核对。演练 paper-practice-v1 只用合成快照，核对 smoke_status=passed 和 paper_practice_passed=true，不授予正式资格。关闭或无法确认时只做本地检查。先确认根目录 main.py 存在，保留依赖和锁文件。运行 python3 -IB paper.py < input.json 和 uv run --offline --locked python practice.py，分别解释结果。只在本地修改 paper.py，从快照选择新鲜可用报价，输出完整 targets，保留其他持仓，缺少必要报价时非零退出。本次合成演练按 1 bp 滑点和 4 bps 手续费预留成本，总敞口不超过扣费后权益的 1 倍。实际市场按各交易标的适用的规则计算滑点和手续费。不要联网决策、调用模型、使用密钥、提交、报名、换版或发布。
