// SPDX-License-Identifier: AGPL-3.0-only
//
// 「Ahoy Services」启动器要做什么（纯计算，不碰文件系统以外的任何东西，也不碰 Python）。
// main.c 拿它去初始化嵌入的 CPython；Tests/test_plan.c 直接测它；`--print-plan` 把它打印出来。
#ifndef AHOY_PLAN_H
#define AHOY_PLAN_H

#include <limits.h>
#include <stddef.h>

// 退出码（sysexits 风格；launchd 的 `last exit code` 里看得到）。
#define AHOY_EX_OK 0
#define AHOY_EX_USAGE 64    // 不认识的服务名、覆盖路径不是绝对路径
#define AHOY_EX_LAYOUT 70   // 找不到自己 / 不在 Ahoy.app 的布局里
#define AHOY_EX_IO 74       // 建目录、开日志失败

// 包里的相对位置（相对 Contents/），和 ahoy-runtime.json 的 "layout" 是同一套，
// scripts/release-mac.sh 写清单时照抄、出包自检时逐条核对。
#define AHOY_REL_PYTHON_HOME "Resources/ahoy-runtime/python"
#define AHOY_REL_LIBPYTHON "Frameworks/libpython3.12.dylib"

// 没有 PATH 时（直接从终端以外的地方起）给的底。launchd 起的进程 PATH 来自包里的 plist。
#define AHOY_BASE_PATH "/usr/bin:/bin:/usr/sbin:/sbin"

typedef struct {
    const char *name;    // 第一个参数：ws / task / selfcheck
    const char *module;  // 跑哪个模块（相当于 python -m <module>）
    const char *label;   // LaunchAgent 的 label；日志文件名跟它走。selfcheck 为 NULL（不写日志文件）
} ahoy_service;

typedef struct {
    const ahoy_service *service;
    char contents[PATH_MAX];     // …/Ahoy.app/Contents
    char python_home[PATH_MAX];  // PyConfig.home
    char executable[PATH_MAX];   // PyConfig.executable = 启动器自己（包里没有 python3.12 可执行文件）
    char root[PATH_MAX];         // SPEECH2AGENT_ROOT
    char log_file[PATH_MAX];     // AHOY_LOG_FILE（selfcheck 为空串）
    char path[4096];             // 子进程用的 PATH
    int create_root;             // 要不要先建 root（0700）：ws / task 要，selfcheck 不要
    int argc;                    // 交给 Python 的 sys.argv（第 0 个由 runpy 换成模块路径）
    char *const *argv;
} ahoy_plan;

// 已知的服务表（以 name == NULL 结尾）。
extern const ahoy_service ahoy_services[];

// 按名字找服务；找不到返回 NULL。
const ahoy_service *ahoy_service_named(const char *name);

// 算出整个计划。
//   exe_real      启动器的真实路径（realpath 过的 _NSGetExecutablePath）
//   argc/argv     main 的参数（argv[1] 是服务名，后面的原样交给 Python）
//   home          用户家目录（HOME，没有就 getpwuid）
//   root_override AHOY_ROOT_OVERRIDE：只给测试 / 联调换一个根目录（必须是绝对路径），NULL 或空 = 默认
//   log_preset    进程环境里已有的 AHOY_LOG_FILE（非空就沿用），NULL 或空 = 默认
//   path_env      进程环境里的 PATH，NULL = 用 AHOY_BASE_PATH
// 成功返回 AHOY_EX_OK；失败返回退出码，并把原因写进 err。
int ahoy_plan_make(ahoy_plan *plan, const char *exe_real, int argc, char *const *argv,
                   const char *home, const char *root_override, const char *log_preset,
                   const char *path_env, char *err, size_t errlen);

#endif
