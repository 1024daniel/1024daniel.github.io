// Automator → Application → Run JavaScript
ObjC.import("AppKit");

const launcherName = "OpenClash 代理启动器";
const ui = Application.currentApplication();
ui.includeStandardAdditions = true;

// Keep paths and user input in argv, including app names containing quotes.
function command(path, args) {
    const task = $.NSTask.alloc.init;
    const pipe = $.NSPipe.pipe;
    task.launchPath = path;
    task.arguments = args;
    task.standardOutput = pipe;
    task.standardError = pipe;
    task.launch;
    const data = pipe.fileHandleForReading.readDataToEndOfFile;
    task.waitUntilExit;
    return {
        status: task.terminationStatus,
        output: ObjC.unwrap($.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding)).trim()
    };
}

function parseEndpoint(value, gateway) {
    const text = value.trim();
    const address = /^\d+$/.test(text) ? gateway + ":" + text : text;
    const match = /^([a-z0-9.-]+):(\d{1,5})$/i.exec(address);
    if (!match || Number(match[2]) < 1 || Number(match[2]) > 65535) {
        throw new Error("请输入“路由器地址:端口”，端口范围为 1–65535。");
    }
    const host = match[1];
    const labels = host.split(".");
    const valid = /^[\d.]+$/.test(host)
        ? labels.length === 4 && labels.every(s => /^(0|[1-9]\d{0,2})$/.test(s) && Number(s) <= 255)
        : host.length <= 253 && labels.every(s => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/i.test(s));
    if (!valid) throw new Error("请输入路由器的局域网 IPv4 地址或主机名。");
    const port = String(Number(match[2]));
    return {host, port, url: "http://" + host + ":" + port};
}

function chooseEndpoint() {
    const route = command("/sbin/route", ["-n", "get", "default"]);
    const match = /^\s*gateway:\s*(\d+\.\d+\.\d+\.\d+)\s*$/m.exec(route.output);
    const gateway = match ? match[1] : "";
    let value = gateway + ":7894";
    let prompt = gateway
        ? "确认 OpenClash 的局域网地址和端口，也可以只输入端口以使用当前网关。"
        : "请输入 OpenClash 的局域网 IPv4 地址和端口，默认端口为 7894。";
    while (true) {
        value = ui.displayDialog(prompt, {
            withTitle: launcherName, defaultAnswer: value,
            buttons: ["取消", "选择应用"], cancelButton: "取消", defaultButton: "选择应用"
        }).textReturned;
        try {
            const proxy = parseEndpoint(value, gateway);
            if (command("/usr/bin/nc", ["-4", "-z", "-G", "3", "-w", "3", proxy.host, proxy.port]).status === 0) {
                return proxy;
            }
            prompt = "无法连接 " + proxy.url + "。请核对路由器地址、监听端口和当前网络后重试。";
        } catch (error) {
            prompt = error.message;
        }
    }
}

function usesChromium(bundle) {
    const directory = ObjC.unwrap(bundle.privateFrameworksPath);
    if (!directory) return false;
    const entries = ObjC.deepUnwrap($.NSFileManager.defaultManager.contentsOfDirectoryAtPathError(directory, null)) || [];
    return entries.some(name => name === "Electron Framework.framework" ||
        (name.endsWith(" Framework.framework") && $.NSFileManager.defaultManager.fileExistsAtPath(
            directory + "/" + name + "/Helpers/chrome_crashpad_handler")));
}

function launchArguments(path, proxy, chromium) {
    const args = ["-n", "-a", path];
    for (const key of ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"]) {
        args.push("--env", key + "=" + proxy, "--env", key.toLowerCase() + "=" + proxy);
    }
    const local = "localhost,127.0.0.1,::1";
    args.push("--env", "NO_PROXY=" + local, "--env", "no_proxy=" + local, "--env", "NODE_USE_ENV_PROXY=1");
    if (chromium) args.push("--args", "--proxy-server=" + proxy, "--disable-quic");
    return args;
}

function run() {
    try {
        const proxy = chooseEndpoint();
        const path = ui.chooseFile({
            withPrompt: "选择经 " + proxy.url + " 启动的应用",
            ofType: ["com.apple.application-bundle"], defaultLocation: Path("/Applications")
        }).toString().replace(/\/$/, "");
        const bundle = $.NSBundle.bundleWithPath(path);
        const id = ObjC.unwrap(bundle.bundleIdentifier);
        if (!id || !ObjC.unwrap(bundle.executablePath)) throw new Error("请选择有可执行文件的 macOS 应用。");
        if (id === "io.github.1024daniel.openclash-app-proxy") throw new Error("请选择要使用代理的目标应用。");
        const name = path.split("/").pop();
        const chromium = usesChromium(bundle);
        if (!chromium) {
            ui.displayDialog(name + " 需要支持 HTTP_PROXY / HTTPS_PROXY 才能使用此代理。", {
                withTitle: launcherName, buttons: ["取消", "继续启动"], defaultButton: "继续启动", cancelButton: "取消"
            });
        }
        while ($.NSRunningApplication.runningApplicationsWithBundleIdentifier(id).count > 0) {
            ui.displayDialog(name + " 已在运行。请切换到该应用，按 ⌘Q 完全退出，然后继续。", {
                withTitle: launcherName, buttons: ["取消", "已退出，继续"], defaultButton: "已退出，继续", cancelButton: "取消"
            });
        }
        const result = command("/usr/bin/open", launchArguments(path, proxy.url, chromium));
        if (result.status !== 0) throw new Error(result.output || "macOS 未能启动 " + name);
    } catch (error) {
        if (error.errorNumber !== -128) {
            ui.displayAlert(launcherName, {message: error.message, as: "warning"});
        }
    }
    return [];
}
