// ZapFlic launcher.
//
// macOS only lets a process use Bluetooth if the "responsible" app declares
// NSBluetoothAlwaysUsageDescription. A plain Python started by launchd has no
// such declaration and would be refused (or killed) by TCC. This tiny program
// lives inside ZapFlic.app (whose Info.plist declares the usage), spawns the
// real bridge as a child (children inherit the responsible app), forwards
// termination signals and exits with the child's status.
//
// Usage: ZapFlic.app/Contents/MacOS/ZapFlic <program> [args...]

import Foundation

var childPid: pid_t = 0

let args = Array(CommandLine.arguments.dropFirst())
guard !args.isEmpty else {
    FileHandle.standardError.write("usage: ZapFlic <program> [args...]\n".data(using: .utf8)!)
    exit(64)
}

var cArgs: [UnsafeMutablePointer<CChar>?] = args.map { strdup($0) }
cArgs.append(nil)
let spawnResult = posix_spawn(&childPid, args[0], nil, nil, cArgs, environ)
guard spawnResult == 0 else {
    FileHandle.standardError.write("ZapFlic: cannot start \(args[0]): errno \(spawnResult)\n".data(using: .utf8)!)
    exit(71)
}

for sig in [SIGTERM, SIGINT, SIGHUP] {
    signal(sig) { received in
        if childPid > 0 { kill(childPid, received) }
    }
}

var status: Int32 = 0
while waitpid(childPid, &status, 0) == -1 && errno == EINTR {}
let termSignal = status & 0x7F
exit(termSignal == 0 ? (status >> 8) & 0xFF : 128 + termSignal)
