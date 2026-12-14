"""Build the proxy launcher using the current Mac's Automator application stub."""

import argparse
import plistlib
import shutil
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4


NAME = "OpenClash 代理启动器"
STUB = Path("/System/Library/CoreServices/Automator Application Stub.app")
ACTION = Path("/System/Library/Automator/Run JavaScript.action")
SOURCE = Path(__file__).with_name("openclash-app-proxy.js")


def build(directory):
    destination = directory / f"{NAME}.app"
    if destination.exists():
        raise SystemExit(f"应用已存在，请另选输出目录或先移走旧版：{destination}")
    action_info = plistlib.loads((ACTION / "Contents/Info.plist").read_bytes())
    source = SOURCE.read_text(encoding="utf-8")
    action = {
        "ActionBundlePath": str(ACTION),
        "ActionName": "Run JavaScript",
        "ActionParameters": {"source": source},
        "AMAccepts": action_info["AMAccepts"],
        "AMProvides": action_info["AMProvides"],
        "AMActionVersion": action_info["CFBundleVersion"],
        "AMParameterProperties": {"source": {}},
        "BundleIdentifier": action_info["CFBundleIdentifier"],
        "Class Name": action_info["NSPrincipalClass"],
        "InputUUID": str(uuid4()), "OutputUUID": str(uuid4()), "UUID": str(uuid4()),
        "isViewVisible": True,
    }
    workflow = {
        "AMDocumentVersion": "2",
        "actions": [{"action": action, "isViewVisible": True}],
        "connectors": {},
        "workflowMetaData": {"workflowTypeIdentifier": "com.apple.Automator.application"},
    }
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as temp:
        app = Path(temp) / destination.name
        contents = app / "Contents"
        template = STUB / "Contents"
        (contents / "MacOS").mkdir(parents=True)
        (contents / "Resources").mkdir()
        info = plistlib.loads((template / "Info.plist").read_bytes())
        executable = Path("MacOS") / info["CFBundleExecutable"]
        shutil.copyfile(template / executable, contents / executable)
        (contents / executable).chmod(0o755)
        icon = Path("Resources") / "ApplicationStub.icns"
        shutil.copyfile(template / icon, contents / icon)
        info.pop("CFBundleIconName", None)
        info_path = contents / "Info.plist"
        info.update(CFBundleIdentifier="io.github.1024daniel.openclash-app-proxy",
                    CFBundleName=NAME, CFBundleDisplayName=NAME)
        info_path.write_bytes(plistlib.dumps(info))
        document = contents / "document.wflow"
        document.write_bytes(plistlib.dumps(workflow))
        subprocess.run(["/usr/bin/codesign", "--sign", "-", str(document)], check=True)
        subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", str(app)], check=True)
        subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)], check=True)
        app.rename(destination)
    print(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="directory for the generated .app")
    build(parser.parse_args().directory.expanduser().resolve())
