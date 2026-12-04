#!/usr/bin/env python3
"""Build and verify Editroom x64 packages from a native MSYS2 UCRT64 build."""

import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory
from time import monotonic, sleep

HERE = Path(__file__).resolve().parent
MLT_MODULES = ("avformat", "core", "gdk", "normalize", "qt6", "resample", "rubberband", "xml")
QT_PLUGINS = ("platforms/qwindows.dll", "platforms/qoffscreen.dll", "multimedia/ffmpegmediaplugin.dll")
PROGRAMS = ("python.exe", "melt.exe", "ffmpeg.exe", "ffprobe.exe")


def copy(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)


def collect_dlls(prefix, bundle, system):
    objdump = prefix / "bin" / "objdump.exe"
    available = {dll.name.lower(): dll for dll in (prefix / "bin").iterdir()
                 if dll.suffix.lower() == ".dll" and dll.is_file()}
    binaries = [path for path in bundle.rglob("*") if path.suffix.lower() in (".dll", ".exe", ".pyd")]
    added = set()
    for binary in binaries:
        imports = subprocess.check_output([str(objdump), "-p", str(binary)], text=True,
                                          encoding="utf-8", errors="replace")
        for dependency in re.findall(r"^\s*DLL Name:\s*(\S+)\s*$", imports, re.MULTILINE):
            name = dependency.lower()
            if name in added or name.startswith(("api-ms-win-", "ext-ms-win-")):
                continue
            if name in available:
                source = available[name]
                target = bundle / "bin" / source.name
                copy(source, target)
                binaries.append(target)
                added.add(name)
            elif not (system / dependency).is_file():
                raise ValueError(f"{binary.name} imports {dependency}, which is missing from UCRT64 and Windows")


def assemble(prefix, desktop, bundle):
    bin_dir = bundle / "bin"
    copy(desktop, bin_dir / "Editroom.exe")
    copy(HERE / "room_probe.py", bin_dir / "room_probe.py")
    copy(HERE / "editroom_mcp.py", bin_dir / "editroom_mcp.py")
    copy(HERE.parents[1] / "LICENSE", bundle / "LICENSE.txt")
    for name in PROGRAMS:
        copy(prefix / "bin" / name, bin_dir / name)
    # MSYS2's SDL2 compatibility library loads SDL3 at runtime instead of importing it.
    copy(prefix / "bin" / "SDL3.dll", bin_dir / "SDL3.dll")

    stdlib = Path(sysconfig.get_path("stdlib")).resolve()
    if not stdlib.is_relative_to(prefix):
        raise ValueError("Run the packager with the UCRT64 Python from the supplied prefix")
    shutil.copytree(stdlib, bundle / stdlib.relative_to(prefix),
                    ignore=shutil.ignore_patterns("__pycache__", "site-packages", "test", "idlelib", "tkinter"))
    for name in MLT_MODULES:
        filename = f"libmlt{name}.dll"
        copy(prefix / "lib" / "mlt" / filename, bundle / "lib" / "mlt" / filename)
    shutil.copytree(prefix / "share" / "mlt", bundle / "share" / "mlt")
    fonts = prefix / "etc" / "fonts"
    if fonts.is_dir():
        shutil.copytree(fonts, bundle / "etc" / "fonts")
    for name in QT_PLUGINS:
        copy(prefix / "share" / "qt6" / "plugins" / name, bin_dir / "plugins" / name)
    (bin_dir / "qt.conf").write_text("[Paths]\nPrefix=.\nPlugins=plugins\n", encoding="ascii")
    collect_dlls(prefix, bundle, Path(os.environ["SystemRoot"]) / "System32")

    # Include the licenses shipped by the MSYS2 runtime packages.
    shutil.copytree(prefix / "share" / "licenses", bundle / "licenses")
    (bundle / "README.txt").write_text(
        "Editroom for Windows x64\n\nOpen bin\\Editroom.exe and keep the bundled folders together.\n",
        encoding="utf-8",
    )


def verify(bundle, directory, *, preview=False):
    bin_dir = bundle / "bin"
    environment = {key: value for key, value in os.environ.items()
                   if not key.upper().startswith(("PYTHON", "QT_", "MLT_", "MSYS", "GDK_PIXBUF_", "FONTCONFIG_"))}
    system = Path(os.environ["SystemRoot"]) / "System32"
    environment["PATH"] = os.pathsep.join(map(str, (bin_dir, system)))
    environment["QT_QPA_PLATFORM"] = "offscreen"
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    subprocess.run([str(bin_dir / "python.exe"), "-I", "-B", str(bin_dir / "editroom_mcp.py"), "--help"],
                   cwd=directory, env=environment, stdout=subprocess.DEVNULL, check=True, timeout=30)
    test_scripts = directory / "test scripts"
    copy(HERE / "smoke_test.py", test_scripts / "smoke_test.py")
    copy(bin_dir / "room_probe.py", test_scripts / "room_probe.py")
    print("Checking the packaged MLT executable", flush=True)
    subprocess.run([str(bin_dir / "melt.exe"), "--version"], cwd=directory, env=environment, stdin=subprocess.DEVNULL,
                   check=True, timeout=20)
    subprocess.run([str(bin_dir / "python.exe"), "-s", "-B", str(test_scripts / "smoke_test.py"),
                    str(directory / "media tests"),
                    "--melt", str(bin_dir / "melt.exe"), "--ffmpeg", str(bin_dir / "ffmpeg.exe"),
                    "--ffprobe", str(bin_dir / "ffprobe.exe"), *(["--preview-package"] if preview else [])],
                   cwd=directory, env=environment, check=True, timeout=120 if preview else 900)
    subprocess.run([str(bin_dir / "python.exe"), "-I", "-B", str(bin_dir / "room_probe.py"),
                    str(directory / "media tests" / "basic.room")], cwd=directory, env=environment,
                   stdout=subprocess.DEVNULL, check=True, timeout=30)
    subprocess.run([str(bin_dir / "Editroom.exe"), "--check-preview",
                    str(directory / "media tests" / "basic.room")],
                   cwd=directory, env=dict(environment, QT_QPA_PLATFORM="windows"), check=True, timeout=45)
    print("PASS: packaged desktop opened an Editroom project and displayed a preview frame", flush=True)


def build_installer(compiler, bundle, output):
    files = sorted(bundle.rglob("*"), reverse=True)
    manifest = bundle / "uninstall-files.nsh"
    commands = manifest.open("x", encoding="utf-8-sig", newline="\n")
    try:
        with commands:
            for path in files:
                relative = "\\".join(path.relative_to(bundle).parts).replace("$", "$$")
                if path.is_dir():
                    commands.write(f'RMDir "$INSTDIR\\{relative}"\n')
                elif relative != r"bin\Editroom.exe":
                    commands.write(f'Delete "$INSTDIR\\{relative}"\n')
        print("Compiling the Windows setup executable", flush=True)
        installer_path = str(output).replace("/", "\\") if sys.platform == "win32" else str(output)
        subprocess.run([str(compiler), "-V2", "-WX", "-NOCD", f"-DINSTALLER_OUT={installer_path}",
                        str(HERE / "windows_installer.nsi")], cwd=bundle, check=True, timeout=300)
    finally:
        manifest.unlink()


def verify_installation(installer, working):
    installed = Path(os.environ["LOCALAPPDATA"]) / "Programs" / "Editroom"
    shortcut = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Editroom.lnk"
    if installed.exists() or shortcut.exists():
        raise ValueError("Installer verification requires a Windows user without an existing Editroom installation")
    working.mkdir()
    print("Installing and reinstalling Editroom for the runner user", flush=True)
    subprocess.run([str(installer), "/S"], check=True, timeout=120)
    user_file = installed / "preserved project.room"
    user_file.write_text("User file", encoding="utf-8")
    subprocess.run([str(installer), "/S"], check=True, timeout=120)
    if not shortcut.is_file() or user_file.read_text(encoding="utf-8") != "User file":
        raise ValueError("The installer missed the Start menu shortcut or changed a user file during reinstall")
    verify(installed, working, preview=True)
    uninstaller = installed / "Uninstall.exe"
    subprocess.run([str(uninstaller), "/S"], check=True, timeout=120)
    deadline = monotonic() + 60
    while (uninstaller.exists() or shortcut.exists()) and monotonic() < deadline:
        sleep(0.1)
    if {path.name for path in installed.iterdir()} != {user_file.name} or shortcut.exists():
        raise ValueError("Uninstall left program files or removed a user file")
    user_file.unlink()
    installed.rmdir()
    print("PASS: Windows setup, reinstall, installed desktop and uninstall", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", required=True, type=Path, help="Native path of the UCRT64 prefix")
    parser.add_argument("--desktop", required=True, type=Path, help="Built editroom-desktop.exe")
    parser.add_argument("--output", required=True, type=Path, help="Destination ZIP")
    parser.add_argument("--preview", action="store_true", help="Build a test ZIP gated on SDR editing and preview")
    parser.add_argument("--installer", type=Path, help="Also build an NSIS setup executable")
    parser.add_argument("--check-install", action="store_true", help="Install, launch and uninstall on a clean runner")
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("Run the packager on native Windows from a UCRT64 shell")
    output = args.output.resolve()
    if output.suffix.lower() != ".zip" or output.exists():
        parser.error("Choose a new .zip output")
    installer = args.installer.resolve() if args.installer else None
    if installer and (installer.suffix.lower() != ".exe" or installer.exists() or args.preview):
        parser.error("Choose a new .exe destination and use the full package for an installer")
    if args.check_install and not installer:
        parser.error("--check-install requires --installer")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="editroom-win-", dir=output.parent) as temporary:
        working = Path(temporary)
        bundle = working / "Editroom Windows"
        assemble(args.prefix.resolve(), args.desktop.resolve(), bundle)
        if args.preview:
            with (bundle / "README.txt").open("a", encoding="utf-8") as readme:
                readme.write("\nTest build for SDR editing and export. HDR export is under validation.\n")
        installer_error = None
        if installer:
            setup = working / "Editroom-Setup.exe"
            try:
                build_installer(args.prefix.resolve() / "bin" / "makensis.exe", bundle, setup)
                if args.check_install:
                    verify_installation(setup, working / "installed media tests")
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                installer_error = error
                print(f"Windows setup failed: {error}", file=sys.stderr, flush=True)
        verify(bundle, working, preview=args.preview)
        archive = Path(shutil.make_archive(str(working / "package"), "zip", working, bundle.name))
        archive.rename(output)
        if installer_error is not None:
            raise installer_error
        if installer:
            installer.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(setup, installer)
    print(output)
    if installer:
        print(installer)


if __name__ == "__main__":
    main()
