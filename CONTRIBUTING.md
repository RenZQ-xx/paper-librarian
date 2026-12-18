# 开发与发布

## 本地开发

以一个 Git 工作目录作为代码来源。在仓库根目录运行 `py -3.11 -X utf8 scripts/setup.py install`，完成后用 `doctor` 检查环境。只需启动验证时使用 `doctor --smoke`，它不会打开个人浏览器配置。

Windows 开发者可以让本机 Codex 的 `skills/paper-librarian` 通过目录联接指向该仓库。先把已有安装备份到技能目录之外。新建联接前核对目标，验证两条路径的 `Path.resolve()` 一致。安装器只接受指向当前源码目录的开发联接。修改源码后重启相关进程，正在运行的权限中心不会自动加载改动。联接会直接暴露未提交的代码，请仅使用受信任的工作区。

## 每轮改进

1. 在仓库根目录用 `git status -sb`、`git remote -v` 检查工作区与远端，运行 `git fetch origin` 对齐最新进度。保留其他人的未提交修改。共享分支出现分歧时先核对差异。
2. 编写对应测试，使用隔离的用户目录。新增出版社还要遵守[平台接入规则](publisher-onboarding.md)。自动化测试不依赖个人登录，不代做真实验证。
3. 先运行受影响模块的测试，发布前跑完整回归。修改安装器或 Skill 后，还应从空白目录验证安装，检查缺少许可、重复安装、已有修改保护和任务规划。
4. 仅暂存本轮相关文件。用 `git diff --cached --check`、`git diff --cached --stat` 和 `git diff --cached` 检查内容。排除 PDF、账号、密钥、登录链接、浏览器配置、虚拟环境、任务报告及本机路径。
5. 每轮通过验证的独立改进形成一次清晰的提交。获授权后推送到对应分支，核对远端提交与本机 HEAD。维护者的稳定分支是 `main`，外部贡献者通过分支和 Pull Request 提交。不要强制覆盖远端历史。

在独立 PowerShell 会话中运行完整回归，关闭该会话后恢复常用数据目录。

```powershell
$env:PAPER_LIBRARIAN_HOME = Join-Path $env:TEMP ("paper-librarian-test-" + [guid]::NewGuid())
.\.venv\Scripts\python.exe -X utf8 -B -m unittest discover -s tests -v
```

## 正式发布

日常提交推送后，已安装的普通用户副本保持原版本。积累到可发布的功能或修复后，维护者再决定发布版本。

- 采用 `v主版本.次版本.修订号` 标签。更新 README 的版本示例，记录新功能、兼容性、迁移方式和已知限制。
- 在验证通过的提交上生成源码包。使用 `git archive --format=zip --prefix=paper-librarian/ --output=../paper-librarian.zip HEAD`，计算 SHA-256，检查压缩包只含受版本控制的公开文件。
- 发布 GitHub Release 时指定完整提交哈希，附上 `paper-librarian.zip` 和 `SHA256SUMS.txt`。不分发第三方浏览器、许可或个人数据。
- 从 GitHub 回下载，核对标签、提交和校验值。使用独立目录验证 ZIP 安装、Codex 安装及计划生成，再记录结果。已公开标签保持不变，修复使用新版本。
