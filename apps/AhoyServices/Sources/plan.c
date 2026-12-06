// SPDX-License-Identifier: AGPL-3.0-only
#include "plan.h"

#include <stdarg.h>
#include <stdio.h>
#include <string.h>

// label 和 apps/Speech2Agent/Sources/Shared/Protocol/ServiceLayout.swift 的打包模式一致
// （com.speech2agent.app.*，§2.1）；Tests/test_plan.c 和包里的 LaunchAgent plist 都对着它核。
const ahoy_service ahoy_services[] = {
    {"ws", "voice_gateway.ws_server", "com.speech2agent.app.wsgateway"},
    {"task", "task_server", "com.speech2agent.app.taskserver"},
    // 出包自检：导入每个带 C 扩展的模块、跑一次 VAD。和服务同一个进程身份、同一套 entitlements，
    // 签名后在 hardened runtime 下跑它，才算验过「这个启动器加载得了包里的 .so」。
    {"selfcheck", "ahoy_selfcheck", NULL},
    {NULL, NULL, NULL},
};

const ahoy_service *ahoy_service_named(const char *name) {
    if (name == NULL) return NULL;
    for (const ahoy_service *s = ahoy_services; s->name != NULL; s++) {
        if (strcmp(s->name, name) == 0) return s;
    }
    return NULL;
}

static int fail(char *err, size_t errlen, int code, const char *fmt, ...) {
    if (err != NULL && errlen > 0) {
        va_list ap;
        va_start(ap, fmt);
        vsnprintf(err, errlen, fmt, ap);
        va_end(ap);
    }
    return code;
}

// snprintf 截断了就算失败（路径被截一半比报错更糟）。
static int fmt(char *dst, size_t len, const char *f, ...) {
    va_list ap;
    va_start(ap, f);
    int n = vsnprintf(dst, len, f, ap);
    va_end(ap);
    return n >= 0 && (size_t)n < len;
}

// 去掉最后一段：/a/b/c → /a/b。没有可去的返回 0。
static int parent(char *path) {
    char *slash = strrchr(path, '/');
    if (slash == NULL || slash == path) return 0;
    *slash = '\0';
    return 1;
}

static const char *last_component(const char *path) {
    const char *slash = strrchr(path, '/');
    return slash ? slash + 1 : path;
}

// PATH 里有没有这一项（按「:」整段比，不做子串匹配）。
static int path_has(const char *path, const char *dir) {
    size_t n = strlen(dir);
    const char *p = path;
    while (*p) {
        const char *end = strchr(p, ':');
        size_t len = end ? (size_t)(end - p) : strlen(p);
        if (len == n && strncmp(p, dir, n) == 0) return 1;
        if (!end) break;
        p = end + 1;
    }
    return 0;
}

int ahoy_plan_make(ahoy_plan *plan, const char *exe_real, int argc, char *const *argv,
                   const char *home, const char *root_override, const char *log_preset,
                   const char *path_env, char *err, size_t errlen) {
    memset(plan, 0, sizeof *plan);

    if (argc < 2) {
        return fail(err, errlen, AHOY_EX_USAGE, "要一个服务名：ws、task 或 selfcheck");
    }
    plan->service = ahoy_service_named(argv[1]);
    if (plan->service == NULL) {
        return fail(err, errlen, AHOY_EX_USAGE, "不认识的服务名「%s」：只有 ws、task、selfcheck", argv[1]);
    }

    // 自己应该在 <…>.app/Contents/Helpers/ 里。不在就别猜：猜错了会拿别处的 Python 跑。
    if (exe_real == NULL || exe_real[0] != '/') {
        return fail(err, errlen, AHOY_EX_LAYOUT, "拿不到启动器自己的绝对路径");
    }
    if (!fmt(plan->executable, sizeof plan->executable, "%s", exe_real)) {
        return fail(err, errlen, AHOY_EX_LAYOUT, "路径太长");
    }
    char dir[PATH_MAX];
    if (!fmt(dir, sizeof dir, "%s", exe_real) || !parent(dir) || strcmp(last_component(dir), "Helpers") != 0) {
        return fail(err, errlen, AHOY_EX_LAYOUT, "启动器不在 Contents/Helpers/ 里：%s", exe_real);
    }
    if (!parent(dir) || strcmp(last_component(dir), "Contents") != 0) {
        return fail(err, errlen, AHOY_EX_LAYOUT, "启动器不在 Contents/Helpers/ 里：%s", exe_real);
    }
    fmt(plan->contents, sizeof plan->contents, "%s", dir);
    if (!fmt(plan->python_home, sizeof plan->python_home, "%s/%s", plan->contents, AHOY_REL_PYTHON_HOME)) {
        return fail(err, errlen, AHOY_EX_LAYOUT, "路径太长");
    }

    int is_service = plan->service->label != NULL;
    int has_home = home != NULL && home[0] == '/';
    if (is_service && !has_home) {
        return fail(err, errlen, AHOY_EX_LAYOUT, "没有 HOME（要靠它定配置目录和日志目录）");
    }

    // 根目录。launchd 的静态 plist 写不了 ~，所以由这里定；**永远设**：不设的话两个 config.py
    // 会往上找 .env.example、找不到就落到当前目录（launchd 下是 /）。
    if (root_override != NULL && root_override[0] != '\0') {
        if (root_override[0] != '/') {
            return fail(err, errlen, AHOY_EX_USAGE, "AHOY_ROOT_OVERRIDE 要是绝对路径：%s", root_override);
        }
        if (!fmt(plan->root, sizeof plan->root, "%s", root_override)) {
            return fail(err, errlen, AHOY_EX_USAGE, "AHOY_ROOT_OVERRIDE 太长");
        }
    } else if (is_service) {
        if (!fmt(plan->root, sizeof plan->root, "%s/Library/Application Support/Ahoy", home)) {
            return fail(err, errlen, AHOY_EX_LAYOUT, "路径太长");
        }
    } else {
        // selfcheck：读一个空目录当根（.env 不存在 = 全用默认值），不在出包的机器上建任何目录。
        fmt(plan->root, sizeof plan->root, "%s", "/var/empty");
    }
    plan->create_root = is_service;

    // 日志：服务自己写（voice_gateway / task_server 的 servicelog.py 认 AHOY_LOG_FILE）。
    // 环境里已经有就沿用（联调时指到临时目录）；selfcheck 不写文件，照旧 stdout。
    if (is_service) {
        if (log_preset != NULL && log_preset[0] != '\0') {
            if (!fmt(plan->log_file, sizeof plan->log_file, "%s", log_preset)) {
                return fail(err, errlen, AHOY_EX_USAGE, "AHOY_LOG_FILE 太长");
            }
        } else if (!fmt(plan->log_file, sizeof plan->log_file, "%s/Library/Logs/speech2agent/%s.log", home,
                        plan->service->label)) {
            return fail(err, errlen, AHOY_EX_LAYOUT, "路径太长");
        }
    }

    // PATH：plist 给的那条（Homebrew + 系统目录）前面补上 ~/.local/bin。claude / codex 本身
    // task-server 会自己去常见位置找（local_cli.py）；这条兜的是 agent 再 fork 出去的子进程。
    const char *base = (path_env != NULL && path_env[0] != '\0') ? path_env : AHOY_BASE_PATH;
    char local_bin[PATH_MAX] = "";
    if (has_home) fmt(local_bin, sizeof local_bin, "%s/.local/bin", home);
    int ok = (local_bin[0] && !path_has(base, local_bin))
                 ? fmt(plan->path, sizeof plan->path, "%s:%s", local_bin, base)
                 : fmt(plan->path, sizeof plan->path, "%s", base);
    if (!ok) return fail(err, errlen, AHOY_EX_USAGE, "PATH 太长");

    // sys.argv：服务名之后的参数原样交给模块（比如联调时 ws 的 --port）。第 0 个由 runpy 换成模块路径。
    plan->argc = argc - 1;
    plan->argv = argv + 1;
    return AHOY_EX_OK;
}
