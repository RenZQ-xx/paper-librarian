# 项目开发

修改代码前确认 Git 仓库根目录、分支和工作区状态。开发版 Skill 可以直接联接到仓库，避免另改一份已安装的副本。测试使用临时数据目录，禁止将用户数据、真实会话或本机路径写入仓库。

仅在用户已授权的开发与发布范围内，按仓库的 CONTRIBUTING.md 完成测试、审查、提交和推送。普通论文下载、权限复核及本地数据迁移不触发 Git 发布。稳定改进同步到跟踪分支，正式版本单独发布。

# 论文下载任务

使用项目 `.venv` 的 `download_paper.py`；临时验证脚本复用 `nature_downloader.browser.browser_session` 和 `workflow.process_article`。

跨平台清单优先用 [集中认证模式](README.md#跨平台集中认证)（`--multi --wait-for-auth --resume`，每个任务单独指定输出目录）。在预检阶段集中提示需要操作的页面，看到“可离开”后告知用户可以去做其他事。无人值守下载期间遇到额外验证，在结束时按 `multi-results.json` 汇总待补办项。

编写、修改或运行浏览器下载脚本时，遵循 [期刊平台接入 SOP 的标签页生命周期规则](publisher-onboarding.md#标签页生命周期)。完成条件包含页面收尾和会话保留，人工验证等待期间保留所需页面。

接入新出版社或扩展交付流程时，先读 [期刊平台接入 SOP](publisher-onboarding.md)。
