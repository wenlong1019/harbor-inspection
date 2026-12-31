# Harbor Inspection V7

在当前容器内审核已有 Harbor 任务包。每批次每题只有一个检查目录。Web 统一启动 Codex Agent Judge，命令行也支持本机安装的 Claude Code。Agent 失败会明确报错，平台不直连 Chat Completions。程序只读取存档，既不启动 Harbor Job，也不执行任务包内的求解器、评分器或工具调用。正式审核会把对应阶段的材料发送到指定模型网关。

**每题完成一次概览、一次任务与 Judgement 合审。有可读历史轨迹时再调用一次 Agent 复核任务。** 任务质量是唯一总评对象。没有轨迹也可完成质检，缺少轨迹本身不影响结论。

## Web 质检平台

默认入口为 [https://127.0.0.1:8303/](https://127.0.0.1:8303/)。打开网址直接进入评测报告列表，无需登录。**所有能访问该地址的人都可以查看和下载报告、修改综合结论、读取日志、上传任务包并启动付费评测。** 人工修改记录不含操作人身份。请限制端口的访问来源，避免向公网开放。首次部署生成自签名证书，可在服务器查看证书指纹。

```bash
openssl x509 -in .inspection-web/server.crt -noout -fingerprint -sha256
```

- **评测报告**按任务、审核者和批次分别展示，直接读取 `results/*/summary.json`，仅加载 V7 批次。点击「历史」可按完整任务 ID 查看历次记录。新增命令行报告后点击刷新。界面按 UTC 显示计划创建时间。缺失指标显示为“—”。
- **软件分类**点击页面顶部的「Godot」等分类可筛选图表和列表。分类数字是该软件的全部报告数，列表数字会随其他筛选条件变化。新任务优先使用 `task.toml` 中的 `[metadata].software` 或可识别的 `tags`。缺少元数据的报告和旧报告会按任务名、任务路径和简介识别，无法确定时显示「未分类」。分类只用于展示和筛选，不影响评分。
- **任务包**只列出通过网页上传的记录。支持 ZIP、TAR、TAR.GZ、TGZ、TAR.BZ2、TBZ2、TAR.XZ 和 TXZ。单包最多 1 GiB，解压后最多 4 GiB、50000 个条目、500 个任务。上传后会检查文件结构和题面，不执行包内代码。文件保存在 `.inspection-web/packages/<ID>/`，不参与默认的命令行扫描。
- **开始评测**可选任务概览、概览与静态质检、完整任务质检。上传预检只在本地运行。第一阶段起使用模型网关，确认前页面会提示计划调用数。各题按本次上传的任务包组织。每批次一份全库概览和完整报告，每题一份详报。
- **查看报告**打开单题后先看「结论与建议」。点问题标题查看原因、影响和修改建议，点「查看原始依据」展开相关提交、文件行号及原文。评分覆盖统计包含部分检查，和打分是否准确是两回事。历史成绩属于各次提交，可以展开查看原始分数和步数。
- **下载报告**在「结论与建议」页点「下载 HTML」，保存能离线展开的单页报告。完整单题报告可选 Markdown 或 JSON，整批报告可下载 Markdown。
- **批量下载**在报告列表勾选多行或使用「全选本页」。结果超过一页时，可点「全选筛选结果」跨页选择。切换软件、筛选、排序或从详情返回时会保留选择，已选数量包含当前筛选外的报告。点「清空选择」可重新选择。点击「批量下载」得到 ZIP，解压后打开 `index.html`。每份报告有独立目录，包含完整 HTML、原始 Markdown、JSON 和已有阶段的 Markdown。只导出选中项，不含任务包、轨迹原件和 Agent 日志。
- **修改结论**在报告列表或详情页点击「修改结论」，选择「通过」「未通过」「待核实」或「考虑接受」，可填写 500 字以内的说明，点击「保存结论」。再次打开可查看修改记录或点击「恢复自动结论」。操作仅影响本批次本题的综合结论，列表、统计、筛选和导出同步更新。原始问题、分项结论和历史得分保留，无需调用 Agent。
- **继续评测与失败重试**复用已核验的阶段。重新评测创建新批次，保留历史。任务包页面每 6 秒更新进度。Agent 日志展示最近 32 KiB 事件。详细错误见对应包目录中的 `evaluation.log`。网页批次在 Web 容器中续跑。

### 网页任务包预检

服务器启动前复扫任务包。所有能识别的任务均进入清单，预检逐项列出材料缺口、路径和建议。文本为 UTF-8，单文件超过 64 MiB 时仅展示元数据。预检不执行任务代码。

| 材料 | 使用范围及缺失处理 |
| --- | --- |
| `instruction.md` 或 `steps/<步骤>/instruction.md` | 全部阶段。没有可读题面时保留任务和统计信息，不发送 Agent 请求 |
| `task.toml`、Dockerfile、Containerfile、Compose 或配置中的 docker_image | 第二阶段起核查环境。配置不完整时继续检查可用材料，标出缺口 |
| `tests/`、`judgement.md` 等评分材料 | 第二阶段合审。缺失时仍审任务本身，Judgement 单列待核实 |
| 历史执行 | 可选。没有可读轨迹时第三阶段标为 skipped，采用静态结论。缺分和个别损坏不阻断其他复核 |

### 部署与维护

在仓库根目录操作。Web 部署需要启用 Landlock 的 Linux x86_64 主机、Docker Engine 和 Compose、OpenSSL、Python 3.11+、pip 及 Node.js/npm（手动提供原生二进制时可省略 Node.js/npm）。首次部署会下载 Python 依赖并构建镜像。请从可信来源获取 Codex CLI 0.179.0 的 Linux x86_64 musl 原生发行文件。

```bash
cp .env.example .env
chmod 600 .env
# 编辑 .env，填写 CODEX_MODEL、CODEX_API_KEY 和 CODEX_API_BASE_URL
npm install -g @openai/codex@0.179.0
./web/deploy.sh
docker compose --env-file /dev/null ps
docker compose --env-file /dev/null logs --tail 50 web
docker compose --env-file /dev/null exec web python harbor_inspect.py resume results/RUN_ID
```

也可将 `CODEX_BINARY` 指向该发行版的原生 `codex`，并在同目录放置 `codex-code-mode-host`。部署脚本将二者复制到 `.web-tools/`，校验 SHA-256 后构建镜像。镜像默认基于 `python:3.12-slim-bookworm`，可通过 `INSPECTION_BASE_IMAGE` 指定兼容的本地基础镜像。默认只绑定回环地址。可用环境变量 `INSPECTION_IP` 和 `INSPECTION_PORT` 指定监听地址和端口。首次签发的证书包含指定的 IP。

容器配置为自动重启。更新源码后重新运行部署脚本，已有证书会保留。服务重启会中断运行中的网页评测，请先确认没有批次在运行。自签名证书有效期一年，可替换 `.inspection-web/server.crt` 和 `.inspection-web/server.key` 后重启。请备份 `results/` 和 `.inspection-web/` 并限制读取权限。

构建完成后可在断网的临时容器中执行 Web 集成测试，使用模拟模型和合成任务包。

```bash
docker run --rm --network none -v "$PWD/tests:/app/tests:ro" harbor-inspection-web python tests/web_smoke.py
```

## 快速开始

需要 Python 3.11 及以上版本和 Linux。运行 Agent Judge 时需要启用 Landlock。项目仅使用 Python 标准库。将待审任务放入 `tasks/` 后，确认选择的任务与调用规模。以下两条命令无需密钥，也不会创建正式批次。

```bash
python3 harbor_inspect.py list
python3 harbor_inspect.py run --dry-run
```

默认只扫描本项目的 `tasks/`。新检出包含占位目录，评测材料需自行放入该目录或通过命令行指定路径。若希望只审一个任务，可用 `--task` 指定 `list` 给出的完整任务 ID，或在 `run` 后指定单个目录、ZIP、tar 或压缩 tar 包。配置文件内的相对路径相对于配置文件，命令行路径相对于当前目录。

### 配置 Agent Judge

按 [.env.example](.env.example) 填写项目根目录的 `.env`。文件中同名值优先，命令行可用 `--env-file` 指定其他文件。Web 固定启动 `codex exec`，质检模型由 `CODEX_MODEL` 指定，默认推理强度 `xhigh`，最多并行 2 个 Agent。每批次只接受一名审核者。每题各阶段使用独立会话，同一题的全部轨迹共用第 3 阶段的会话。

| --harness | 地址变量 | 密钥变量 | 模型 ID 变量 |
| --- | --- | --- | --- |
| codex | CODEX_API_BASE_URL（Responses 网关，含 API 前缀） | CODEX_API_KEY | CODEX_MODEL |
| claude-code | ANTHROPIC_BASE_URL | ANTHROPIC_API_KEY | CLAUDE_CODE_MODEL_ID |

```bash
# 仅生成概览，每个有可读题面的任务调用一次 Agent
python3 harbor_inspect.py run --stages 1 --inspection-id overview-check
# 原目录继续到完整审核
python3 harbor_inspect.py resume results/overview-check --through 3
# 新批次
python3 harbor_inspect.py run --harness codex
# 仅重跑失败或未完成的单元
python3 harbor_inspect.py resume results/RUN_ID
# 仅更新执行材料后，重新核对概览与执行，复用未改变的静态质检
python3 harbor_inspect.py resume results/RUN_ID --refresh-trajectories --through 3
# 离线重建报告
python3 harbor_inspect.py report results/RUN_ID
```

`--model` 覆盖实际模型 ID，`--models` 选择单个别名。可用 `--trajectory-models` 筛选历史执行者。全局、模型、网关并发上限同时生效。模型别名和网关映射见 [configs/models.toml](configs/models.toml)。

## 审核方式

一次 Agent 调用表示一次独立的 CLI 会话。会话内可能多次读取原文或请求网关。下表按首次审核统计，输出纠错会额外调用 Agent。

报告默认用大白话写给没读过代码的人。先说结论和最重要的处理建议，再按问题解释原因、影响和怎么改。能确定误扣多少分就写明分值，只知道检查没做完就说明还要测什么。技术编号、原文和位置放在详细依据里。

| 阶段 | 每题调用数 | 质检内容 |
| --- | ---: | --- |
| 1　任务概览 | 1 | Agent 读取题面和执行统计，给出简述、交付和题面依据。程序逐条展示模型、Step 数和原始得分 |
| 2　任务与 Judgement | 1 | 同一份回复的 task 部分检查任务、输入、环境和合理性，judgement 部分还原评分规则并逐项对照。此阶段不提供历史轨迹、分数或第一阶段结论 |
| 3　结合执行复核任务 | 0 或 1 | 一次读取本题全部选中的可读执行、静态结论、环境与评分原文。按任务缺陷汇总实际影响和证据，记录确认、新增或排除的疑点 |

10 题各 7 条可读轨迹时首次共 30 次调用。若其中 3 题没有轨迹，共 27 次。无固定轨迹数量、分组或模型均分要求。`--trajectory-models` 仅限制第三阶段，第一阶段保留完整清单。

### 判断规则

- 阶段 2 和阶段 3 的任务问题分别定位题面、输入、环境、工具、资源或 Judgement。每项记录严重度、原文依据、实际影响和修改建议。A、B 分别标识静态任务和评分问题，C 标识执行复核新增问题。相同静态编号或相同根因锚点复用问题，追加执行证据。
- 对每条题面要求记录完整、部分、未生效或未涉及。至少部分覆盖率为（完整 + 部分）除以评分器涉及的要求数。未涉及项保留在表中。100% 为通过，75% 至不足 100% 为考虑接受，低于 75% 为不通过，分母为零时待核实。题面未明示的评分条件单列人工复查。
- 评分覆盖率和评分机制分别判断。即使覆盖率达到 100%，确认的 Critical 或 Major 机制缺陷仍判不通过。自动综合结论按不通过、待核实、考虑接受、通过的顺序取较差结果。
- 执行复核须同时提供任务侧依据和执行证据。确认错评还需同次执行的验收依据。仅有模型失误、低分、平台异常或缺少轨迹均不降低任务质量。执行复核失败时单列运行错误并保留静态结论。阶段 2 报错时仍可基于原件复核，补齐静态结论后重新绑定第三阶段。
- 不逐条评定执行者可信度。

## 文件识别与证据

典型输入可以嵌套在多层目录或压缩包中。

```text
<package>/<task_id>/
  task/
    task.toml
    instruction.md
    environment/Dockerfile
    tests/
    judgement.md                    # 可选
  traj/<model>/<sample>/
    sample-result.json
    execution-0001/
      execution-result.json
      <trial>/
        trajectory.json
        agent/
        artifacts/
        verifier/
        result.json
```

- 也支持原生 Harbor 的 `jobs/<运行>/<任务名>__<试次>/agent/trajectory.json` 和同次 verifier 记录。按目录名或 task.toml 的任务名匹配。只有得分的 Oracle 等执行单列，不计入可读轨迹数。配置多个库时，任务 ID 带库名前缀。
- JSON 统计 steps 的长度。轨迹 JSONL 排除元数据。原生日志无法可靠计数时显示“—”。同一执行优先 verifier 的 reward，运行记录补充或交叉核对。保留真零分，分值冲突时并列来源。
- 也支持任务内的 `traj/`，以及 `task/` 同级的评分规则。识别 tests、judgement、judgment、rubric、judge、verifier、grader、scoring 等常见目录和同名文件。跳过隐藏文件、符号链接、solution、reference_data 和历史 evaluation 汇总。第二阶段可见 task.toml 中筛选后的运行配置、environment 下的构建定义及按文件名追踪到的常见脚本和依赖清单。其他构建输入仅提供路径及大小。环境文本会过滤部分常见敏感字段，保留行号。动态生成的文件名或外置构建上下文需另行核实。
- 多步骤任务按 `steps/<step>/instruction.md` 识别题面，各步的 tests 和评分规则仅供后两个阶段使用。测试目录下即使存在同名 instruction.md 也不会进入第二阶段。
- 同一执行优先完整 trajectory.json 或 JSONL，其次精简轨迹或可识别的原生日志。一份轨迹的不同副本只审核一次。多次 execution 分开记录，样本级汇总分不会被分配到每次执行。
- 文本证据引用 `source`、从 1 开始的 `start` 和 `end`、精确连续的 `quote`。对 steps 数组使用规范化 JSON 行视图，第 1 行为元数据，第 N+1 行对应原始 steps 的第 N 个步骤。JSONL 保留原行号。仅对主轨迹，另允许逐行解析一次 JSON 后，在单个字符串值内精确匹配连续引文。仍检查行号、来源与行为角色，不跨字段拼接或做模糊匹配。目录中的 `trial/T0001/` 对应计划里编号 T0001 的 execution，每条执行只可引用同编号材料或公共题面及评分规则，`package/` 对应 task 的父目录。
- 初始材料预算 `inline_chars` 默认 65000 字符，完整题面、目录节选、轨迹编号、分值提示和审核指令另外计入。第 3 阶段将预算均分给各条执行，优先列出末段发言、近期工具返回、操作导航、原始得分和验收报告首尾，另给公共评分材料留出预算。用 `read_material(source="@files", search="T0001/")` 可检索指定执行的完整目录。长文本可按行、长行偏移或关键词查阅。加 `width=300` 可一次预览多行，每行截取 300 个字符，去掉 width 显示原始长行。目录仅用于定位。模型可能抽查部分内容，应阅读报告中的核验范围。程序校验引用位置、原文和编号关系，引用存在不保证语义判断正确。
- 二进制、非 UTF-8、超过 64 MiB 的单文件仅提供路径和大小，详见 `evidence.jsonl` 中的材料清单。审核不渲染专业产物，也不动态验证评分器。关键结论无法核验时须列明局限。压缩包仅解出普通文件，拒绝路径穿越和链接。

## 隔离和数据处理

每次审核使用独立临时目录。CLI 使用空白 HOME 和 Linux Landlock，限制对其他目录的访问，禁用 shell 和外部 MCP 配置。所有 Agent 会话均提供当前材料清单内的只读检索工具。当前实现适用于支持 Landlock 的 x86_64 或 aarch64 Linux，缺少该能力时 CLI 审核报错。

运行前确认网关可接收所选任务数据。程序不执行历史命令，也不主动加载任务包中的凭据，但原始记录、引文和日志可能含有敏感信息。请在导入前完成必要脱敏并保护结果目录。模型连接密钥通过环境变量提供，不写入计划或配置快照。

## 结构化输出和校验

Codex 按阶段 JSON Schema 返回结果。程序核对结构、引用、证据和业务规则。各阶段在各自超时预算内最多额外纠错两次，记录每次回复和原因。质检模型提交的错误仅计入质检过程记录。无法修复时，剔除多余的无效补充引用后重新校验，保留全部必要证据。任务问题和排除理由的证据不做删减。静态质检可单独保留通过校验的栏目，后续阶段和其他任务继续执行。

阶段状态 incomplete 表示质检模型的输出未全部采纳，可用 `resume` 补充质检。没有有效静态结论的栏目显示 UNRATED（未评定），独立核实的重大缺陷仍可判定不通过。待核实只用于任务本身的疑点或材料缺口。复核未取得有效输出时保留静态结论。题面与执行记录的差异需要另行检查双方证据和责任归属。

阶段 2 的 task 可引用题面和环境，judgement 可引用题面、评分材料和根目录 task.toml。配置只能佐证，不能代替要求的题面或评分实现。运行配置保留 network_mode 和 [verifier.environment] 中允许的资源等字段。校验分别提示来源受限、文件缺失或不可读、行号倒置、越界及引文不匹配。长行建议复制连续短片段，跨行须保留空行和缩进。网络异常由同一会话按配置处理。

J、R 编号完整且唯一时按已有编号排序。非轨迹引文可按同文件的唯一精确原文调整行号。对于验收 JSON，同层相邻数值字段中只有一行完整匹配时允许纠正一行偏差。题面单行片段允许还原成对的 Markdown 加粗和行内代码标记，允许校正源码行首尾空白，均须在指定范围内唯一匹配。题面引文若只省略列表符号、加粗或行内代码标记，或构建文件中的数值配置省略外层引号和逗号，程序仅在指定范围内逐行唯一匹配时恢复连续原文。评分对照只引题面时，程序会补入同一 J 编号在评分设计中已引用的评分依据。主轨迹引文保持原行号。原始回复与校正日志保存在 `evidence.jsonl` 中，重建时复核 SHA-256 并重放。

## 结果和续跑

批次位于 `results/<批次>/`，默认以 UTC 时间命名。批次根部的 `overview.md` 是全库概览，`report.md` 是完整报告。另有 `summary.json`、`summary.csv`、`issues.csv` 和 `trajectories.csv`。每题一个带任务 ID 摘要的目录。

| 单题文件 | 内容 |
| --- | --- |
| overview.md、report.md、report.json | 任务简介、执行统计、结论和问题依据 |
| manual_decisions.json | 首次人工修改时生成，按时间记录修改前的结论、自动结论、人工选择、说明和对应的审核依据 |
| stage1.json、stage2.json、stage3.json | 综述、任务与评分合审、可选的任务复核。未调用的阶段仅在 state.json 和报告中注明 |
| stage*.md | 各阶段报告 |
| coverage_matrix.csv、requirements.json、judgement_design.json 等 | 已核验的评分规则与覆盖矩阵 |
| evidence.jsonl、state.json、agent.log | 原始回复、校验、运行状态和日志 |

汇总和单题报告的 `task_quality` 为当前综合结论，`automatic_quality` 保留自动结论。`manual_verdict` 为空时采用自动结论。单题 `report.json` 的 `manual_history` 保留历次修改与恢复记录。离线重建相同报告会保留人工结论。若续跑改变审核阶段、证据或自动结论，平台会自动采用新的自动结论，过往操作仍可查阅。

单题目录可选的 `report_notes.json` 用于展示更简短的表述和单独标注的补充核对。只有其 `reviews` 中的各阶段证据摘要与本次结果一致时才会使用。`takeaway` 是结论下的简短说明，`execution_labels` 可将执行编号映射到易读的名称，`issues` 中的 `group` 用于给已确认的问题分组。重建报告不调用模型。原始问题、等级和结论始终保留在 `report.json` 中。

继续原批次会锁定批次目录，核对模板和材料摘要。第三阶段绑定已核验的第二阶段结果。CLI 使用 `--refresh-trajectories` 允许在原路径更新执行材料，要求任务清单和静态材料摘要不变。网页上传新包会创建独立批次。续跑和离线重建均只接受 V7 批次。

退出码 0 表示调度正常结束，即使发现质量问题也返回 0。1 表示部分审核运行出错，2 表示配置或输入错误。

## 测试与调整

```bash
python3 -m unittest discover -s tests -v
TEST_CLI=1 python3 -m unittest discover -s tests -v
```

第二条额外在本地回环模拟网关上调用已安装的两种 CLI。测试均使用合成材料，无需真实密钥。审核规则见 [prompts](prompts/)，输出字段见 [schemas](schemas/)，由 inspection_validator.py 编译成 JSON Schema 并校验业务约束。
