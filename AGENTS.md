# 项目运行文件位置

- Windows 上运行本项目的安装、下载、构建和验收命令前，在当前 PowerShell 进程点源加载 `tools/maint/use-d-workspace.ps1`。该脚本把项目的包缓存、工具缓存、临时文件和日志目录放在本工作区的 D 盘。
- 项目安装、构建和验收输出直接显示在终端。模型权重使用 `CXO_MODEL_CACHE`，中间产物和验收数据使用 `CXO_RUN_DIR` 下对应的目录。Codex 内置诊断日志按用户确认的例外继续使用 D 盘配置。
- Docker Desktop 的镜像、构建缓存、命名卷及容器日志位于它的虚拟数据盘。执行本项目的 Docker 拉取、构建或启动前，先核实 Docker Desktop 的 Disk image location 已指向 D 盘。在 WSL 中执行时，模型和项目验收的绑定目录使用对应的 `/mnt/d/` 路径。
