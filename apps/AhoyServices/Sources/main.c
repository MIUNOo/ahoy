// SPDX-License-Identifier: AGPL-3.0-only
//
// 「Ahoy Services」：Ahoy.app 包里跑网关和任务服务的那个可执行文件（2026-12-06，
// docs/2026-12-06-Mac下载即用设计.md §2.3，按运行时原型的结论改过）。
//
//   Ahoy Services ws [参数…]        跑 voice_gateway.ws_server（LaunchAgent com.speech2agent.app.wsgateway）
//   Ahoy Services task [参数…]      跑 task_server（com.speech2agent.app.taskserver）
//   Ahoy Services selfcheck         出包自检：导入每个 C 扩展、跑一次 VAD
//   Ahoy Services --print-plan ws   只打印会怎么跑（路径、环境变量），不起 Python
//
// 为什么**在进程里嵌 CPython**，而不是 execv 一个 python3.12：exec 之后进程映像就是 python3.12，
// 防火墙「是否允许传入连接」、TCC 授权框、活动监视器看到的都是它。嵌进来，进程就是这个文件——
// 名字「Ahoy Services」，`-sectcreate __TEXT __info_plist` 嵌了 Info.plist（CFBundleName Ahoy）。
// 代价是要带 libpython3.12.dylib（Contents/Frameworks，rpath 找），包里就不再需要 bin/python3.12。
//
// 做的事：
// 1. 从自己的位置（_NSGetExecutablePath + realpath）推出 Contents/，Python home =
//    Contents/Resources/ahoy-runtime/python。不在 Contents/Helpers/ 里就拒绝（退 70），不去别处找 Python。
// 2. 设环境变量（子进程也继承）：SPEECH2AGENT_ROOT（~/Library/Application Support/Ahoy，
//    launchd 的静态 plist 写不了 ~）、AHOY_LOG_FILE（~/Library/Logs/speech2agent/<label>.log）、
//    AHOY_SERVICE_VERSION / AHOY_SERVICE_BUILD（编译时定，和 ahoy-runtime.json 同一份值）、
//    AHOY_BUNDLED=1、PATH 前面补 ~/.local/bin。**不设** PYTHONHOME / PYTHONPATH /
//    PYTHONDONTWRITEBYTECODE：那些会漏给 agent 起的子进程，把用户自己的 python 搞乱；
//    这里的解释器用 PyConfig 直接配，不看任何 PYTHON* 环境变量（isolated）。
// 3. 建根目录（0700），把 stdout / stderr 先接到日志文件：Python 起不来时的报错也有地方看。
//    之后 servicelog.py 会重新打开同一个文件并负责轮转。
// 4. 初始化 CPython：isolated、不写字节码（包签了名，往里写 .pyc 会破坏签名；包里的 .pyc 是预编译的
//    unchecked-hash）、UTF-8 模式、不解析命令行里的 Python 选项；然后像 `python -m <模块>` 那样跑。
//
// 只给测试 / 联调用的两个环境变量：AHOY_ROOT_OVERRIDE（换根目录，绝对路径）、AHOY_LOG_FILE
// （已设就沿用）。LaunchAgent 的 plist 两个都不设。
#include <Python.h>

#include <errno.h>
#include <fcntl.h>
#include <mach-o/dyld.h>
#include <pwd.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#include "plan.h"

#ifndef AHOY_VERSION
#define AHOY_VERSION "0.0.0"
#endif
#ifndef AHOY_BUILD
#define AHOY_BUILD "dev"
#endif

static void usage(FILE *out) {
    fputs("用法: Ahoy Services [--print-plan] ws|task|selfcheck [参数…]\n", out);
}

// mkdir -p，新建的每一层都是 mode。已经存在的不改权限。
static int mkdir_p(const char *path, mode_t mode) {
    char buf[PATH_MAX];
    if (snprintf(buf, sizeof buf, "%s", path) >= (int)sizeof buf) return -1;
    for (char *p = buf + 1; *p; p++) {
        if (*p != '/') continue;
        *p = '\0';
        if (mkdir(buf, mode) != 0 && errno != EEXIST) return -1;
        *p = '/';
    }
    if (mkdir(buf, mode) != 0 && errno != EEXIST) return -1;
    return 0;
}

// stdout / stderr 接到日志文件（追加、0600、目录 0700）。失败就照旧，servicelog.py 还会再试一次。
static void redirect_early(const char *log_file) {
    char dir[PATH_MAX];
    snprintf(dir, sizeof dir, "%s", log_file);
    char *slash = strrchr(dir, '/');
    if (slash != NULL && slash != dir) {
        *slash = '\0';
        mkdir_p(dir, 0700);
    }
    int fd = open(log_file, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0600);
    if (fd < 0) {
        fprintf(stderr, "Ahoy Services：日志文件 %s 打不开（%s），照旧写 stderr\n", log_file, strerror(errno));
        return;
    }
    fflush(stdout);
    fflush(stderr);
    dup2(fd, STDOUT_FILENO);
    dup2(fd, STDERR_FILENO);
    close(fd);
}

static const char *home_dir(void) {
    const char *home = getenv("HOME");
    if (home != NULL && home[0] == '/') return home;
    struct passwd *pw = getpwuid(getuid());
    return pw != NULL ? pw->pw_dir : NULL;
}

// Py_GetVersion() 是「3.12.16 (main, …) [Clang …]」，取第一段。初始化之前就能调。
static void python_version(char *out, size_t len) {
    snprintf(out, len, "%s", Py_GetVersion());
    out[strcspn(out, " ")] = '\0';
}

static void print_plan(const ahoy_plan *p) {
    char pyver[32];
    python_version(pyver, sizeof pyver);
    printf("service=%s\n", p->service->name);
    printf("module=%s\n", p->service->module);
    printf("label=%s\n", p->service->label ? p->service->label : "");
    printf("version=%s\n", AHOY_VERSION);
    printf("build=%s\n", AHOY_BUILD);
    printf("python_version=%s\n", pyver);
    printf("contents=%s\n", p->contents);
    printf("python_home=%s\n", p->python_home);
    printf("executable=%s\n", p->executable);
    printf("create_root=%d\n", p->create_root);
    printf("env.SPEECH2AGENT_ROOT=%s\n", p->root);
    printf("env.AHOY_LOG_FILE=%s\n", p->log_file);
    printf("env.AHOY_SERVICE_VERSION=%s\n", AHOY_VERSION);
    printf("env.AHOY_SERVICE_BUILD=%s\n", AHOY_BUILD);
    printf("env.AHOY_BUNDLED=1\n");
    printf("env.PATH=%s\n", p->path);
    for (int i = 1; i < p->argc; i++) printf("arg=%s\n", p->argv[i]);
}

static int set_env(const ahoy_plan *p) {
    int bad = 0;
    bad |= setenv("SPEECH2AGENT_ROOT", p->root, 1);
    if (p->log_file[0]) {
        bad |= setenv("AHOY_LOG_FILE", p->log_file, 1);
    } else {
        bad |= unsetenv("AHOY_LOG_FILE");
    }
    bad |= setenv("AHOY_SERVICE_VERSION", AHOY_VERSION, 1);
    bad |= setenv("AHOY_SERVICE_BUILD", AHOY_BUILD, 1);
    bad |= setenv("AHOY_BUNDLED", "1", 1);
    bad |= setenv("PATH", p->path, 1);
    return bad;
}

static int run_python(const ahoy_plan *p) {
    PyStatus st;

    // UTF-8 模式：launchd 下没有 LANG，不开的话日志里的中文会按 C locale 走。
    PyPreConfig pre;
    PyPreConfig_InitPythonConfig(&pre);
    pre.utf8_mode = 1;
    pre.isolated = 1;
    pre.use_environment = 0;
    st = Py_PreInitialize(&pre);
    if (PyStatus_Exception(st)) Py_ExitStatusException(st);

    PyConfig cfg;
    PyConfig_InitPythonConfig(&cfg);
    cfg.isolated = 1;             // 不看 PYTHON* 环境变量、不加用户 site-packages、不把当前目录放进 sys.path
    cfg.use_environment = 0;
    cfg.user_site_directory = 0;
    cfg.safe_path = 1;
    cfg.write_bytecode = 0;       // 包是签了名的只读目录
    cfg.parse_argv = 0;           // argv 是给模块的，不是给解释器的
    cfg.install_signal_handlers = 1;

    st = PyConfig_SetBytesString(&cfg, &cfg.home, p->python_home);
    if (PyStatus_Exception(st)) goto fail;
    st = PyConfig_SetBytesString(&cfg, &cfg.executable, p->executable);
    if (PyStatus_Exception(st)) goto fail;
    st = PyConfig_SetBytesString(&cfg, &cfg.program_name, p->executable);
    if (PyStatus_Exception(st)) goto fail;
    st = PyConfig_SetBytesString(&cfg, &cfg.run_module, p->service->module);
    if (PyStatus_Exception(st)) goto fail;
    st = PyConfig_SetBytesArgv(&cfg, p->argc, p->argv);
    if (PyStatus_Exception(st)) goto fail;

    st = Py_InitializeFromConfig(&cfg);
    if (PyStatus_Exception(st)) goto fail;
    PyConfig_Clear(&cfg);
    return Py_RunMain();

fail:
    PyConfig_Clear(&cfg);
    Py_ExitStatusException(st);
}

int main(int argc, char **argv) {
    int print_only = 0;
    if (argc >= 2 && strcmp(argv[1], "--print-plan") == 0) {
        print_only = 1;
        argv[1] = argv[0];  // 把 --print-plan 吃掉，剩下的和正常调用一样
        argv++;
        argc--;
    }
    if (argc >= 2 && (strcmp(argv[1], "-h") == 0 || strcmp(argv[1], "--help") == 0)) {
        usage(stdout);
        return AHOY_EX_OK;
    }

    char exe[PATH_MAX], real[PATH_MAX];
    uint32_t n = sizeof exe;
    if (_NSGetExecutablePath(exe, &n) != 0 || realpath(exe, real) == NULL) {
        fputs("Ahoy Services：拿不到自己的路径\n", stderr);
        return AHOY_EX_LAYOUT;
    }

    ahoy_plan plan;
    char err[512] = "";
    int rc = ahoy_plan_make(&plan, real, argc, argv, home_dir(), getenv("AHOY_ROOT_OVERRIDE"),
                            getenv("AHOY_LOG_FILE"), getenv("PATH"), err, sizeof err);
    if (rc != AHOY_EX_OK) {
        fprintf(stderr, "Ahoy Services：%s\n", err);
        if (rc == AHOY_EX_USAGE) usage(stderr);
        return rc;
    }
    if (print_only) {
        print_plan(&plan);
        return AHOY_EX_OK;
    }

    struct stat sb;
    if (stat(plan.python_home, &sb) != 0 || !S_ISDIR(sb.st_mode)) {
        fprintf(stderr, "Ahoy Services：包里没有 Python 运行时：%s\n", plan.python_home);
        return AHOY_EX_LAYOUT;
    }
    if (plan.create_root && mkdir_p(plan.root, 0700) != 0) {
        fprintf(stderr, "Ahoy Services：建不了 %s（%s）\n", plan.root, strerror(errno));
        return AHOY_EX_IO;
    }
    if (plan.log_file[0]) {
        redirect_early(plan.log_file);
        fprintf(stderr, "Ahoy Services %s (%s)：启动 %s（pid %d）\n", AHOY_VERSION, AHOY_BUILD, plan.service->name,
                (int)getpid());
    }
    if (set_env(&plan) != 0) {
        fprintf(stderr, "Ahoy Services：设不了环境变量\n");
        return AHOY_EX_IO;
    }
    return run_python(&plan);
}
