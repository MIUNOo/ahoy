// SPDX-License-Identifier: AGPL-3.0-only
//
// ahoy_plan_make 的单测：参数 → 模块、路径、环境变量。不需要 Python（只编 plan.c）。
// 跑：bash apps/AhoyServices/test.sh
#include <stdio.h>
#include <string.h>

#include "../Sources/plan.h"

static int failures = 0;
static int checks = 0;

#define EXPECT_STR(got, want)                                                                \
    do {                                                                                     \
        checks++;                                                                            \
        if (strcmp((got), (want)) != 0) {                                                    \
            fprintf(stderr, "%s:%d: 期望 \"%s\"，实际 \"%s\"\n", __FILE__, __LINE__, (want), (got)); \
            failures++;                                                                      \
        }                                                                                    \
    } while (0)

#define EXPECT_INT(got, want)                                                                \
    do {                                                                                     \
        checks++;                                                                            \
        if ((got) != (want)) {                                                               \
            fprintf(stderr, "%s:%d: 期望 %d，实际 %d\n", __FILE__, __LINE__, (int)(want), (int)(got)); \
            failures++;                                                                      \
        }                                                                                    \
    } while (0)

static const char *EXE = "/Applications/Ahoy.app/Contents/Helpers/Ahoy Services";
static const char *HOME = "/Users/someone";
static const char *PLIST_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin";

static int make(ahoy_plan *p, const char *exe, int argc, char *const *argv, const char *home,
                const char *root_override, const char *log_preset, const char *path_env, char *err) {
    return ahoy_plan_make(p, exe, argc, argv, home, root_override, log_preset, path_env, err, 256);
}

static void test_ws_defaults(void) {
    char *argv[] = {"Ahoy Services", "ws", NULL};
    ahoy_plan p;
    char err[256] = "";
    EXPECT_INT(make(&p, EXE, 2, argv, HOME, NULL, NULL, PLIST_PATH, err), AHOY_EX_OK);
    EXPECT_STR(p.service->module, "voice_gateway.ws_server");
    EXPECT_STR(p.service->label, "com.speech2agent.app.wsgateway");
    EXPECT_STR(p.contents, "/Applications/Ahoy.app/Contents");
    EXPECT_STR(p.python_home, "/Applications/Ahoy.app/Contents/Resources/ahoy-runtime/python");
    EXPECT_STR(p.executable, EXE);
    EXPECT_STR(p.root, "/Users/someone/Library/Application Support/Ahoy");
    EXPECT_STR(p.log_file, "/Users/someone/Library/Logs/speech2agent/com.speech2agent.app.wsgateway.log");
    EXPECT_STR(p.path, "/Users/someone/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin");
    EXPECT_INT(p.create_root, 1);
    EXPECT_INT(p.argc, 1);
    EXPECT_STR(p.argv[0], "ws");
}

static void test_task_and_passthrough_args(void) {
    char *argv[] = {"Ahoy Services", "task", "--flag", "x", NULL};
    ahoy_plan p;
    char err[256] = "";
    EXPECT_INT(make(&p, EXE, 4, argv, HOME, NULL, NULL, PLIST_PATH, err), AHOY_EX_OK);
    EXPECT_STR(p.service->module, "task_server");
    EXPECT_STR(p.service->label, "com.speech2agent.app.taskserver");
    EXPECT_STR(p.log_file, "/Users/someone/Library/Logs/speech2agent/com.speech2agent.app.taskserver.log");
    EXPECT_INT(p.argc, 3);
    EXPECT_STR(p.argv[1], "--flag");
    EXPECT_STR(p.argv[2], "x");
}

static void test_overrides(void) {
    char *argv[] = {"Ahoy Services", "ws", NULL};
    ahoy_plan p;
    char err[256] = "";
    EXPECT_INT(make(&p, EXE, 2, argv, HOME, "/tmp/ahoy-test", "/tmp/ahoy-test/ws.log", NULL, err), AHOY_EX_OK);
    EXPECT_STR(p.root, "/tmp/ahoy-test");
    EXPECT_STR(p.log_file, "/tmp/ahoy-test/ws.log");
    // 没有 PATH：系统目录打底，前面补 ~/.local/bin
    EXPECT_STR(p.path, "/Users/someone/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin");
}

static void test_relative_root_override_rejected(void) {
    char *argv[] = {"Ahoy Services", "task", NULL};
    ahoy_plan p;
    char err[256] = "";
    EXPECT_INT(make(&p, EXE, 2, argv, HOME, "relative/dir", NULL, PLIST_PATH, err), AHOY_EX_USAGE);
}

static void test_local_bin_not_duplicated(void) {
    char *argv[] = {"Ahoy Services", "ws", NULL};
    ahoy_plan p;
    char err[256] = "";
    EXPECT_INT(make(&p, EXE, 2, argv, HOME, NULL, NULL, "/usr/bin:/Users/someone/.local/bin", err), AHOY_EX_OK);
    EXPECT_STR(p.path, "/usr/bin:/Users/someone/.local/bin");
    // 只是前缀相同的目录不算已有
    EXPECT_INT(make(&p, EXE, 2, argv, HOME, NULL, NULL, "/Users/someone/.local/bin2", err), AHOY_EX_OK);
    EXPECT_STR(p.path, "/Users/someone/.local/bin:/Users/someone/.local/bin2");
}

static void test_selfcheck(void) {
    char *argv[] = {"Ahoy Services", "selfcheck", NULL};
    ahoy_plan p;
    char err[256] = "";
    EXPECT_INT(make(&p, EXE, 2, argv, HOME, NULL, "/should/be/ignored.log", PLIST_PATH, err), AHOY_EX_OK);
    EXPECT_STR(p.service->module, "ahoy_selfcheck");
    EXPECT_STR(p.root, "/var/empty");
    EXPECT_STR(p.log_file, "");
    EXPECT_INT(p.create_root, 0);
    // 出包机器上可能没有 HOME（CI），selfcheck 照样能算
    EXPECT_INT(make(&p, EXE, 2, argv, NULL, NULL, NULL, NULL, err), AHOY_EX_OK);
    EXPECT_STR(p.path, "/usr/bin:/bin:/usr/sbin:/sbin");
}

static void test_bad_arguments(void) {
    ahoy_plan p;
    char err[256] = "";
    char *none[] = {"Ahoy Services", NULL};
    EXPECT_INT(make(&p, EXE, 1, none, HOME, NULL, NULL, NULL, err), AHOY_EX_USAGE);
    char *unknown[] = {"Ahoy Services", "iroh", NULL};
    EXPECT_INT(make(&p, EXE, 2, unknown, HOME, NULL, NULL, NULL, err), AHOY_EX_USAGE);
    // 模块名不能从命令行来：只认表里的服务名
    char *module[] = {"Ahoy Services", "voice_gateway.ws_server", NULL};
    EXPECT_INT(make(&p, EXE, 2, module, HOME, NULL, NULL, NULL, err), AHOY_EX_USAGE);
    char *ws[] = {"Ahoy Services", "ws", NULL};
    // ws / task 必须有 HOME
    EXPECT_INT(make(&p, EXE, 2, ws, NULL, NULL, NULL, NULL, err), AHOY_EX_LAYOUT);
    EXPECT_INT(make(&p, EXE, 2, ws, "relative", NULL, NULL, NULL, err), AHOY_EX_LAYOUT);
}

static void test_layout_required(void) {
    ahoy_plan p;
    char err[256] = "";
    char *ws[] = {"Ahoy Services", "ws", NULL};
    // 不在 Contents/Helpers/ 里：拒绝，不去别处找 Python
    EXPECT_INT(make(&p, "/usr/local/bin/Ahoy Services", 2, ws, HOME, NULL, NULL, NULL, err), AHOY_EX_LAYOUT);
    EXPECT_INT(make(&p, "/Applications/Ahoy.app/Contents/MacOS/Ahoy Services", 2, ws, HOME, NULL, NULL, NULL, err),
               AHOY_EX_LAYOUT);
    EXPECT_INT(make(&p, "/tmp/Helpers/Ahoy Services", 2, ws, HOME, NULL, NULL, NULL, err), AHOY_EX_LAYOUT);
    EXPECT_INT(make(&p, "Contents/Helpers/Ahoy Services", 2, ws, HOME, NULL, NULL, NULL, err), AHOY_EX_LAYOUT);
    EXPECT_INT(make(&p, NULL, 2, ws, HOME, NULL, NULL, NULL, err), AHOY_EX_LAYOUT);
    // 包放在哪都行（Downloads、被搬到别处、出包目录），只要是 Contents/Helpers/
    EXPECT_INT(make(&p, "/Users/x/Downloads/Ahoy.app/Contents/Helpers/Ahoy Services", 2, ws, HOME, NULL, NULL, NULL, err),
               AHOY_EX_OK);
    EXPECT_STR(p.python_home, "/Users/x/Downloads/Ahoy.app/Contents/Resources/ahoy-runtime/python");
}

static void test_service_table(void) {
    EXPECT_INT(ahoy_service_named("ws") != NULL, 1);
    EXPECT_INT(ahoy_service_named("task") != NULL, 1);
    EXPECT_INT(ahoy_service_named("selfcheck") != NULL, 1);
    EXPECT_INT(ahoy_service_named("") == NULL, 1);
    EXPECT_INT(ahoy_service_named(NULL) == NULL, 1);
}

int main(void) {
    test_ws_defaults();
    test_task_and_passthrough_args();
    test_overrides();
    test_relative_root_override_rejected();
    test_local_bin_not_duplicated();
    test_selfcheck();
    test_bad_arguments();
    test_layout_required();
    test_service_table();
    if (failures) {
        fprintf(stderr, "plan 单测：%d / %d 项失败\n", failures, checks);
        return 1;
    }
    printf("  plan 单测：%d 项全过\n", checks);
    return 0;
}
