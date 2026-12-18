# 论文下载任务

使用项目 `.venv` 的 `download_paper.py`；临时验证脚本复用 `nature_downloader.browser.browser_session` 和 `workflow.process_article`。

跨平台清单优先用 [集中认证模式](README.md#跨平台集中认证)（`--multi --wait-for-auth --resume`，每个任务单独指定输出目录）。在预检阶段集中提示需要操作的页面，看到“可离开”后告知用户可以去做其他事。无人值守下载期间遇到额外验证，在结束时按 `multi-results.json` 汇总待补办项。

编写、修改或运行浏览器下载脚本时，遵循 [期刊平台接入 SOP 的标签页生命周期规则](publisher-onboarding.md#标签页生命周期)。完成条件包含页面收尾和会话保留，人工验证等待期间保留所需页面。

接入新出版社或扩展交付流程时，先读 [期刊平台接入 SOP](publisher-onboarding.md)。
