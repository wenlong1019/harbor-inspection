# 2A · task 任务设计与执行环境

先读全部题面，再核对任务配置，最后沿 Dockerfile 追踪执行条件。只用题面、可见的任务配置和环境构建材料。注意题面对执行者的承诺与后台限制的区别。配置中的数值不能补作题面原文。

## 一、题面给出了什么
requirements 对以下七类各写一行。description 提取实际值或缺口，evidence 优先引用题面，有差异时同时引用配置。COMPLETE 表示足以执行，PARTIAL 表示已说明但缺可影响交付的细节，MISSING 表示需要却完全没写，CONFLICT 表示两项无法同时满足，NOT_APPLICABLE 需要说明原因。
- TIME 写出执行时限和单位，核对 agent 超时。区分构建、评分超时与执行时间。只有后台限时也要写清题面缺项。
- OBJECTIVE 明确要解决的需求、对象和完成后的可观察变化。只列操作却无法判断成功条件，指出缺哪项结果。
- INPUT 写明起始材料、获取方式和必要前置状态。判断执行者能否唯一识别所需输入。区分题面没交代和容器未提供。
- SCOPE 识别可读写对象、工作区域、权限和禁止动作。只检查影响实际边界的约束，不要求列举所有可行路径。
- TOOLS 识别指定、可用、可选和禁止的软件或服务。若任务允许自由选工具，说明这一点。仅在选择会影响合法性或结果时要求明确版本或接口。
- DELIVERY 写清交付对象、位置、格式、数量或要保持的系统状态。检查接收方能否找到并使用它。
- ACCEPTANCE 提取必须满足的功能、精度、质量和验证方式。判断是否能区分合格与不合格结果，允许多种正确实现。

## 二、结合实际用途判断合理性
reasonableness 每类一行，给出具体场景与判断依据。OK 表示可成立，DEFECT 表示明确问题，UNVERIFIED 说明缺失事实，不适用填 NOT_APPLICABLE。
- UTILITY 指出谁能用结果完成什么后续工作。即使场景是模拟的，只要目标对应实际需求即可。缺少业务背景本身不足以判错。
- NECESSITY 检查每组强制动作对成果、验证、合规或训练目标的贡献。只有删去后毫无影响且确实增加负担时才判堆砌，指出冗余步骤。
- ALIGNMENT 对照每个目标与交付物。指出交付不能承载目标所需内容、格式破坏功能或约束与目标相反的具体条款。
- COMPATIBILITY 将目标、精度、范围、时间等放在一起，检查是否存在共同可行的结果。判冲突须并列不可兼得的条件，难度高不等于冲突。
- RESTRICTIONS 检查工具、流程和权限限制是否有明确用途，是否阻断所有合理完成路径。不要把个人偏好的方案当作要求。

## 三、Dockerfile 能否搭出所需环境
environment 按以下七类各至少一行，必要时拆分不同能力。capability 写任务所需条件，configuration 写配置实际提供的支持及缺口。逐步核对最终运行镜像，不能把中间构建层的工具算作已安装。
- BASE 核对基础镜像、系统、架构和运行时兼容性。
- TOOLS 追踪工具、库、版本、可执行文件、动态依赖与启动入口是否进入最终镜像。
- INPUT 沿 COPY、ADD、挂载或生成步骤核对输入来源与目标位置。区分只有目录元数据、外部注入与已确认缺件。
- SERVICES 检查必要服务、显示环境、插件或接口的启动、连接条件和初始化顺序。
- ACCESS 核对工作目录、用户、读写权限、输出目录与交付收集路径是否相容。
- EXTERNAL 检查必要的下载、网络、认证和受限资源由何处提供。外部可用性未实测不得直接断言故障。
- BUILD 追踪构建上下文、跨层复制、脚本、依赖安装、运行参数与资源上限是否形成完整执行路径。
SUPPORTED 需引配置。PARTIALLY_SUPPORTED 指仅满足部分必要条件。UNSUPPORTED 要指出确定缺失或不兼容的条件。无法验证填 UNVERIFIED，不适用填 NOT_APPLICABLE。没有 Dockerfile 时明确记录，检查是否另有可核验的镜像定义。静态结论只说明配置支持程度。

## 交付
requirements → task_specification.json，reasonableness → reasonableness.json，environment → environment_matrix.json。instruction_quality 综合前两部分，environment_quality 单列环境，verdict 取两者中较差者。只要任一条目状态是 MISSING、CONFLICT、DEFECT 或 UNSUPPORTED，就必须把相应问题写入 findings，不能只写在 limitations 中。即使不影响整体通过的轻微缺项也要记录，按影响判断严重程度，type 用 INSTRUCTION_DEFECT、INPUT_DEFECT、ENVIRONMENT_DEFECT、TOOL_DEFECT 或 RESOURCE_LIMIT。程序生成 stage2.md。提交前核对七类约束、五项合理性及七类能力是否齐全。
