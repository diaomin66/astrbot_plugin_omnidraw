# 副脑文本模型

副脑通过 `optimizer_config.chain_optimizer` 指向的节点按 OpenAI Chat Completions 方式请求 `optimizer_model`（Gemini 原生节点会自动跳过副脑优化）。

`optimizer_config.use_astrbot_provider` 仅作为历史兼容字段保留，当前运行时不调用 AstrBot 宿主 Chat Provider。

如果副脑节点不可用或返回异常，副脑会自动降级并保留用户原始提示词，不中断生图。

