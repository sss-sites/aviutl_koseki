#!/usr/bin/env python3
"""Build koseki.exe and the Windows setup file.

End users only run koseki_setup.exe.  This script is for maintainers:
it downloads the pinned Python/Pillow/miniz components, builds the
single-file koseki.exe launcher with an embedded runtime, and then
compiles installer/koseki_setup.nsi with NSIS.

Requirements: Python 3.9+, zig (or the ziglang pip package), 7-Zip,
and NSIS (makensis).
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import struct
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
INSTALLER_DIR = APP_DIR / "installer"

DEPENDENCIES = {
    "python.3.12.8.nupkg": (
        "https://api.nuget.org/v3-flatcontainer/python/3.12.8/"
        "python.3.12.8.nupkg",
        "406856be971d957e0bee7a5cefe20a5ec78d70a495e9e33cd0e53d31faec049d",
    ),
    "python-3.12.8-amd64.exe": (
        "https://www.python.org/ftp/python/3.12.8/"
        "python-3.12.8-amd64.exe",
        "71bd44e6b0e91c17558963557e4cdb80b483de9b0a0a9717f06cf896f95ab598",
    ),
    "pillow-11.0.0-cp312-cp312-win_amd64.whl": (
        "https://files.pythonhosted.org/packages/57/97/"
        "73f756c338c1d86bb802ee88c3cab015ad7ce4b838f8a24f16b676b1ac7c/"
        "pillow-11.0.0-cp312-cp312-win_amd64.whl",
        "8ec4a89295cd6cd4d1058a5e6aec6bf51e0eaaf9714774e1bfac7cfc9051db47",
    ),
    "miniz-3.0.2.zip": (
        "https://github.com/richgel999/miniz/releases/download/3.0.2/"
        "miniz-3.0.2.zip",
        "ada38db0b703a56d3dd6d57bf84a9c5d664921d870d8fea4db153979fb5332c5",
    ),
}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_dependencies(cache_dir: Path) -> dict[str, Path]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    result = {}
    for filename, (url, expected) in DEPENDENCIES.items():
        path = cache_dir / filename
        if not path.is_file() or sha256(path) != expected:
            print(f"download {filename}")
            request = urllib.request.Request(
                url, headers={"User-Agent": "AviutlKoseki build"})
            tmp = path.with_suffix(path.suffix + ".tmp")
            with urllib.request.urlopen(request) as response, \
                    tmp.open("wb") as out:
                shutil.copyfileobj(response, out)
            if sha256(tmp) != expected:
                tmp.unlink(missing_ok=True)
                raise RuntimeError(f"SHA256 mismatch: {filename}")
            tmp.replace(path)
        result[filename] = path
    return result


def safe_extract_zip(archive: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            target = (dest / info.filename).resolve()
            if dest.resolve() not in target.parents and \
                    target != dest.resolve():
                raise RuntimeError(f"unsafe zip entry: {info.filename}")
            zf.extract(info, dest)


def find_tool(env_name: str, candidates: list[str]) -> str | None:
    env_value = os.environ.get(env_name)
    if env_value:
        return env_value
    for candidate in candidates:
        found = shutil.which(candidate)
        if found:
            return found
    return None


def run(command: list[str]) -> None:
    print("+", " ".join(command))
    subprocess.run(command, check=True)


def extract_with_7z(seven_zip: str, archive: Path, dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    run([seven_zip, "x", "-y", f"-o{dest}", str(archive)])


def extract_tcltk_files(python_installer: Path, work_dir: Path,
                        seven_zip: str) -> Path:
    data = python_installer.read_bytes()
    candidates = []
    start = 0
    while True:
        offset = data.find(b"MSCF", start)
        if offset < 0:
            break
        if offset + 36 <= len(data):
            cabinet_size = struct.unpack_from("<I", data, offset + 8)[0]
            file_count = struct.unpack_from("<H", data, offset + 28)[0]
            if file_count > 1 and offset + cabinet_size <= len(data):
                candidates.append((cabinet_size, offset))
        start = offset + 1
    if not candidates:
        raise RuntimeError("attached container not found in Python installer")
    cabinet_size, offset = max(candidates)
    attached = work_dir / "python-attached.cab"
    attached.write_bytes(data[offset:offset + cabinet_size])

    msis_dir = work_dir / "python-msis"
    extract_with_7z(seven_zip, attached, msis_dir)
    tcltk_msi = None
    for path in sorted(msis_dir.rglob("*")):
        if not path.is_file():
            continue
        if b"Tcl/Tk Support" in path.read_bytes():
            tcltk_msi = path
            break
    if tcltk_msi is None:
        raise RuntimeError("Tcl/Tk MSI not found in Python installer")

    msi_dir = work_dir / "tcltk-msi"
    extract_with_7z(seven_zip, tcltk_msi, msi_dir)
    embedded_cabs = []
    for path in msi_dir.rglob("*"):
        if path.is_file() and path.stat().st_size > 4:
            with path.open("rb") as f:
                if f.read(4) == b"MSCF":
                    embedded_cabs.append(path)
    if not embedded_cabs:
        raise RuntimeError("embedded CAB not found in Tcl/Tk MSI")
    embedded_cab = max(embedded_cabs, key=lambda p: p.stat().st_size)
    files_dir = work_dir / "tcltk-files"
    extract_with_7z(seven_zip, embedded_cab, files_dir)
    return files_dir


def tcltk_destination(name: str) -> Path | None:
    if name == "_tkinter.pyd":
        return Path("DLLs/_tkinter.pyd")
    if name in {"tcl86t.dll", "tk86t.dll", "zlib1.dll"}:
        return Path("DLLs") / name
    if name.startswith("Lib_tkinter_"):
        return Path("Lib/tkinter") / name[len("Lib_tkinter_"):]
    prefixes = (
        ("tcl_dde1.4_", Path("tcl/dde1.4")),
        ("tcl_reg1.3_", Path("tcl/reg1.3")),
        ("tcl_tcl8.6_encoding_", Path("tcl/tcl8.6/encoding")),
        ("tcl_tcl8.6_msgs_", Path("tcl/tcl8.6/msgs")),
        ("tcl_tcl8.6_http1.0_", Path("tcl/tcl8.6/http1.0")),
        ("tcl_tcl8.6_opt0.4_", Path("tcl/tcl8.6/opt0.4")),
        ("tcl_tk8.6_images_", Path("tcl/tk8.6/images")),
        ("tcl_tk8.6_msgs_", Path("tcl/tk8.6/msgs")),
        ("tcl_tk8.6_ttk_", Path("tcl/tk8.6/ttk")),
        ("tcl_tcl8.6_", Path("tcl/tcl8.6")),
        ("tcl_tk8.6_", Path("tcl/tk8.6")),
    )
    if name.startswith("tcl_tk8.6_demos_"):
        return None
    if name.startswith("tcl_tcl8.6_tzdata_"):
        return None
    for prefix, dest in prefixes:
        if name.startswith(prefix):
            return dest / name[len(prefix):]
    return None


def build_runtime(deps: dict[str, Path], work_dir: Path,
                  seven_zip: str) -> Path:
    runtime = work_dir / "runtime"
    if runtime.exists():
        shutil.rmtree(runtime)
    runtime.mkdir(parents=True)

    skip_prefixes = (
        "tools/include/",
        "tools/libs/",
        "tools/Lib/site-packages/pip/",
        "tools/Lib/test/",
        "tools/Lib/idlelib/",
        "tools/Lib/lib2to3/",
        "tools/Lib/ensurepip/",
        "tools/Lib/venv/",
        "tools/Lib/turtledemo/",
        "tools/Lib/pydoc_data/",
    )
    with zipfile.ZipFile(deps["python.3.12.8.nupkg"]) as zf:
        for info in zf.infolist():
            name = info.filename
            if not name.startswith("tools/") or info.is_dir():
                continue
            if name.startswith(skip_prefixes):
                continue
            if "__pycache__/" in name or name.endswith(".pyc"):
                continue
            if name == "tools/DLLs/python.cat":
                continue
            dest = runtime / name[len("tools/"):]
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(zf.read(info))

    site_packages = runtime / "Lib/site-packages"
    site_packages.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(
            deps["pillow-11.0.0-cp312-cp312-win_amd64.whl"]) as zf:
        for info in zf.infolist():
            if info.is_dir() or info.filename.startswith("PIL/tests/"):
                continue
            dest = site_packages / info.filename
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(zf.read(info))

    tcltk_files = extract_tcltk_files(
        deps["python-3.12.8-amd64.exe"], work_dir, seven_zip)
    for path in sorted(tcltk_files.iterdir()):
        if not path.is_file():
            continue
        dest_rel = tcltk_destination(path.name)
        if dest_rel is None:
            continue
        dest = runtime / dest_rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)

    shutil.copy2(APP_DIR / "aviutl_koseki.py",
                 runtime / "aviutl_koseki.py")
    shutil.copy2(APP_DIR / "koseki_web.py",
                 runtime / "koseki_web.py")
    ui_dir = runtime / "ui"
    ui_dir.mkdir(exist_ok=True)
    shutil.copy2(APP_DIR / "ui/index.html", ui_dir / "index.html")
    logo = INSTALLER_DIR / "assets/koseki_logo.png"
    if logo.is_file():
        shutil.copy2(logo, runtime / "koseki_logo.png")
    licenses = runtime / "licenses"
    licenses.mkdir(exist_ok=True)
    miniz_dir = work_dir / "miniz"
    if miniz_dir.exists():
        shutil.rmtree(miniz_dir)
    safe_extract_zip(deps["miniz-3.0.2.zip"], miniz_dir)
    shutil.copy2(miniz_dir / "LICENSE", licenses / "miniz-LICENSE.txt")
    return runtime


def create_payload(runtime: Path, payload_path: Path) -> None:
    with zipfile.ZipFile(payload_path, "w", compression=zipfile.ZIP_DEFLATED,
                         compresslevel=9) as zf:
        for path in sorted(runtime.rglob("*")):
            if not path.is_file():
                continue
            info = zipfile.ZipInfo(
                path.relative_to(runtime).as_posix(),
                date_time=(2024, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, path.read_bytes(), compresslevel=9)


def zig_command() -> list[str]:
    zig = find_tool("ZIG", ["zig"])
    if zig:
        return [zig]
    return [sys.executable, "-m", "ziglang"]


def build_measure(dist_dir: Path) -> Path:
    """編集時間記録プラグイン measure.auf（32bit）をビルドする。"""
    dist_dir.mkdir(parents=True, exist_ok=True)
    measure_auf = dist_dir / "measure.auf"
    run(zig_command() + [
        "cc",
        "-target", "x86-windows-gnu",
        "-O2",
        "-s",
        "-shared",
        "-Wl,--subsystem,windows",
        str(APP_DIR / "measure_plugin/measure.c"),
        "-o", str(measure_auf),
        "-lkernel32",
    ])
    return measure_auf


def build_measure2(dist_dir: Path) -> Path:
    """編集時間記録プラグイン measure.aux2（AviUtl2用・64bit）をビルドする。"""
    dist_dir.mkdir(parents=True, exist_ok=True)
    measure_aux2 = dist_dir / "measure.aux2"
    run(zig_command() + [
        "cc",
        "-target", "x86_64-windows-gnu",
        "-O2",
        "-s",
        "-shared",
        "-Wl,--subsystem,windows",
        str(APP_DIR / "measure_plugin/measure2.c"),
        "-o", str(measure_aux2),
        "-lkernel32",
    ])
    return measure_aux2


def build_koseki_exe(deps: dict[str, Path], work_dir: Path, dist_dir: Path,
                     seven_zip: str) -> Path:
    runtime = build_runtime(deps, work_dir, seven_zip)
    payload = work_dir / "runtime.zip"
    create_payload(runtime, payload)

    zig_command_list = zig_command()
    miniz_dir = work_dir / "miniz"
    dist_dir.mkdir(parents=True, exist_ok=True)
    koseki_exe = dist_dir / "koseki.exe"
    resource_args = []
    icon = INSTALLER_DIR / "assets/koseki.ico"
    if icon.is_file():
        rc_path = work_dir / "koseki.rc"
        res_path = work_dir / "koseki.res"
        icon_path = str(icon.resolve()).replace("\\", "\\\\")
        rc_path.write_text(f'1 ICON "{icon_path}"\n', encoding="utf-8")
        windres = find_tool(
            "WINDRES", ["x86_64-w64-mingw32-windres", "windres"])
        if windres:
            run([windres, str(rc_path), "-O", "coff", "-o", str(res_path)])
        else:
            run(zig_command_list + ["rc", "/fo", str(res_path), str(rc_path)])
        resource_args = [str(res_path)]
    run(zig_command_list + [
        "cc",
        "-target", "x86_64-windows-gnu",
        "-O2",
        "-s",
        "-Wl,--subsystem,windows",
        "-DUNICODE",
        "-D_UNICODE",
        "-DMINIZ_NO_ARCHIVE_WRITING_APIS",
        "-DMINIZ_NO_ZLIB_COMPATIBLE_NAMES",
        f"-I{miniz_dir}",
        str(INSTALLER_DIR / "launcher/koseki_launcher.c"),
        str(miniz_dir / "miniz.c"),
    ] + resource_args + [
        "-o", str(koseki_exe),
        "-lshell32", "-lole32", "-luser32", "-lkernel32",
    ])
    with koseki_exe.open("ab") as out, payload.open("rb") as inp:
        shutil.copyfileobj(inp, out)
    return koseki_exe


def build_setup(koseki_exe: Path, measure_auf: Path,
                measure_aux2: Path,
                dist_dir: Path) -> Path:
    makensis = find_tool("MAKENSIS", ["makensis"])
    if not makensis:
        raise RuntimeError("makensis not found; install NSIS")
    setup_exe = dist_dir / "koseki_setup.exe"
    prefix = "-" if os.name == "posix" else "/"
    icon = INSTALLER_DIR / "assets/koseki.ico"
    license_txt = INSTALLER_DIR / "assets/license.txt"
    run([
        makensis,
        f"{prefix}DPAYLOAD_EXE={koseki_exe.resolve()}",
        f"{prefix}DMEASURE_AUF={measure_auf.resolve()}",
        f"{prefix}DMEASURE_AUX2={measure_aux2.resolve()}",
        f"{prefix}DOUTPUT_SETUP={setup_exe.resolve()}",
        f"{prefix}DICON_PATH={icon.resolve()}",
        f"{prefix}DLICENSE_PATH={license_txt.resolve()}",
        str(INSTALLER_DIR / "koseki_setup.nsi"),
    ])
    return setup_exe


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache-dir", type=Path,
                        default=APP_DIR / "build/cache")
    parser.add_argument("--work-dir", type=Path,
                        default=APP_DIR / "build/work")
    parser.add_argument("--dist-dir", type=Path, default=APP_DIR / "dist")
    parser.add_argument("--skip-setup", action="store_true")
    args = parser.parse_args()

    seven_zip = find_tool("SEVEN_ZIP", ["7z", "7zz", "7za"])
    if not seven_zip:
        raise RuntimeError("7-Zip not found")
    args.work_dir.mkdir(parents=True, exist_ok=True)
    deps = download_dependencies(args.cache_dir)
    koseki_exe = build_koseki_exe(
        deps, args.work_dir, args.dist_dir, seven_zip)
    print(f"koseki.exe: {koseki_exe} ({koseki_exe.stat().st_size} bytes)")
    print(f"sha256: {sha256(koseki_exe)}")
    measure_auf = build_measure(args.dist_dir)
    print(f"measure.auf: {measure_auf} ({measure_auf.stat().st_size} bytes)")
    print(f"sha256: {sha256(measure_auf)}")
    measure_aux2 = build_measure2(args.dist_dir)
    print(f"measure.aux2: {measure_aux2} "
          f"({measure_aux2.stat().st_size} bytes)")
    print(f"sha256: {sha256(measure_aux2)}")
    if not args.skip_setup:
        setup_exe = build_setup(koseki_exe, measure_auf, measure_aux2,
                                args.dist_dir)
        print(f"koseki_setup.exe: {setup_exe} "
              f"({setup_exe.stat().st_size} bytes)")
        print(f"sha256: {sha256(setup_exe)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
