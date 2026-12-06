// SPDX-License-Identifier: AGPL-3.0-only
import XCTest

/// `launchctl print` / `print-disabled` 的解析（2026-12-06，WP7）。样本是在开发机上**只读**抓的真输出
/// （`launchctl print gui/$(id -u)/<label>`），用户名、套接字路径换成了占位。
final class LaunchdStatusTests: XCTestCase {
    /// 仓库模式装的 task-server，在跑。
    static let runningTaskServer = """
    gui/501/com.speech2agent.taskserver = {
    \tactive count = 1
    \tpath = /Users/someone/Library/LaunchAgents/com.speech2agent.taskserver.plist
    \ttype = LaunchAgent
    \tstate = running

    \tprogram = /Users/someone/Projects/speech2agent/.venv/bin/python
    \targuments = {
    \t\t/Users/someone/Projects/speech2agent/.venv/bin/python
    \t\t-m
    \t\ttask_server
    \t}

    \tworking directory = /Users/someone/Projects/speech2agent

    \tstdout path = /Users/someone/Library/Logs/speech2agent/com.speech2agent.taskserver.log
    \tstderr path = /Users/someone/Library/Logs/speech2agent/com.speech2agent.taskserver.log
    \tinherited environment = {
    \t\tSSH_AUTH_SOCK => /var/run/com.apple.launchd.XXXXXXXX/Listeners
    \t}

    \tdefault environment = {
    \t\tPATH => /usr/bin:/bin:/usr/sbin:/sbin
    \t}

    \tenvironment = {
    \t\tOSLogRateLimit => 64
    \t\tPATH => /opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin
    \t\tXPC_SERVICE_NAME => com.speech2agent.taskserver
    \t}

    \tdomain = gui/501 [100024]
    \tasid = 100024
    \tminimum runtime = 5
    \texit timeout = 5
    \truns = 5
    \tpid = 22886
    \timmediate reason = semaphore
    \tforks = 62
    \texecs = 1
    \tinitialized = 1
    \ttrampolined = 1
    \tstarted suspended = 0
    \tproxy started suspended = 0
    \tchecked allocations = 0 (queried = 1)
    \tchecked allocations reason = no host
    \tchecked allocations flags = 0x0
    \tlast terminating signal = Terminated: 15

    \tsemaphores = {
    \t\tsuccessful exit => 0
    \t}

    \tresource coalition = {
    \t\tID = 1173
    \t\ttype = resource
    \t\tstate = active
    \t\tactive count = 1
    \t\tname = com.speech2agent.taskserver
    \t}

    \tjetsam coalition = {
    \t\tID = 1174
    \t\ttype = jetsam
    \t\tstate = active
    \t\tactive count = 1
    \t\tname = com.speech2agent.taskserver
    \t}

    \tspawn type = interactive (4)
    \tjetsam priority = 40
    \tjetsam memory limit (active) = (unlimited)
    \tjetsam memory limit (inactive) = (unlimited)
    \tjetsamproperties category = daemon
    \tjetsam thread limit = 32
    \tcpumon = default

    \tproperties = runatload | inferred program | managed LWCR | has LWCR
    }

    """

    /// 一个加载着、没在跑的（别家 App 提交的 job）。
    static let notRunning = """
    gui/501/com.example.ShipIt = {
    \tactive count = 0
    \tpath = (submitted by Example[23858])
    \ttype = Submitted
    \tstate = not running

    \tprogram = /Applications/Example.app/Contents/Frameworks/Squirrel.framework/Resources/ShipIt
    \targuments = {
    \t\t/Applications/Example.app/Contents/Frameworks/Squirrel.framework/Resources/ShipIt
    \t}

    \tdomain = gui/501 [100024]
    \tminimum runtime = 2
    \texit timeout = 5
    \tnice = -1
    \truns = 1
    \tlast exit code = 0

    \tresource coalition = {
    \t\tID = 169799
    \t\ttype = resource
    \t\tstate = active
    \t\tactive count = 1
    \t}

    \tspawn type = daemon (3)
    \tjob state = exited

    \tproperties = inferred program
    }

    """

    /// ServiceManagement 管的那种（`managed_by`、`parent bundle …`）。
    static let managed = """
    gui/501/XXXXXXXXXX.com.example.Helper = {
    \tactive count = 2
    \tpath = (submitted by smd.327)
    \ttype = Submitted
    \tmanaged_by = com.apple.xpc.ServiceManagement
    \tstate = running

    \tprogram identifier = XXXXXXXXXX.com.example.Helper (mode: 1)
    \tparent bundle identifier = com.example.App
    \tparent bundle version = 1091
    \tBTM uuid = EB1E82CA-D488-4EF8-8C23-539F09B42D2C
    \tpid = 783
    }

    """

    static let notFound = """
    Bad request.
    Could not find service "com.speech2agent.app.wsgateway" in domain for user gui: 501

    """

    func testParsesRunningJob() throws {
        let job = try XCTUnwrap(LaunchdJob.parse(Self.runningTaskServer))
        XCTAssertEqual(job.state, "running")
        XCTAssertEqual(job.pid, 22886)
        XCTAssertEqual(job.type, "LaunchAgent")
        XCTAssertEqual(job.path, "/Users/someone/Library/LaunchAgents/com.speech2agent.taskserver.plist")
        XCTAssertEqual(job.program, "/Users/someone/Projects/speech2agent/.venv/bin/python")
        XCTAssertNil(job.lastExitCode)
        XCTAssertTrue(job.isRunning)
        XCTAssertTrue(job.isAlive)
    }

    /// 嵌套段落里的 `state = active` 不算顶层的 state（`gatewayctl.sh` 的 `launchd_alive` 也只认顶层）。
    func testNestedStateIsIgnored() throws {
        let job = try XCTUnwrap(LaunchdJob.parse(Self.notRunning))
        XCTAssertEqual(job.state, "not running")
        XCTAssertEqual(job.lastExitCode, "0")
        XCTAssertNil(job.pid)
        XCTAssertFalse(job.isRunning)
        XCTAssertFalse(job.isAlive)
    }

    func testParsesServiceManagementFields() throws {
        let job = try XCTUnwrap(LaunchdJob.parse(Self.managed))
        XCTAssertEqual(job.managedBy, "com.apple.xpc.ServiceManagement")
        XCTAssertEqual(job.parentBundleIdentifier, "com.example.App")
        XCTAssertEqual(job.parentBundleVersion, "1091")
        XCTAssertEqual(job.pid, 783)
        XCTAssertTrue(job.isRunning)
    }

    func testAliveWhileShuttingDown() {
        XCTAssertTrue(LaunchdJob(state: "SIGTERMed").isAlive)
        XCTAssertFalse(LaunchdJob(state: "SIGTERMed").isRunning)
        XCTAssertFalse(LaunchdJob(state: nil).isAlive)
        XCTAssertFalse(LaunchdJob(state: "").isAlive)
    }

    func testLookup() {
        XCTAssertEqual(LaunchdLookup.from(exitCode: 113, output: Self.notFound), .notLoaded)
        XCTAssertEqual(LaunchdLookup.from(exitCode: 0, output: Self.runningTaskServer).isRunning, true)
        XCTAssertEqual(LaunchdLookup.from(exitCode: 0, output: Self.notRunning).isLoaded, true)
        XCTAssertEqual(LaunchdLookup.from(exitCode: 0, output: Self.notRunning).isRunning, false)
        XCTAssertEqual(LaunchdLookup.from(exitCode: -1, output: "launch failed"), .failed(-1))
        XCTAssertEqual(LaunchdLookup.from(exitCode: 0, output: "garbage"), .failed(0))
        XCTAssertNil(LaunchdJob.parse(Self.notFound))
    }

    func testPrintDisabled() {
        let output = """
        \tdisabled services = {
        \t\t"com.speech2agent.irohbridge" => enabled
        \t\t"com.speech2agent.gateway" => disabled
        \t\t"com.speech2agent.wsgateway" => disabled
        \t\t"com.example.old" => true
        \t\t"com.example.old2" => false
        \t}
        """
        XCTAssertEqual(LaunchdDisabled.parse(output), [
            "com.speech2agent.irohbridge": false,
            "com.speech2agent.gateway": true,
            "com.speech2agent.wsgateway": true,
            "com.example.old": true,
            "com.example.old2": false,
        ])
    }

    func testCommands() {
        XCTAssertEqual(LaunchctlCommand.print("com.speech2agent.app.wsgateway", uid: 501), ["print", "gui/501/com.speech2agent.app.wsgateway"])
        XCTAssertEqual(LaunchctlCommand.kickstart("x", uid: 501, kill: true), ["kickstart", "-k", "gui/501/x"])
        XCTAssertEqual(LaunchctlCommand.kickstart("x", uid: 501, kill: false), ["kickstart", "gui/501/x"])
        XCTAssertEqual(LaunchctlCommand.bootout("x", uid: 501), ["bootout", "gui/501/x"])
        XCTAssertEqual(LaunchctlCommand.printDisabled(uid: 501), ["print-disabled", "gui/501"])
        XCTAssertFalse(LaunchctlCommand.mutatingVerbs.contains("print"))
        XCTAssertTrue(LaunchctlCommand.mutatingVerbs.contains("kickstart"))
    }
}
