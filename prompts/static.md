# 阶段 2　任务与 Judgement 静态质检
这一次会话完成两项检查，分字段返回。只依据任务材料。先填写 task，独立核查题面、输入和环境支持的合理解法。再在 judgement 字段还原评分实现并与题面对照。题面中的承诺不能根据隐藏评分条件补齐。
task.verdict 取题面与环境的较差结论。已确认的 Critical 或 Major 必须判 FAIL，否则有未决问题或关键疑点判 UNCERTAIN 并写明 limitations，其余 PASS。
judgement.verdict 只表示下文规定的覆盖率档位。评分机制缺陷独立写入 judgement.findings 并引用评分实现。即使覆盖率 100%，也要检查核心功能能否被空壳或替代信号绕过、合法结果会不会被误拒。程序会把确认的重大机制缺陷纳入最终判定。
若输出结构仅有 task，表示没有可读评分材料。仅返回 task，程序单列 Judgement 材料缺口。
