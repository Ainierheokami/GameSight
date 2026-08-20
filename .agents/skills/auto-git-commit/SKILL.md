---
name: auto-git-commit
description: 每次完成代码更改、重构或调试任务后，自动执行 Git 检查、暂存与规范提交留档，确保工作区整洁且便于版本回滚与故障还原。
---

# 自动化变更提交留档工作流 (Auto Git Commit Workflow)

每次完成代码开发、优化、重构或问题修复，并且通过验证后，必须主动执行以下 Git 提交留档流程，防止代码丢失或无法还原。

## 1. 执行准则与规范

1. **原子提交**：每次提交仅包含该任务相关的修改，不包含无关文件或临时产物。
2. **提交信息规范**：严格遵循 `<type>: <description>` 格式，且描述使用中文：
   - `feat: <新功能或重构特性>`
   - `fix: <问题修复>`
   - `refactor: <代码重构优化>`
   - `style: <界面视觉与样式调整>`
   - `test: <测试用例新增或调整>`
   - `docs: <文档说明更新>`
3. **保持工作区整洁**：提交前确保临时测试文件已自毁清理，无未跟踪的垃圾文件。

## 2. 标准提交指令模版

```powershell
# 1. 检查工作区变动
git status

# 2. 暂存所有相关变更
git add src/ webui/ tests/ start_webui.bat .gitignore .agents/

# 3. 规范化提交
git commit -m "<type>: <中文说明>"
```\n