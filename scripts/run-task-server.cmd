@echo off
REM task-server 的启动包装。
REM
REM 计划任务的 action 没法直接设环境变量，而 task_server 是 src 布局又没有
REM 安装成包，必须有 PYTHONPATH。所以包一层，顺带把工作目录也定死。

setlocal
set "REPO=%~dp0.."
pushd "%REPO%"
set "PYTHONPATH=%REPO%\task_server\src"
"%REPO%\.venv\Scripts\python.exe" -m task_server
popd
