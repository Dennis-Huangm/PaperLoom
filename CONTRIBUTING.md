# 贡献与验证

欢迎通过 [GitHub Issues](https://github.com/Dennis-Huangm/PaperLoom/issues) 提交可复现的问题或功能建议。请提供版本、平台、复现步骤、预期结果和脱敏日志，不要上传 `.env`、真实凭据、个人配置或研究数据。

## 开发环境

克隆仓库，在独立 Python 环境中安装：

```bash
python -m pip install -e '.[gui,dev]'
python -m pytest -q
python -m compileall -q src tests
python -m pip check
```

Windows 也可运行 `scripts/setup_environment.ps1 -Dev`，再使用 `.venv/Scripts/python.exe`。核心回归测试使用隔离目录与模拟服务，不调用真实模型。`tests/browser/` 的可选浏览器验收需自行准备 Playwright。

源码、模板、静态资源、用户文档及测试均可参与贡献。保证研究方向与论文修订版的边界，保留历史成果，并在独立演示数据上验证页面。用户数据不应成为测试依赖。


## 可选的真实论文回归

`scripts/maintenance/experiment_regression.py` 只针对三篇固定版本的本地 PDF：RecRSI v1、VectorEdits v1 和 Auto-Encoding Variational Bayes v11。需要在 `--library` 指向的本地报告库中已有对应 PDF、元数据和图示清单；脚本校验文件摘要，不下载论文，不改报告库。

- 默认离线复放：`python scripts/maintenance/experiment_regression.py work/experiment-run`。须有先前的录制目录，提示、底稿、原表或草稿变化时会报错，不会转成在线请求。
- 只有显式添加 `--live` 才会向当前配置的模型发送论文内容并产生费用。使用新的输出目录；可用 `--paper 2506.15903` 只选一篇。只跑文本阶段，原稿和提示保存在本地，不应提交到仓库。

添加 `--review` 可在录制和复放时包含成文后的独立审读。两次运行须选择相同的阶段，旧录制不加该参数即可复放。审读记录缺失、提示变化或请求失败会使此次回归失败。

在线录制会在各阶段保存 `metrics.json`，记录耗时（秒）、尝试结果和可用的 token 统计。比较时应核对底稿和原表是否一致，并单独查看审读耗时、推理用量和报告中的实验条件。复放耗时不能代表在线生成速度。

脚本检查记录、原表数量、结构和出处定位。还需按输出的问题人工回看 PDF：实验条件和数字是否相符，引用范围是否真的包含结论。不要将离线复放通过视作事实正确。

## 源码导航

`src/paperloom/` 按研究任务组织实现，先从对应领域目录进入：

```text
src/paperloom/
├── discovery/       # 论文发现、筛选与每日推荐
├── profiles/        # 研究方向、检索草稿与方向小综述
├── sources/         # 原文解析、图示与来源定位
├── reports/         # 本地报告生成、呈现与报告库读取
│   └── tables/      # 表格摘录、整理、放置与兼容读取
├── reading/         # 阅读会话、引用范围与原文查阅
├── papers/          # 论文资料、阅读状态、本地检索与备份
├── versions/        # 版本追踪与材料更新
├── related_work/    # 相关工作地图
├── integrations/    # Zotero、Obsidian 与邮件
├── runtime/
│   ├── jobs/        # 持久化任务、取消、恢复与调度
│   └── model_access/ # 模型调用、连接配置与请求预算
└── web/
    └── routes/      # 按研究任务分组的页面适配
```

根目录保留命令入口和少量通用定义；`resources.py` 定位安装包中的
`templates/` 与 `static/`，实现文件移动不改变资源地址。
跨入口任务与本地检索不导入网页目录；保存到任务回执的成果链接由
`runtime/artifacts.py` 统一处理。表格的放置规则由
`reports/tables/placement.py` 统一处理，当前发布和旧格式恢复共用实现。

单篇本地报告从 `reports/report_builder.py` 进入。`report.py` 编排模型调用，
`report_publication.py` 中的 `ReportPublisher` 负责新报告和历史草稿的定稿，
`report_citations.py` 绑定报告出处引用。表格改动从 `reports/tables/` 进入：
`table_markdown.py` 解析摘录，`table_organization.py` 负责表格整理，
`report_tables.py` 冻结和展示单元格，`legacy_tables.py` 读取历史表注并提供默认表注展示。

`tests/` 按对应领域归组，`browser/` 与 `fixtures/` 保留原位置。
`scripts/maintenance/` 保存报告修复及维护工具；Windows 启动与安装脚本
保留原位置。Python 包和发行包统一命名为 `paperloom`；命令入口为
`paperloom` 或 `python -m paperloom`，网页入口为 `paperloom.web.create_app`。

## 版本与验证

项目通过仓库源码安装与更新。版本由 `pyproject.toml` 和 `src/paperloom/__init__.py` 共同声明，可通过 `paperloom --version` 查看；功能与行为变化记录在 `CHANGELOG.md`。

提交前运行开发环境中的验证命令，检查网页、模板、静态资源及 `paperloom` / `python -m paperloom` 入口。新增或重命名的源码文件需加入 Git 跟踪；校验公开文档的相对链接和截图来源，确保个人配置、研究数据和内部记录不进入仓库。
