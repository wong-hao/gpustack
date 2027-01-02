# GPUStack assets

本目录存放 GPUStack 打包的内置资源（如 `model-recipes.yaml`）。

## 模型部署示例

本仓库本地维护的模型部署示例（GPUStack 控制台导出 / 导入的 YAML 及配套文件）已迁移至 [llm-inference-recipes](https://github.com/wong-hao/llm-inference-recipes) 仓库的 [inference platforms/GPUStack](https://github.com/wong-hao/llm-inference-recipes/tree/main/inference%20platforms/GPUStack) 目录统一维护，示例清单与导入 / 导出说明见其中的 [README.md](https://github.com/wong-hao/llm-inference-recipes/blob/main/inference%20platforms/GPUStack/README.md)。导入教程见 https://docs.gpustack.ai/2.3/zh/user-guide/model-deployment-management/ 。

## 上游 Recipe

GPUStack 上游的部署 recipe（社区贡献与官方维护的模型启动配置）位于仓库根目录的 [recipes/](../../recipes/README.md)：每个模型一个 YAML，按权重仓库 ID 小写命名（如 `Qwen/Qwen3-8B` 对应 `recipes/qwen/qwen3-8b.yaml`），由 `make build-recipes` 打包成 [model-recipes.yaml](../model-recipes.yaml)。二者区别：`recipes/` 是随上游维护的通用模型启动配置；上面的部署示例是从具体集群导出、可在控制台直接导入的完整部署配置。
