# 文献员开发交接

更新于 2026-12-18 · 代码基线 `43c2fe1` · 适用于从仓库源码继续开发

## 开始工作

1. 查看 [AGENTS.md](AGENTS.md) 和 [贡献指南](CONTRIBUTING.md)。用 `git rev-parse --show-toplevel`、`git status -sb` 和 `git remote -v` 确认工作区。先保留现有改动，推送前与远端核对。
2. 确保本机开发用的 Codex Skill 联接到了当前仓库。普通安装可能是单独的副本。使用项目虚拟环境，改动后重启需要加载新代码的程序。已经打开的窗口可能仍在运行旧代码。
3. 日常操作见 [README](README.md)。接入平台或改动交付流程前读 [期刊平台接入 SOP](publisher-onboarding.md)。测试用临时的 `PAPER_LIBRARIAN_HOME`。测试目录、真实任务、浏览器会话与许可都留在仓库外。

Windows 默认在 `%LOCALAPPDATA%\PaperLibrarian` 保存用户数据。共享浏览器目录为 `profiles\ustc_profile`，权限记录在 `data\permissions`，默认输出在 `downloads`。移动源码时保持用户数据目录不变。用户需自行持有 CloakBrowser 许可和相应的访问权限。

## 主要入口

| 要查的问题 | 从哪里开始 |
|---|---|
| 命令行参数、独立运行和 Codex 调用 | [download_paper.py](download_paper.py)、[__main__.py](nature_downloader/__main__.py)、[SKILL.md](SKILL.md) |
| 引文识别、标识符补全、去重、冲突、任务计划 | [reference_pdf.py](nature_downloader/reference_pdf.py)、[identifiers.py](nature_downloader/identifiers.py)、[planner.py](nature_downloader/planner.py)、[jobs.py](nature_downloader/jobs.py) |
| 桌面权限中心、任务看板、权限状态 | [permission_app.py](nature_downloader/permission_app.py)、[task_board.py](nature_downloader/task_board.py)、[permissions.py](nature_downloader/permissions.py) |
| 多平台调度与认证 | [multi.py](nature_downloader/multi.py)、[parallel_auth.py](nature_downloader/parallel_auth.py)、[auth.py](nature_downloader/auth.py) |
| 共享配置、学校条款和信息授权 | [ustc.py](nature_downloader/ustc.py)、[ustc_consent.py](nature_downloader/ustc_consent.py) |
| 单篇权限与下载、平台间并行、断点复用 | [workflow.py](nature_downloader/workflow.py)、[parallel_download.py](nature_downloader/parallel_download.py)、[batch.py](nature_downloader/batch.py)、[batch_resume.py](nature_downloader/batch_resume.py) |
| 浏览器、标签页与 PDF 交付 | [browser.py](nature_downloader/browser.py)、[tabs.py](nature_downloader/tabs.py)、[pdf_viewer.py](nature_downloader/pdf_viewer.py)、[downloader.py](nature_downloader/downloader.py) |

## 一批论文如何执行

**规划。** 使用 [命令行示例](README.md#agent-调用) 先生成 `task-plan.json`。有证据才补入口。同一入口出现相互矛盾的题名时搁置复核，不能只靠题名相同合并不同入口。公开题名默认允许联网查询，敏感或未公开稿件可用 `--no-lookup-titles`。从 PDF 提取文末引文依赖 `pdftotext`。清单原编号 `ref`、批内序号 `index` 和平台内顺序需要分别保留。

**认证。** 权限中心持续显示本机观察记录，任务看板跟踪某一批任务。超过 30 分钟标记待复核，学校会话可能仍有效。优先按公开入口、已知开放文章、订阅样本和任务代表文章决定是否放行，避免逐篇预检。平台认证、单篇全文权益、网络可达性及网站验证需分别判断。看到出版社首页或完成学校授权后还要复查论文。

- 目录共 29 个入口，14 个平台支持权限中心独立重新认证。Royal Society 从文章页发起学校认证。arXiv、Quantum、Rinton Press 仅共用浏览器。三组共 18 个平台，可在 [ustc.py](nature_downloader/ustc.py) 核对。
- 网页并发与学校单点登录并发分开控制。命令行默认单路学校登录，多路仅供统一重新认证使用。启用多路时先让一路确认会话，遇到密码页再验证是否能复用。并行期间再次出现密码页或会话丢失时收窄并发。
- 账号、密码及人机验证由本人处理。CARSI 条款和科大信息授权有两个独立开关，默认关闭。启用后仅处理核验通过的页面，授权选择第二项，信息变化时再询问。条款或披露信息不匹配时保留页面供人工确认。

**下载。** 采用 `--multi --wait-for-auth --resume` 并复用计划和对应输出目录。预检结束提示“可离开”后转入无人值守。跨平台最多 14 路，优先分配给不同平台。任务标签页归各自任务管理，连续下载复用页面，结束时清理所建标签页并保留会话。下载阶段新增的验证集中列入补办清单。服务器明确限流时暂停相应平台并显示原因，不自动轮询解限。

**核对结果。** 先看 `multi-results.json`，再按平台查 `platforms/<平台>/batch-results.json` 和任务日志。旧接口的 `failed`、`deferred` 可能包含 `unattempted`，统计时单列未尝试项。用批内序号定位 `stopped_by`，再映射回原编号。单独补办保留各自的报告，合并按原编号和入口核对。断点续跑会核对已有 PDF 的结构和哈希。比较首次下载时使用新输出目录，分别记录联网获取、本地复用和额外补办。

## 385 篇回归记录

这是一批跨 21 个平台的历史实验，服务状态和机构权益会变动。原清单共 558 篇。第一批保留 80 篇 APS，另 173 篇 APS 单独规划，尚未执行。重测沿用第一批的入口和顺序，导入后没有重复或搁置项。以下仅记录汇总，原始清单、文章、会话和任务报告均留在本机。

| 指标 | 上次 | 重测 |
|---|---:|---:|
| 首轮取得 PDF | 329 | 336 |
| 含后续补办 | 344 | 337 |
| 集中认证 | 3 分 40 秒 | 3 分 59 秒 |
| 下载 | 7 分 18 秒 | 9 分 53 秒 |
| APS / 80 | 80 | 80 |
| IEEE Xplore / 44 | 28 | 32 |
| Springer Nature Link / 17 | 6 | 14 |
| Optica / 27 | 6 | 1 |
| ScienceDirect / 17 | 13 | 15 |
| Wiley / 7 | 6 | 5 |

平台行只统计首轮。重测峰值达 14 路，首轮净增 7 篇，其中新增成功 16 篇、原成功转未完成 9 篇。上次含一份本地 MIT 缓存，重测隔离了该缓存。两轮补办范围不同。重测只额外补办了 Royal Society 一篇，最终 337 份 PDF 的 SHA-256 均不同，共 5205 页。重测发生在 Royal Society 修复期间，不能将其视为所有平台使用最终提交的完整回归。

## 未完成项和后续验证

以下是重测的 48 个未完成项。33 篇随平台暂停、未逐篇尝试，15 篇在预检或交付过程中未完成。优先依据现有报告分析，真实重试会改变站点状态，应单独记录。

| 平台 | 数量 | 证据与下一次验证 |
|---|---:|---|
| Optica | 26 | 一篇在预检通过后收到 HTTP 200 和正文中的 IP 高用量限制，余下 25 篇暂停。保留正文识别和仪表盘提示。不能据此推断学校登录过期，也不能据历史记录断言当前仍在限流。 |
| IEEE Xplore | 12 | 一篇返回 404，连续三篇权限信号不明后暂停 8 篇。分开核对 DOI 最终落点和页面信号，没有明确限流证据。这次历史实验采用单页。当前策略见下方实验约定。 |
| Springer Nature Link | 3 | 其他订阅样本仍可读，保留单篇权益待核实的状态，继续同平台其他条目。 |
| ScienceDirect、Wiley | 各 2 | 阅读器没有收到 PDF。先核对重定向、响应类型、下载事件和文件归属，再判断原因。 |
| De Gruyter Brill | 1 | 需要站点人工验证。 |
| MIT DSpace | 1 | 隔离缓存后题名或公开入口核验未通过。先查在线记录，不能把复用缓存计入联网成功。 |
| 中国光学期刊网 | 1 | 预检只有通用失败码，优先补足可区分的失败阶段和证据。 |

### Royal Society 的验证边界

[royal.py](nature_downloader/royal.py) 从文章页进入机构登录，依次选 `CSTCloudFederation`、中国科学技术大学并核对学校标识，最后点 Select。学校返回后再核对原文。PDF 可能重定向至 Silverchair，接收时限定来源链和交付主机，保存前核对首页 DOI 与题名。

实站调试确认了机构入口、联盟选项、第二项授权提交和最终 29 页 PDF。完整的学校选择、条款、授权及回跳用模拟页面测试通过。还需要在学校会话自然过期时观察一次完整流程，避免为测试清空用户的有效会话。

### 后续实验约定

- APS 和 IEEE 清单自适应加页，共享全局 14 路上限，异常减速或暂停。可用 `--aps-pages 2 --ieee-tail-pages 1` 做历史配置对照。暂缓自动探测限流解除时间以及用预印本替代 Quantum 正式版。
- 报告区分工作流首轮、独立补办与本地复用。新增实验用独立输出目录，历史结果只读。若更改重试策略，同时报告总耗时、成功数、人工干预和未尝试数。
- 修改后先运行对应模块，再按 [完整回归步骤](CONTRIBUTING.md) 验证。重点用例见 [平台健康](tests/test_platform_health.py)、[并行下载](tests/test_parallel_download.py)、[Royal Society](tests/test_royal_withdrawal.py)、[科大授权](tests/test_ustc_consent.py) 和 [引文提取](tests/test_reference_pdf.py)。

## 验证记录

在代码提交 `43c2fe1` 上，隔离数据目录的完整回归共 389 项，全部通过。使用空白 Codex 目录安装后，`doctor` 和两条样例的仅规划测试通过。Windows 长路径下曾在安装 PySide6 资源文件时遇到找不到文件的错误，改用较短的安装目录后成功。以上检查不验证个人许可在线有效性或实际订阅范围。
