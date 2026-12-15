import base64
import json
import mimetypes
import os
import re
import shutil
import sys
import tempfile
import threading
import traceback
import uuid
import zipfile
from pathlib import Path

import webview

print("PY1: main.py loaded")

# 资源目录：打包成 exe 后为 PyInstaller 的解压目录（_MEIPASS），APK 中为内置资源目录
BASE_DIR = Path(__file__).resolve().parent
# 程序目录：桌面端为 exe 所在目录
APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else BASE_DIR
IS_ANDROID = hasattr(sys, "getandroidapilevel") or "ANDROID_ARGUMENT" in os.environ


def _android_data_dir():
    """Android 应用私有外部目录（无需存储权限）"""
    try:
        from jnius import autoclass
        activity = autoclass("org.kivy.android.PythonActivity").mActivity
        ext = activity.getExternalFilesDir(None)
        if ext is not None:
            return Path(ext.getAbsolutePath())
    except Exception:
        pass
    private = os.environ.get("ANDROID_PRIVATE")
    if private:
        parts = Path(private).parts
        if len(parts) >= 2 and parts[-1] == "files":
            return Path("/storage/emulated/0/Android/data") / parts[-2] / "files"
        return Path(private)
    return None


# 数据目录：配置、项目、缓存等可变数据统一写在这里（桌面端与程序目录一致）
DATA_DIR = (_android_data_dir() if IS_ANDROID else None) or APP_DIR
TEMPLATE_ZIP = BASE_DIR / "package.zip"
PROJECT_FILE = "project.json"
CONFIG_FILE = DATA_DIR / "config.json"
PROJECTS_ROOT = DATA_DIR / "projects"     # 移动端项目根目录
CACHE_DIR = DATA_DIR / "cache"            # 移动端默认临时目录
DEFAULT_TMP = CACHE_DIR if IS_ANDROID else Path(tempfile.gettempdir())
INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
ANDROID_MEDIA_ROOT = Path("/storage/emulated/0/Android/media")
ANDROID_DATA_ROOT = Path("/storage/emulated/0/Android/data")
ANDROID_SCAN_SKIP = (
    "cache", "code_cache", "no_backup", "lib", "databases",
    "shared_prefs", "app_webview", "app_textures", "thumbnails",
)
ANDROID_REQ_IMAGE = 0x5A31
ANDROID_REQ_ZIP = 0x5A32


# def print(msg):
#     """Android 启动轨迹写入数据目录，便于定位白屏卡在哪一步"""
#     if not IS_ANDROID:
#         return
#     try:
#         with (DATA_DIR / "startupprint.log").open("a", encoding="utf-8") as fh:
#             fh.write(msg + "\n")
#     except OSError:
#         pass


# ---------- Shizuku：借 shell 身份写入 Android/media ----------
# 注意：这里的初始化全部是懒加载，不参与 Api 的构造过程

SHIZUKU_REQ_CODE = 0x5A40
_shizuku_probe_failed = False


def _shizuku_endpoint():
    """Shizuku API 入口；不可用返回 None。
    返回 (jklass, call_static)；不可用返回 (None, None)
    """
    global _shizuku_probe_failed
    print("Shizuku: start INSTANCE")

    try:
        from jnius import autoclass

        # 1. 获取 Activity & ClassLoader
        PythonActivity = autoclass('org.kivy.android.PythonActivity')
        act = PythonActivity.mActivity
        if act is None:
            raise RuntimeError("PythonActivity.mActivity is None")
        Shizuku = autoclass(
            'rikka.shizuku.Shizuku',
        )
        print("Shizuku: loaded Class via activity loader:", Shizuku)

        # 3. 探测一次，确保 API 真的可用
        perm = Shizuku.checkSelfPermission()
        print("Shizuku: checkSelfPermission =", perm)

        # 4. 构造 call_static 包装器（保持原接口）
        def call_static(name, *args):
            """调用 Shizuku 的 static 方法"""
            if not hasattr(Shizuku, name):
                raise AttributeError(f"No static method {name} on Shizuku")

            fn = getattr(Shizuku, name)
            return fn(*args)

        return Shizuku, call_static
    except Exception as e:
        print("Shizuku: failed")
        print("Shizuku exception:", repr(e))
        _shizuku_probe_failed = True
        return None, None

def _shizuku_state():
    """Shizuku 状态：granted / denied / unavailable"""
    _, call = _shizuku_endpoint()
    if call is None:
        return "unavailable"
    try:
        perm = call('checkSelfPermission')
        return "granted" if int(perm) == 0 else "denied"
    except Exception as e:
        print("Shizuku state check failed:", e)
        return "unavailable"

def _shizuku_provider_declared():
    """检查清单里是否声明了 ShizukuProvider（未声明时 Shizuku 永远连不上）"""
    try:
        from jnius import autoclass
        act = autoclass("org.kivy.android.PythonActivity").mActivity
        auth = act.getPackageName() + ".shizuku"
        info = act.getPackageManager().resolveContentProvider(auth, 0)
        declared = info is not None
        print("ShizukuProvider declared:", declared, "authority:", auth)
        return declared
    except Exception as e:
        print("ShizukuProvider check failed:", repr(e))
        return False


def _shell_quote(text):
    return "'" + str(text).replace("'", "'\\''") + "'"


def _java_string_array(values):
    """构造 Java String[]（pyjnius 没有 jarray，走反射数组）"""
    from jnius import autoclass
    array_class = autoclass("java.lang.reflect.Array")
    string_class = autoclass("java.lang.String")
    array = array_class.newInstance(string_class, len(values))
    for index, value in enumerate(values):
        array_class.set(array, index, value)
    return array


def _shizuku_new_process(command):
    from jnius import autoclass, cast

    Shizuku = autoclass("rikka.shizuku.Shizuku")
    Array = autoclass("java.lang.reflect.Array")
    Class = autoclass("java.lang.Class")
    Object = autoclass("java.lang.Object")
    String = autoclass("java.lang.String")
    StringArray = autoclass("[Ljava.lang.String;")

    cmd = _java_string_array(["sh", "-c", command])

    # 1. 找 private static newProcess(String[], String[], String)
    param_types = Array.newInstance(Class, 3)
    Array.set(param_types, 0, StringArray)
    Array.set(param_types, 1, StringArray)
    Array.set(param_types, 2, Class.forName("java.lang.String"))

    try:
        method = Shizuku.getDeclaredMethod("newProcess", param_types)
        method.setAccessible(True)

        args = Array.newInstance(Object, 3)
        Array.set(args, 0, cmd)
        Array.set(args, 1, None)
        Array.set(args, 2, String("/"))

        proc = method.invoke(None, args)
        return cast("rikka.shizuku.ShizukuRemoteProcess", proc)
    except Exception:
        print("reflective newProcess failed:\n" + traceback.format_exc(), flush=True)

    # 2. 旧版兜底
    return Shizuku.newProcess(cmd, None, "/")


def _shizuku_shell(command):
    from jnius import autoclass, cast
    if _shizuku_state() != "granted":
        raise RuntimeError("Shizuku 未授权")
    process = _shizuku_new_process(command + " 2>&1")
    try:
        reader = autoclass("java.io.BufferedReader")(
            autoclass("java.io.InputStreamReader")(process.getInputStream())
        )
        lines = []
        while True:
            line = reader.readLine()
            if line is None:
                break
            lines.append(line)
        code = process.waitFor()
        return int(code), "\n".join(lines)
    finally:
        try:
            process.destroy()
        except Exception:
            pass


class Api:
    def __init__(self):
        print("api init")
        # 初始化工作空间为None
        self._workspace = None
        # 初始化窗口为None
        self._window = None
        self._pending = {}
        # 查看模式：临时目录中的项目，只读且退出时删除
        self._preview = False
        self._preview_root = None
        self._config = self._read_config()
        if IS_ANDROID:
            for folder in (DATA_DIR, CACHE_DIR, PROJECTS_ROOT):
                try:
                    folder.mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
        changed = False
        if not self._config.get("tmp"):
            self._config["tmp"] = str(DEFAULT_TMP)
            changed = True
        if not self._config.get("projects_root"):
            self._config["projects_root"] = str(PROJECTS_ROOT)
            changed = True
        if changed:
            self._save_config()
        self._android_bound = False
        self._bind_error = ""
        # Android 文件选择结果：按序号暂存，前端轮询取回
        self._pick_seq = 0
        self._pick_pending = {}
        self._pick_results = {}
        self._pick_polls = 0

    # ---------- 项目工作区 ----------

    def restore_last_project(self):
        folder = self._config.get("last_project")
        if not folder:
            return {"ok": False}
        folder = Path(folder)
        project = self._read_project(folder) if folder.is_dir() else None
        if project is None:
            return {"ok": False}
        self._workspace = folder.resolve()
        self._pending.clear()
        return {"ok": True, "path": str(self._workspace), "project": project}

    def workspace_info(self):
        if not self._workspace:
            return {"ok": False, "error": "尚未选择项目文件夹"}
        project = self._read_project(self._workspace)
        if project is None:
            return {"ok": False, "error": "当前工作区缺少 project.json"}
        return {"ok": True, "path": str(self._workspace), "project": project, "preview": self._preview}

    def pick_folder(self):
        result = self._window.create_file_dialog(
            webview.FOLDER_DIALOG, directory=str(Path.home())
        )
        if not result:
            return None
        return str(result[0])

    def open_project(self, folder):
        folder = Path(folder)
        project = self._read_project(folder)
        if project is None:
            return {"ok": False, "error": "该文件夹不是有效项目：缺少 project.json"}
        self._discard_preview()
        self._workspace = folder.resolve()
        self._pending.clear()
        self._save_config()
        return {"ok": True, "path": str(self._workspace), "project": project}

    def list_projects(self):
        """扫描固定项目目录，返回所有包含 project.json 的有效项目"""
        root = PROJECTS_ROOT if IS_ANDROID else Path(
            self._config.get("projects_root") or PROJECTS_ROOT
        )
        if not root.is_dir():
            return {"ok": True, "root": str(root), "projects": []}

        try:
            children = sorted(root.iterdir())
        except OSError as exc:
            return {"ok": False, "error": f"扫描失败：{exc}", "root": str(root), "projects": []}

        projects = []
        for child in children:
            if not child.is_dir():
                continue
            project = self._read_project(child)
            if project is None:
                continue
            projects.append(
                {"name": child.name, "path": str(child), "project": project}
            )
        return {"ok": True, "root": str(root), "projects": projects}

    def delete_project(self, folder):
        """删除固定项目目录中的项目；删除的是当前项目时回到未选择状态"""
        path = Path(str(folder or ""))
        if not path.is_dir():
            return {"ok": False, "error": "项目不存在或已被删除"}
        try:
            resolved = path.resolve()
            root = PROJECTS_ROOT.resolve()
        except OSError as exc:
            return {"ok": False, "error": f"路径无效：{exc}"}
        if resolved == root or root not in resolved.parents:
            return {"ok": False, "error": "只能删除固定项目目录中的项目"}

        was_current = False
        if self._workspace:
            try:
                was_current = resolved == self._workspace.resolve()
            except OSError:
                was_current = False

        try:
            shutil.rmtree(resolved)
        except OSError as exc:
            return {"ok": False, "error": f"删除失败：{exc}"}

        if was_current:
            self._workspace = None
            self._pending.clear()
            self._config.pop("last_project", None)
            self._save_config()
        return {"ok": True, "was_current": was_current}

    def create_project(self, parent_dir, project_name, project_id, pack_name, keep_preview=False):
        project_name = (project_name or "").strip()
        project_id = (project_id or "").strip()
        pack_name = (pack_name or "").strip()

        if not project_name or not project_id or not pack_name:
            return {"ok": False, "error": "项目名、id、name 均不能为空"}
        if INVALID_NAME.search(project_name) or project_name in (".", ".."):
            return {"ok": False, "error": '项目名不能包含 \\ / : * ? " < > | 等字符'}
        if not TEMPLATE_ZIP.is_file():
            return {"ok": False, "error": "缺少模板文件 package.zip"}

        if IS_ANDROID and not str(parent_dir or "").strip():
            # Android 无法调起文件夹选择器：未指定保存目录时统一放到固定项目目录
            parent = PROJECTS_ROOT
            try:
                parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                return {"ok": False, "error": f"创建项目目录失败：{exc}"}
        else:
            parent = Path(str(parent_dir or ""))

        target = parent / project_name
        if target.exists():
            return {"ok": False, "error": f"目录已存在：{target}"}

        try:
            target.mkdir()
            with zipfile.ZipFile(TEMPLATE_ZIP) as zf:
                zf.extractall(target)
        except (OSError, zipfile.BadZipFile) as exc:
            shutil.rmtree(target, ignore_errors=True)
            return {"ok": False, "error": f"解压 package.zip 失败：{exc}"}

        pack_ini = target / "package" / "pack.ini"
        if not pack_ini.is_file() and (target / "pack.ini").is_file():
            # 兼容根目录直接是 package 内容的模板 zip（如导出的 project.zip）
            package_dir = target / "package"
            package_dir.mkdir()
            for item in list(target.iterdir()):
                if item != package_dir:
                    shutil.move(str(item), str(package_dir / item.name))
            pack_ini = package_dir / "pack.ini"
        if not pack_ini.is_file():
            shutil.rmtree(target, ignore_errors=True)
            return {"ok": False, "error": "模板 zip 中缺少 pack.ini"}
        self._write_pack_ini(pack_ini, project_id, pack_name)

        project = {"projectName": project_name, "id": project_id, "name": pack_name}
        (target / PROJECT_FILE).write_text(
            json.dumps(project, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self._workspace = target.resolve()
        self._pending.clear()
        if not keep_preview:
            self._discard_preview()
        self._save_config()
        return {"ok": True, "path": str(self._workspace), "project": project}

    def save_as_project(self, parent_dir, mode=None):
        """把当前项目复制到另一个位置；mode: None 先检测冲突，overwrite 覆盖，keep 名称加 (0)"""
        if not self._workspace:
            return {"ok": False, "error": "尚未选择项目文件夹"}

        parent = Path(parent_dir)
        if not parent.is_dir():
            return {"ok": False, "error": "目标位置不存在"}

        workspace = self._workspace
        target = parent / workspace.name
        same_as_current = False
        try:
            if target.resolve() == workspace.resolve():
                same_as_current = True
            elif parent.resolve() == workspace or workspace in parent.resolve().parents:
                return {"ok": False, "error": "不能复制到项目文件夹内部"}
        except OSError:
            pass

        if target.exists():
            if mode == "keep":
                index = 0
                while (parent / f"{workspace.name}({index})").exists():
                    index += 1
                target = parent / f"{workspace.name}({index})"
            elif mode == "overwrite":
                if same_as_current:
                    # 目标就是当前项目：先写入未保存的替换，再保持原样即可
                    for rel_path, source_path in list(self._pending.items()):
                        self.save_replacement(rel_path, source_path)
                    self._pending.clear()
                    self._save_config()
                    project = self._read_project(workspace) or {}
                    return {"ok": True, "path": str(workspace), "project": project}
                try:
                    shutil.rmtree(target)
                except OSError as exc:
                    return {"ok": False, "error": f"覆盖失败：{exc}"}
            else:
                return {
                    "ok": False,
                    "conflict": True,
                    "same": same_as_current,
                    "path": str(target),
                }

        # 先把未保存的替换写入当前项目，再整体复制
        for rel_path, source_path in list(self._pending.items()):
            self.save_replacement(rel_path, source_path)

        try:
            shutil.copytree(workspace, target)
        except OSError as exc:
            return {"ok": False, "error": f"复制失败：{exc}"}

        self._workspace = target.resolve()
        self._pending.clear()
        # 从查看模式另存为后，删除旧的临时项目
        self._discard_preview()
        self._save_config()
        project = self._read_project(self._workspace) or {}
        return {"ok": True, "path": str(self._workspace), "project": project}

    def save_as_copy(self):
        """Android 另存为：在项目所在目录直接复制一份，名称为 名称(1)、名称(2)…"""
        if not self._workspace:
            return {"ok": False, "error": "尚未选择项目文件夹"}

        # 查看模式的临时项目不能留在临时目录里（会被清理），复制到固定项目目录
        if self._preview:
            parent = PROJECTS_ROOT
            try:
                parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                return {"ok": False, "error": f"创建项目目录失败：{exc}"}
        else:
            parent = self._workspace.parent
        # 已有 (1)、(2) 后缀时先去掉，避免出现 名称(1)(1)
        base = re.sub(r"\(\d+\)$", "", self._workspace.name) or self._workspace.name
        index = 1
        while (parent / f"{base}({index})").exists():
            index += 1
        target = parent / f"{base}({index})"

        # 先把未保存的替换写入当前项目，再整体复制
        self._flush_pending()
        try:
            shutil.copytree(str(self._workspace), str(target))
        except OSError as exc:
            shutil.rmtree(target, ignore_errors=True)
            return {"ok": False, "error": f"复制失败：{exc}"}

        # 副本沿用新目录名，避免项目列表出现两个同名项目
        project_file = target / PROJECT_FILE
        try:
            project = json.loads(project_file.read_text(encoding="utf-8"))
            project["projectName"] = target.name
            project_file.write_text(
                json.dumps(project, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except (OSError, ValueError):
            pass

        self._workspace = target.resolve()
        self._pending.clear()
        self._discard_preview()
        self._save_config()
        project = self._read_project(self._workspace) or {}
        return {"ok": True, "path": str(self._workspace), "project": project}

    # ---------- pack.ini ----------

    def read_pack_ini(self):
        if not self._workspace:
            return {"ok": False, "error": "尚未选择项目文件夹"}
        path = self._workspace / "package" / "pack.ini"
        if not path.is_file():
            return {"ok": False, "error": "未找到 package/pack.ini"}
        try:
            text = path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            return {"ok": False, "error": f"读取失败：{exc}"}

        entries = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", ";")) or "=" not in stripped:
                continue
            key, value = stripped.split("=", 1)
            entries.append({"key": key.strip(), "value": value.strip()})
        return {"ok": True, "entries": entries}

    def write_pack_ini(self, values):
        if not self._workspace:
            return {"ok": False, "error": "尚未选择项目文件夹"}
        path = self._workspace / "package" / "pack.ini"
        if not path.is_file():
            return {"ok": False, "error": "未找到 package/pack.ini"}
        if not isinstance(values, dict):
            return {"ok": False, "error": "参数无效"}

        clean = {}
        for key, value in values.items():
            key = str(key).strip()
            value = "" if value is None else str(value).strip()
            if not key or any(ch in key + value for ch in ("\n", "\r")):
                return {"ok": False, "error": "内容不能包含换行"}
            clean[key] = value

        try:
            lines = path.read_text(encoding="utf-8-sig").splitlines()
        except OSError as exc:
            return {"ok": False, "error": f"读取失败：{exc}"}

        # 按行替换已有键，保留注释与其他内容；缺失的键追加到末尾
        written = set()
        for index, line in enumerate(lines):
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", ";")) or "=" not in stripped:
                continue
            key = stripped.split("=", 1)[0].strip()
            if key in clean:
                lines[index] = f"{key}={clean[key]}"
                written.add(key)
        for key, value in clean.items():
            if key not in written:
                lines.append(f"{key}={value}")

        try:
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except OSError as exc:
            return {"ok": False, "error": f"写入失败：{exc}"}
        return {"ok": True}

    # ---------- 导出 ----------

    def export_ape(self, output_dir, file_name, mode=None, fixed_dir=False):
        """把已替换（存在 .dkt 备份）的图片按目录结构打包成 zip；mode: None 检测冲突，overwrite / keep"""
        if not self._workspace:
            return {"ok": False, "error": "尚未选择项目文件夹"}

        # Android 手动导出固定到「下载」目录（导出到目标时由调用方指定具体目录）
        if IS_ANDROID and not fixed_dir:
            output = self._android_download_dir()
            if output is None:
                return {"ok": False, "error": "未找到「下载」目录"}
        else:
            output = Path(output_dir)
        if not output.is_dir():
            return {"ok": False, "error": "输出文件夹不存在"}

        # .zip 后缀固定，输入只作为文件名（若误带 .zip 则去掉）
        name = str(file_name or "").strip()
        if name.lower().endswith(".zip"):
            name = name[:-4].strip()
        if not name:
            return {"ok": False, "error": "导出文件名不能为空"}
        if INVALID_NAME.search(name) or name in (".", "..") or name.rstrip(". ") == "":
            return {"ok": False, "error": "导出文件名不合法"}

        target = output / f"{name}.zip"
        if target.exists():
            if mode == "keep":
                stem = target.stem
                index = 0
                while (output / f"{stem}({index}).zip").exists():
                    index += 1
                target = output / f"{stem}({index}).zip"
            elif mode == "overwrite":
                try:
                    target.unlink()
                except PermissionError:
                    return {
                        "ok": False,
                        "permission": True,
                        "error": f"没有写入权限：{output}",
                    }
                except OSError as exc:
                    return {"ok": False, "error": f"覆盖失败：{exc}"}
            else:
                return {"ok": False, "conflict": True, "path": str(target)}

        package_src = self._workspace / "package"
        if not package_src.is_dir():
            return {"ok": False, "error": "未找到 package 文件夹"}

        tmp_root = Path(self._config.get("tmp") or tempfile.gettempdir())
        try:
            work = Path(tempfile.mkdtemp(prefix="ape_export_", dir=str(tmp_root)))
        except OSError as exc:
            return {"ok": False, "error": f"创建临时目录失败：{exc}"}

        try:
            # 临时目录树根即 package 的内容：zip 内直接是 cards、lands 等子目录
            tree = work
            copied = 0
            for src in package_src.rglob("*"):
                if not src.is_file() or src.suffix.lower() in (".csv", ".dkt"):
                    continue
                if not src.with_name(src.name + ".dkt").is_file():
                    continue
                dst = tree / src.relative_to(package_src)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(src), str(dst))
                copied += 1

            if copied == 0:
                return {"ok": False, "error": "没有可导出的已替换图片"}

            # pack.ini 一并打包
            pack_ini = package_src / "pack.ini"
            if pack_ini.is_file():
                shutil.copy2(str(pack_ini), str(tree / "pack.ini"))

            # 删除没有内容的子目录
            dirs = [p for p in tree.rglob("*") if p.is_dir()]
            for folder in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
                if not any(folder.iterdir()):
                    folder.rmdir()

            # 压缩包生成在临时目录树之外，避免把自身打进 zip
            archive = shutil.make_archive(
                str(work.parent / f"{work.name}_package"), "zip", root_dir=str(work)
            )
            # 直接按字节写到目标位置：copy2/move 会顺带改元数据，在 Android 媒体目录上会触发权限错误
            try:
                with open(archive, "rb") as fin, open(target, "wb") as fout:
                    shutil.copyfileobj(fin, fout, 1024 * 256)
            except PermissionError:
                try:
                    target.unlink()
                except OSError:
                    pass
                return {
                    "ok": False,
                    "permission": True,
                    "error": f"没有写入权限：{output}",
                }
            finally:
                Path(archive).unlink(missing_ok=True)
        except OSError as exc:
            return {"ok": False, "error": f"导出失败：{exc}"}
        finally:
            shutil.rmtree(work, ignore_errors=True)

        return {"ok": True, "path": str(target), "count": copied}

    @staticmethod
    def _android_download_dir():
        """Android 导出目录固定为「下载」"""
        for name in ("Download", "Downloads"):
            folder = Path("/storage/emulated/0") / name
            if folder.is_dir():
                return folder
        folder = Path("/storage/emulated/0") / "Download"
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
        return folder

    def scan_export_targets(self):
        """扫描 Android/media 与 Android/data 中按规则存放的资源替换目录"""
        targets = []
        seen = set()
        errors = []
        for root in (ANDROID_MEDIA_ROOT, ANDROID_DATA_ROOT):
            try:
                children = sorted(root.iterdir())
            except OSError as exc:
                errors.append(f"{root}：{exc}")
                continue
            for child in children:
                try:
                    if not child.is_dir():
                        continue
                except OSError:
                    continue
                for pack in self._find_resource_packs(child):
                    key = str(pack)
                    if key not in seen:
                        seen.add(key)
                        targets.append(key)
        if targets:
            return {
                "ok": True,
                "targets": targets,
                "root": str(ANDROID_MEDIA_ROOT),
                "errors": errors,
            }
        # 没有结果且未授权时，提示去开启「所有文件访问权限」
        if IS_ANDROID and not self._has_all_files_access():
            return {
                "ok": False,
                "need_permission": True,
                "error": "需要授予「所有文件访问权限」才能扫描 Android/media 与 Android/data",
                "targets": [],
                "errors": errors,
            }
        message = "未找到 ModLoader/appearance-replacement/resource-pack 目录"
        if errors:
            message += "；" + "；".join(errors[:3])
        return {
            "ok": True,
            "targets": [],
            "root": str(ANDROID_MEDIA_ROOT),
            "errors": errors,
            "message": message,
        }

    @staticmethod
    def _normalize_dir_name(name):
        return re.sub(r"[^a-z0-9]", "", str(name).lower())

    @classmethod
    def _find_resource_packs(cls, base, max_depth=6, limit=20000):
        """在应用目录下限深递归，查找任意层级的 ModLoader/appearance-replacement/resource-pack"""
        results = []
        queue = [(Path(base), 0)]
        visited = 0
        while queue:
            folder, depth = queue.pop(0)
            try:
                entries = list(folder.iterdir())
            except OSError:
                continue
            for entry in entries:
                try:
                    if not entry.is_dir():
                        continue
                except OSError:
                    continue
                visited += 1
                if visited > limit:
                    return results
                if cls._normalize_dir_name(entry.name) == "resourcepack" and cls._is_pack_dir(entry):
                    results.append(entry)
                    continue
                if depth + 1 <= max_depth and entry.name.lower() not in ANDROID_SCAN_SKIP:
                    queue.append((entry, depth + 1))
        return results

    @classmethod
    def _is_pack_dir(cls, folder):
        """确认 resource-pack 的上级依次为 appearance-replacement 与 ModLoader"""
        names = []
        current = folder.parent
        for _ in range(2):
            if current is None:
                break
            names.append(cls._normalize_dir_name(current.name))
            current = current.parent
        return names == ["appearancereplacement", "modloader"]

    @staticmethod
    def _has_all_files_access():
        """Android 11+ 需要「所有文件访问权限」才能访问其它应用的 Android/media"""
        try:
            from jnius import autoclass
            Environment = autoclass("android.os.Environment")
            return bool(Environment.isExternalStorageManager())
        except Exception:
            pass
        try:
            from jnius import autoclass
            BuildVersion = autoclass("android.os.Build$VERSION")
            return int(BuildVersion.SDK_INT) < 30
        except Exception:
            return True

    def open_storage_settings(self):
        """跳转系统「所有文件访问权限」授权页"""
        if not IS_ANDROID:
            return {"ok": False, "error": "仅 Android 支持"}

        def _open():
            try:
                from jnius import autoclass
                Intent = autoclass("android.content.Intent")
                Uri = autoclass("android.net.Uri")
                Settings = autoclass("android.provider.Settings")
                m_activity = autoclass("org.kivy.android.PythonActivity").mActivity
                package = m_activity.getPackageName()
                try:
                    intent = Intent(Settings.ACTION_MANAGE_APP_ALL_FILES_ACCESS_PERMISSION)
                    intent.setData(Uri.parse(f"package:{package}"))
                    m_activity.startActivity(intent)
                except Exception:
                    m_activity.startActivity(
                        Intent(Settings.ACTION_MANAGE_ALL_FILES_ACCESS_PERMISSION)
                    )
            except Exception:
                pass

        threading.Thread(target=_open, daemon=True).start()
        return {"ok": True}

    # ---------- Shizuku ----------

    def shizuku_status(self):
        if not IS_ANDROID:
            return {"ok": True, "state": "unavailable", "version": 0, "declared": False}

        _, Shizuku = _shizuku_endpoint()
        if Shizuku is None:
            return {
                "ok": True,
                "state": "unavailable",
                "version": 0,
                "declared": _shizuku_provider_declared(),
            }

        try:
            state = "granted" if int(Shizuku("checkSelfPermission")) == 0 else "denied"
        except Exception:
            state = "unavailable"

        version = 0
        if state != "unavailable":
            try:
                version = int(Shizuku("getVersion"))
            except Exception:
                pass

        return {
            "ok": True,
            "state": state,
            "version": version,
            "declared": True,  # 既然 endpoint 能拿到，Provider 必然存在
        }

    def request_shizuku(self):
        """请求 Shizuku 授权；结果由前端轮询 shizuku_status 获取"""
        if not IS_ANDROID:
            return {"ok": False, "error": "仅 Android 支持"}
        _, Shizuku = _shizuku_endpoint()
        if Shizuku is None:
            return {"ok": False, "error": "未检测到 Shizuku，请先安装并启动 Shizuku"}

        def _request():
            def _do():
                try:
                    Shizuku('requestPermission', SHIZUKU_REQ_CODE)
                    print("SHIZUKU: requestPermission sent", flush=True)
                except Exception:
                    print("SHIZUKU: requestPermission failed\n" + traceback.format_exc(), flush=True)

            try:
                from android.runnable import run_on_ui_thread
                run_on_ui_thread(_do)()
            except Exception:
                _do()

        threading.Thread(target=_request, daemon=True).start()
        return {"ok": True}

    def shizuku_diagnose(self):
        """分步诊断 Shizuku 的可用性，便于定位卡在哪一步"""
        result = {
            "declared": False,
            "state": "unavailable",
            "version": 0,
            "uid": -1,
            "selinux": "unknown",
            "code": None,
            "output": "",
            "error": "",
        }

        if not IS_ANDROID:
            result["error"] = "仅 Android 支持"
            return result

        # 1. 清单声明
        result["declared"] = _shizuku_provider_declared()

        # 2. 拿 API（只拿一次）
        _, Shizuku = _shizuku_endpoint()
        if Shizuku is None:
            result["error"] = "未加载到 Shizuku API 类，请确认 gradle 依赖已打包"
            return result

        # 3. 权限状态
        try:
            perm = int(Shizuku("checkSelfPermission"))
            result["state"] = "granted" if perm == 0 else "denied"
        except Exception as exc:
            result["state"] = "unavailable"
            result["error"] = f"checkSelfPermission 失败: {exc}"
            return result

        # 4. 基础信息（失败不致命，但记录）
        for key, name in (
            ("version", "getVersion"),
            ("uid", "getUid"),
            ("selinux", "getSELinuxContext"),
        ):
            try:
                value = Shizuku(name)
                result[key] = int(value) if key != "selinux" else str(value)
            except Exception as exc:
                result["error"] += f"{name} 失败: {exc}; "

        # 5. 只有 granted 才跑 shell
        if result["state"] == "granted":
            try:
                code, output = _shizuku_shell("id")
                result["code"] = code
                result["output"] = output
            except Exception as exc:
                result["error"] += f"shell 执行失败: {exc}; "
        else:
            result["error"] += "未授权，跳过 shell 测试; "

        return result

    def _export_ape_via_shizuku(self, target_dir, file_name):
        """先把 zip 生成在应用自己的外部目录，再用 shell 身份复制进目标目录"""
        if _shizuku_state() != "granted":
            return {
                "ok": False,
                "need_shizuku": True,
                "error": "该目录需要 Shizuku 授权后才能写入",
            }

        # 1. 基本校验
        target_dir = str(target_dir).strip()
        if not target_dir or target_dir == "/":
            return {"ok": False, "error": "目标目录非法"}

        stage = DATA_DIR / "cache" / "shizuku_stage"
        try:
            stage.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return {"ok": False, "error": f"创建临时目录失败：{exc}"}

        # 2. 先生成到私有目录
        staged = self.export_ape(str(stage), file_name, "overwrite", fixed_dir=True)
        if not staged.get("ok"):
            return staged

        source = Path(staged["path"])
        if not source.exists():
            return {"ok": False, "error": "导出文件不存在"}

        destination = Path(target_dir) / source.name

        # 3. 构造 shell 命令（合并 stderr）
        command = (
            f"mkdir -p {_shell_quote(target_dir)} && "
            f"cp -f {_shell_quote(str(source))} {_shell_quote(str(destination))}"
        )

        # 4. 执行
        try:
            code, output = _shizuku_shell(command)
        except Exception as exc:
            print("SHIZUKU: shell failed\n" + traceback.format_exc(), flush=True)
            return {
                "ok": False,
                "error": f"Shizuku 执行失败：{exc}（请确认 Shizuku 服务在运行）",
            }

        # 5. 失败：保留源文件，方便排查 / 重试
        if code != 0:
            detail = (output or "").strip().splitlines()
            hint = detail[-1] if detail else f"返回码 {code}"
            return {
                "ok": False,
                "error": f"Shizuku 写入失败：{hint}",
                "staged_path": str(source),  # 告诉你文件还在哪
            }

        # 6. 成功：再删临时文件
        try:
            source.unlink()
        except OSError:
            pass

        return {
            "ok": True,
            "path": str(destination),
            "count": staged.get("count", 0),
            "via_shizuku": True,
        }
    
    def export_ape_targets(self, file_name):
        """导出到扫描到的所有目标目录（同名文件直接覆盖）"""
        if not self._workspace:
            return {"ok": False, "error": "尚未选择项目文件夹"}
        scan = self.scan_export_targets()
        if not scan.get("ok"):
            return scan
        targets = scan.get("targets") or []
        if not targets:
            return {"ok": False, "error": "未找到符合规则的导出目标"}

        paths = []
        failed = []
        need_shizuku = False
        for target in targets:
            result = self.export_ape(target, file_name, "overwrite", fixed_dir=True)
            if not result.get("ok") and result.get("permission"):
                # 普通写入被系统拒绝时，改用 Shizuku（shell 身份）写入同一目录
                result = self._export_ape_via_shizuku(target, file_name)
            if result.get("ok"):
                paths.append(result["path"])
            else:
                need_shizuku = need_shizuku or bool(result.get("need_shizuku"))
                failed.append({"target": target, "error": result.get("error") or "导出失败"})
        if not paths:
            message = failed[0]["error"] if failed else "导出失败"
            return {
                "ok": False,
                "error": message,
                "failed": failed,
                "need_shizuku": need_shizuku,
            }
        return {
            "ok": True,
            "count": len(paths),
            "paths": paths,
            "failed": failed,
            "need_shizuku": need_shizuku,
        }

    # ---------- 导入 ----------

    @staticmethod
    def _zip_pack_values(src):
        """从压缩包中读取 pack.ini 的键值（位于根目录或 package/ 下）"""
        try:
            with zipfile.ZipFile(src) as zf:
                for info in zf.infolist():
                    if info.filename.replace("\\", "/").lower() not in ("pack.ini", "package/pack.ini"):
                        continue
                    text = zf.read(info).decode("utf-8-sig", errors="ignore")
                    values = {}
                    for line in text.splitlines():
                        stripped = line.strip()
                        if not stripped or stripped.startswith(("#", ";")) or "=" not in stripped:
                            continue
                        key, value = stripped.split("=", 1)
                        values[key.strip()] = value.strip()
                    return values
        except (OSError, zipfile.BadZipFile):
            return {}
        return {}

    def import_ape(self, zip_path, allow_preview=False):
        """把导出的 APE zip 中的图片导入当前项目：压缩包先复制到临时目录解压，再与工作区逐项比对覆盖"""
        if not self._workspace:
            return {"ok": False, "error": "尚未选择项目文件夹"}
        if self._preview and not allow_preview:
            return {"ok": False, "error": "查看模式下不能修改替换"}
        src = Path(str(zip_path or ""))
        if not src.is_file():
            return {"ok": False, "error": "导入文件不存在"}
        package = self._workspace / "package"
        if not package.is_dir():
            return {"ok": False, "error": "未找到 package 文件夹"}

        # 先把界面上的未保存替换写入磁盘，避免被导入内容覆盖后丢失
        self._flush_pending()

        tmp_root = Path(self._config.get("tmp") or tempfile.gettempdir())
        try:
            work = Path(tempfile.mkdtemp(prefix="ape_import_", dir=str(tmp_root)))
        except OSError as exc:
            return {"ok": False, "error": f"创建临时目录失败：{exc}"}

        imported = 0
        skipped = 0
        try:
            local = work / "package.zip"
            shutil.copy2(str(src), str(local))
            tree = work / "tree"
            tree.mkdir()
            with zipfile.ZipFile(local) as zf:
                zf.extractall(tree)

            root = tree / "package" if (tree / "package").is_dir() else tree
            for item in sorted(root.rglob("*")):
                if not item.is_file():
                    continue
                rel = item.relative_to(root)
                name = rel.name
                if not name or name.lower() == "pack.ini":
                    continue
                if rel.suffix.lower() in (".csv", ".dkt"):
                    skipped += 1
                    continue
                target = package / rel
                if not target.parent.is_dir():
                    skipped += 1
                    continue
                backup = Path(str(target) + ".dkt")
                if target.is_file() and not backup.exists():
                    # 工作区没有备份：先把原图复制为 .dkt，再覆盖
                    shutil.copy2(str(target), str(backup))
                shutil.copy2(str(item), str(target))
                imported += 1
        except (OSError, zipfile.BadZipFile) as exc:
            return {"ok": False, "error": f"导入失败：{exc}"}
        finally:
            shutil.rmtree(work, ignore_errors=True)

        if imported == 0:
            return {"ok": False, "error": "压缩包中没有可导入的图片", "skipped": skipped}
        return {"ok": True, "imported": imported, "skipped": skipped}

    def import_as_project(self, zip_path, parent_dir, project_name):
        """用压缩包新建项目：选择保存目录后复用新建逻辑，再复用覆盖逻辑导入图片"""
        src = Path(str(zip_path or ""))
        if not src.is_file():
            return {"ok": False, "error": "导入文件不存在"}
        parent = Path(str(parent_dir or ""))
        if not parent.is_dir():
            return {"ok": False, "error": "保存目录不存在"}
        name = str(project_name or "").strip()
        if not name:
            return {"ok": False, "error": "项目名不能为空"}

        # id/name 取自压缩包内的 pack.ini，缺失时用项目名兜底
        values = self._zip_pack_values(src)
        project_id = values.get("id") or name
        pack_name = values.get("name") or name

        previous = self._workspace
        was_preview = self._preview
        created = self.create_project(
            str(parent), name, project_id, pack_name, keep_preview=True
        )
        if not created.get("ok"):
            return created

        result = self.import_ape(str(src), allow_preview=True)
        if not result.get("ok"):
            # 导入失败则回滚新建的项目，并恢复原工作区
            shutil.rmtree(Path(created["path"]), ignore_errors=True)
            self._workspace = previous
            self._preview = was_preview
            if not previous:
                self._config.pop("last_project", None)
            self._save_config()
            return result

        # 新建成功后删除之前查看模式留下的临时项目
        self._discard_preview()
        self._save_config()
        return {
            "ok": True,
            "path": created["path"],
            "project": created["project"],
            "imported": result["imported"],
            "skipped": result["skipped"],
        }

    def import_as_view(self, zip_path):
        """查看：在临时目录按新建逻辑创建项目并导入包内图片，只读，退出或切换项目时删除"""
        src = Path(str(zip_path or ""))
        if not src.is_file():
            return {"ok": False, "error": "导入文件不存在"}

        values = self._zip_pack_values(src)
        pack_name = values.get("name") or src.stem
        project_id = values.get("id") or pack_name
        # 项目名取自压缩包 name，去掉非法字符，避免解压目录创建失败
        name = INVALID_NAME.sub("_", pack_name).strip() or "查看项目"

        tmp_root = Path(self._config.get("tmp") or tempfile.gettempdir())
        try:
            view_root = Path(tempfile.mkdtemp(prefix="ape_view_", dir=str(tmp_root)))
        except OSError as exc:
            return {"ok": False, "error": f"创建临时目录失败：{exc}"}

        previous = (self._workspace, self._preview, self._preview_root)
        # 创建期间标记为查看模式，避免把临时项目写入 last_project
        self._preview = True
        created = self.create_project(
            str(view_root), name, project_id, pack_name, keep_preview=True
        )
        if not created.get("ok"):
            shutil.rmtree(view_root, ignore_errors=True)
            self._workspace, self._preview, self._preview_root = previous
            self._save_config()
            return created

        result = self.import_ape(str(src), allow_preview=True)
        if not result.get("ok"):
            shutil.rmtree(view_root, ignore_errors=True)
            self._workspace, self._preview, self._preview_root = previous
            self._save_config()
            return result

        # 删除上一份查看项目
        old_root = previous[2]
        if old_root and Path(old_root) != view_root:
            shutil.rmtree(old_root, ignore_errors=True)
        self._preview = True
        self._preview_root = view_root
        self._save_config()
        return {
            "ok": True,
            "path": created["path"],
            "project": created["project"],
            "imported": result["imported"],
            "skipped": result["skipped"],
            "preview": True,
        }

    # ---------- 资源读取 ----------

    def read_text(self, rel_path):
        return self._resolve(rel_path).read_text(encoding="utf-8-sig")

    def read_image(self, rel_path):
        path = self._resolve(rel_path)
        mime = mimetypes.guess_type(path.name)[0] or "image/png"
        data = base64.b64encode(path.read_bytes()).decode("ascii")
        return f"data:{mime};base64,{data}"

    def list_backups(self, dir_rel):
        """列出目录下已有备份（.dkt）的原始文件名"""
        if not self._workspace:
            return {"ok": False, "files": []}
        folder = self._resolve(dir_rel)
        if not folder.is_dir():
            return {"ok": True, "files": []}
        files = [p.name[:-4] for p in folder.glob("*.dkt") if p.name.endswith(".dkt")]
        return {"ok": True, "files": files}

    # ---------- Android 原生文件选择器 ----------

    def _bind_android_results(self):
        """绑定 Activity 返回结果：WebView 不支持 input file，改用系统选择器"""
        if self._android_bound:
            return True
        try:
            from android import activity as android_activity
            android_activity.bind(on_activity_result=self._on_activity_result)
            self._android_bound = True
            self._bind_error = ""
            print("PICK: activity result bound", flush=True)
            return True
        except Exception:
            self._bind_error = traceback.format_exc()
            print("PICK: bind failed\n" + self._bind_error, flush=True)
            return False

    def _store_pick(self, kind, payload):
        """暂存选择结果，等待前端轮询取回"""
        seq = self._pick_pending.pop(kind, None)
        if seq is None:
            return
        self._pick_results[str(seq)] = payload
        print(f"PICK: {kind} result stored seq={seq}", flush=True)

    def poll_pick(self, seq):
        """前端轮询取回文件选择结果；未完成时返回 pending"""
        payload = self._pick_results.pop(str(seq), None)
        if payload is not None:
            print(f"PICK: poll_pick seq={seq} got result", flush=True)
            return payload
        self._pick_polls += 1
        if self._pick_polls in (5, 25, 100):
            print(
                f"PICK: poll seq={seq} still pending, bound={self._android_bound}, "
                f"polls={self._pick_polls}",
                flush=True,
            )
        return {"pending": True}

    def _on_activity_result(self, request_code, result_code, intent):
        if request_code not in (ANDROID_REQ_IMAGE, ANDROID_REQ_ZIP):
            return
        kind = "image" if request_code == ANDROID_REQ_IMAGE else "zip"
        print(f"PICK: on_activity_result kind={kind} code={result_code}", flush=True)
        try:
            uri = intent.getData() if (result_code == -1 and intent is not None) else None
            if uri is None:
                self._store_pick(kind, {"ok": False, "cancelled": True})
                return
            # 读取与转码放到后台线程，避免阻塞回调线程
            threading.Thread(
                target=self._handle_picked_uri, args=(kind, uri), daemon=True
            ).start()
        except Exception:
            print("PICK: handle intent failed\n" + traceback.format_exc(), flush=True)
            self._store_pick(kind, {"ok": False, "error": "读取所选文件失败"})

    def _handle_picked_uri(self, kind, uri):
        try:
            name, staged = self._stage_android_uri(uri, kind)
            size = staged.stat().st_size
            print(f"PICK: staged {name} {size} bytes", flush=True)
            if size == 0:
                raise OSError("读取到的文件为空")
            if kind == "image":
                mime = mimetypes.guess_type(str(staged))[0] or "image/png"
                raw = base64.b64encode(staged.read_bytes()).decode("ascii")
                payload = {
                    "ok": True,
                    "path": str(staged),
                    "name": name,
                    "url": f"data:{mime};base64,{raw}",
                }
            else:
                payload = {"ok": True, "path": str(staged), "name": name}
            self._store_pick(kind, payload)
        except Exception as exc:
            print("PICK: stage failed\n" + traceback.format_exc(), flush=True)
            self._store_pick(kind, {"ok": False, "error": f"读取所选文件失败：{exc}"})

    def _stage_android_uri(self, uri, kind):
        """把 content:// URI 读入临时文件，返回 (原始文件名, 临时路径)"""
        from jnius import autoclass
        activity = autoclass("org.kivy.android.PythonActivity").mActivity
        resolver = activity.getContentResolver()

        name = ""
        cursor = None
        try:
            cursor = resolver.query(uri, None, None, None, None)
            if cursor is not None and cursor.moveToFirst():
                index = cursor.getColumnIndex("_display_name")
                if index >= 0:
                    name = cursor.getString(index) or ""
        except Exception:
            pass
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    pass

        suffix = ".png" if kind == "image" else ".zip"
        folder = Path(self._config.get("tmp") or DEFAULT_TMP) / "astar_stage"
        folder.mkdir(parents=True, exist_ok=True)
        staged = folder / f"{uuid.uuid4().hex}{suffix}"

        pfd = resolver.openFileDescriptor(uri, "r")
        if pfd is None:
            raise OSError("无法打开所选文件")
        fd = pfd.detachFd()
        try:
            with os.fdopen(fd, "rb") as src, staged.open("wb") as out:
                shutil.copyfileobj(src, out, 1024 * 256)
        finally:
            try:
                pfd.close()
            except Exception:
                pass
        return (name or staged.name), staged

    def _start_android_pick(self, kind):
        """打开系统文件选择器；结果按序号暂存，由前端 poll_pick 轮询取回"""
        if not self._bind_android_results():
            # 没有绑定成功就收不到选择结果，直接告知前端，避免白等
            return {"ok": False, "error": "无法初始化文件选择组件，请查看日志"}

        self._pick_seq += 1
        seq = self._pick_seq
        self._pick_pending[kind] = seq
        self._pick_results.clear()
        self._pick_polls = 0

        def _start():
            try:
                from jnius import autoclass
                Intent = autoclass("android.content.Intent")
                intent = Intent(Intent.ACTION_GET_CONTENT)
                intent.addCategory(Intent.CATEGORY_OPENABLE)
                # 图片仅允许 PNG
                intent.setType("image/png" if kind == "image" else "application/zip")
                request = ANDROID_REQ_IMAGE if kind == "image" else ANDROID_REQ_ZIP
                m_activity = autoclass("org.kivy.android.PythonActivity").mActivity
                m_activity.startActivityForResult(intent, request)
                print(f"PICK: picker launched kind={kind} seq={seq}", flush=True)
            except Exception:
                print("PICK: launch failed\n" + traceback.format_exc(), flush=True)
                self._store_pick(kind, {"ok": False, "error": "无法打开选择器"})

        threading.Thread(target=_start, daemon=True).start()
        return {"ok": False, "pending": True, "seq": seq}

    # ---------- 替换图片 ----------

    def register_pending(self, rel_path, source_path):
        if not self._workspace:
            return {"ok": False}
        if self._preview:
            return {"ok": False, "error": "查看模式下不能修改替换"}
        if source_path and Path(source_path).is_file():
            self._pending[str(rel_path)] = str(source_path)
        else:
            self._pending.pop(str(rel_path), None)
        return {"ok": True}

    def pick_image(self):
        if not self._workspace:
            return {"ok": False, "error": "尚未选择项目文件夹"}
        if IS_ANDROID:
            return self._start_android_pick("image")
        result = self._window.create_file_dialog(
            webview.OPEN_DIALOG,
            file_types=("PNG 图片 (*.png)",),
        )
        if not result:
            return {"ok": False, "cancelled": True}
        path = Path(result[0])
        if not path.is_file():
            return {"ok": False, "error": "所选文件不存在"}
        if path.suffix.lower() != ".png":
            return {"ok": False, "error": "仅支持选择 .png 图片"}
        mime = mimetypes.guess_type(path.name)[0] or "image/png"
        data = base64.b64encode(path.read_bytes()).decode("ascii")
        return {
            "ok": True,
            "path": str(path),
            "name": path.name,
            "url": f"data:{mime};base64,{data}",
        }

    def _stage_data(self, file_name, data_url, allowed):
        """把前端选择的文件（data URL）写入临时目录，返回路径"""
        text = str(data_url or "")
        if not text.startswith("data:") or "," not in text:
            return {"ok": False, "error": "无效的文件数据"}
        _, _, payload = text.partition(",")
        try:
            raw = base64.b64decode(payload)
        except (ValueError, TypeError):
            return {"ok": False, "error": "文件数据解析失败"}
        if not raw:
            return {"ok": False, "error": "文件数据为空"}

        suffix = Path(str(file_name or "")).suffix.lower()
        if suffix not in allowed:
            suffix = allowed[0]
        folder = Path(self._config.get("tmp") or tempfile.gettempdir()) / "astar_stage"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            staged = folder / f"{uuid.uuid4().hex}{suffix}"
            staged.write_bytes(raw)
        except OSError as exc:
            return {"ok": False, "error": f"写入临时文件失败：{exc}"}
        return {"ok": True, "path": str(staged), "name": Path(str(file_name or "")).name}

    def stage_replacement(self, file_name, data_url):
        """把选择的图片（data URL）写入临时文件，返回可供保存流程使用的路径（仅 PNG）"""
        return self._stage_data(file_name, data_url, (".png",))

    def stage_file(self, file_name, data_url):
        """把手机选择的文件（如 zip）写入临时文件，返回路径"""
        return self._stage_data(file_name, data_url, (".zip",))

    def pick_zip(self):
        if IS_ANDROID:
            return self._start_android_pick("zip")
        result = self._window.create_file_dialog(
            webview.OPEN_DIALOG,
            file_types=("压缩包 (*.zip)", "所有文件 (*.*)"),
        )
        if not result:
            return {"ok": False, "cancelled": True}
        path = Path(result[0])
        if not path.is_file():
            return {"ok": False, "error": "所选文件不存在"}
        return {"ok": True, "path": str(path), "name": path.name}

    def save_replacement(self, rel_path, source_path):
        if not self._workspace:
            return {"ok": False, "error": "尚未选择项目文件夹"}
        if self._preview:
            return {"ok": False, "error": "查看模式下不能修改替换"}
        source = Path(source_path)
        if not source.is_file():
            return {"ok": False, "error": "替换图片不存在，请重新选择"}

        target = self._resolve(rel_path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                # 原图备份为“原文件名 + .dkt”
                target.replace(Path(str(target) + ".dkt"))
            shutil.copy2(str(source), str(target))
        except OSError as exc:
            return {"ok": False, "error": f"保存失败：{exc}"}
        self._pending.pop(str(rel_path), None)
        return {"ok": True, "path": str(target)}

    def reset_image(self, rel_path):
        if not self._workspace:
            return {"ok": False, "error": "尚未选择项目文件夹"}
        if self._preview:
            return {"ok": False, "error": "查看模式下不能修改替换"}
        target = self._resolve(rel_path)
        backup = Path(str(target) + ".dkt")
        if not backup.is_file():
            return {"ok": False, "error": "未找到原图备份（.dkt）"}
        try:
            if target.exists():
                target.unlink()
            backup.replace(target)
        except OSError as exc:
            return {"ok": False, "error": f"重置失败：{exc}"}
        self._pending.pop(str(rel_path), None)
        return {"ok": True, "path": str(target)}

    # ---------- 内部工具 ----------

    def _resolve(self, rel_path):
        if not self._workspace:
            raise RuntimeError("尚未选择项目文件夹")
        return self._workspace / rel_path

    @staticmethod
    def _read_project(folder):
        project_file = Path(folder) / PROJECT_FILE
        if not project_file.is_file():
            return None
        try:
            return json.loads(project_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    @staticmethod
    def _write_pack_ini(path, project_id, pack_name):
        fmt = "1"
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip().lower() in ("format", "fmt"):
                fmt = value.strip()
                break
        path.write_text(
            f"format={fmt}\nid={project_id}\nname={pack_name}\n", encoding="utf-8"
        )

    @staticmethod
    def _read_config():
        try:
            return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_config(self):
        data = dict(self._config)
        data.setdefault("tmp", str(DEFAULT_TMP))
        data.setdefault("projects_root", str(PROJECTS_ROOT))
        if self._workspace and not self._preview:
            data["last_project"] = str(self._workspace)
        self._config = data
        try:
            CONFIG_FILE.write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError:
            pass

    def get_settings(self):
        return {
            "ok": True,
            "theme": self._config.get("theme", "light"),
            "tmp": self._config.get("tmp", str(DEFAULT_TMP)),
            "projects_root": self._config.get("projects_root", str(PROJECTS_ROOT)),
            "android": IS_ANDROID,
        }

    def set_theme(self, theme):
        theme = str(theme or "").strip()
        self._config["theme"] = theme if theme in ("light", "dark", "system") else "light"
        self._save_config()
        return {"ok": True, "theme": self._config["theme"]}

    def home_dir(self):
        if IS_ANDROID:
            folder = self._android_download_dir()
            if folder is not None:
                return {"ok": True, "path": str(folder)}
        return {"ok": True, "path": str(Path.home())}

    def set_tmp(self, folder):
        folder = str(folder or "").strip()
        if not folder:
            return {"ok": False, "error": "临时目录不能为空"}
        path = Path(folder)
        if not path.is_dir():
            return {"ok": False, "error": "临时目录不存在"}
        self._config["tmp"] = str(path)
        self._save_config()
        return {"ok": True, "tmp": self._config["tmp"]}

    def _flush_pending(self):
        """把 Python 侧登记的未保存替换全部写入磁盘"""
        for rel_path, source_path in list(self._pending.items()):
            self.save_replacement(rel_path, source_path)

    def _discard_preview(self):
        """删除查看模式下创建的临时项目"""
        root = self._preview_root
        if root:
            shutil.rmtree(root, ignore_errors=True)
        self._preview = False
        self._preview_root = None

    def _on_closing(self):
        # 关闭窗口前自动保存所有未保存的替换
        self._flush_pending()
        if self._preview:
            # 临时项目不写入配置，并在退出时删除
            self._config.pop("last_project", None)
            self._workspace = None
            self._save_config()
            self._discard_preview()
            return True
        self._save_config()
        return True


def main():
    print("PY4: main() enter")
    print("PY4: main() enter")
    api = Api()
    print("PY4a: Api ready")
    if IS_ANDROID:
        # 启动时在主线程绑定系统选择器的返回结果，避免选择后拿不到数据
        api._bind_android_results()
    window = webview.create_window(
        "aStar",
        str(BASE_DIR / "home.html"),
        js_api=api,
        width=1200,
        height=800,
    )
    api._window = window
    print("PY5: window created")
    print("PY5: window created")
    window.events.closing += api._on_closing
    # 启用 DevTools（不自动弹出）：按 Ctrl+Shift+I 或 F12 呼出控制台
    webview.settings["OPEN_DEVTOOLS_IN_DEBUG"] = False
    print("PY6: webview.start() launching")
    print("PY6: webview.start() launching")
    webview.start(debug=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # 移动端没有控制台，把启动异常写到数据目录里，方便确认闪退原因
        try:
            (DATA_DIR / "startup_error.log").write_text(traceback.format_exc(), encoding="utf-8")
        except OSError:
            pass
        raise
