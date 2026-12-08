import base64
import json
import mimetypes
import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

import webview

# 资源目录：打包成 exe 后为 PyInstaller 的解压目录（_MEIPASS）
BASE_DIR = Path(__file__).resolve().parent
# 程序目录：配置、默认导出位置写在这里（exe 所在目录）
APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else BASE_DIR
TEMPLATE_ZIP = BASE_DIR / "package.zip"
PROJECT_FILE = "project.json"
CONFIG_FILE = APP_DIR / "config.json"
INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class Api:
    def __init__(self):
        # 初始化工作空间为None
        self._workspace = None
        # 初始化窗口为None
        self._window = None
        self._pending = {}
        self._config = self._read_config()
        if not self._config.get("tmp"):
            self._config["tmp"] = tempfile.gettempdir()
            self._save_config()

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
        return {"ok": True, "path": str(self._workspace), "project": project}

    def pick_folder(self):
        result = self._window.create_file_dialog(webview.FOLDER_DIALOG)
        if not result:
            return None
        return str(result[0])

    def open_project(self, folder):
        folder = Path(folder)
        project = self._read_project(folder)
        if project is None:
            return {"ok": False, "error": "该文件夹不是有效项目：缺少 project.json"}
        self._workspace = folder.resolve()
        self._pending.clear()
        self._save_config()
        return {"ok": True, "path": str(self._workspace), "project": project}

    def create_project(self, parent_dir, project_name, project_id, pack_name):
        project_name = (project_name or "").strip()
        project_id = (project_id or "").strip()
        pack_name = (pack_name or "").strip()

        if not project_name or not project_id or not pack_name:
            return {"ok": False, "error": "项目名、id、name 均不能为空"}
        if INVALID_NAME.search(project_name) or project_name in (".", ".."):
            return {"ok": False, "error": '项目名不能包含 \\ / : * ? " < > | 等字符'}
        if not TEMPLATE_ZIP.is_file():
            return {"ok": False, "error": "缺少模板文件 package.zip"}

        target = Path(parent_dir) / project_name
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

    def export_ape(self, output_dir, file_name, mode=None):
        """把已替换（存在 .dkt 备份）的图片按目录结构打包成 zip；mode: None 检测冲突，overwrite / keep"""
        if not self._workspace:
            return {"ok": False, "error": "尚未选择项目文件夹"}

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
            shutil.move(archive, str(target))
        except OSError as exc:
            return {"ok": False, "error": f"导出失败：{exc}"}
        finally:
            shutil.rmtree(work, ignore_errors=True)

        return {"ok": True, "path": str(target), "count": copied}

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

    # ---------- 替换图片 ----------

    def register_pending(self, rel_path, source_path):
        if not self._workspace:
            return {"ok": False}
        if source_path and Path(source_path).is_file():
            self._pending[str(rel_path)] = str(source_path)
        else:
            self._pending.pop(str(rel_path), None)
        return {"ok": True}

    def pick_image(self):
        if not self._workspace:
            return {"ok": False, "error": "尚未选择项目文件夹"}
        result = self._window.create_file_dialog(
            webview.OPEN_DIALOG,
            file_types=("图片文件 (*.png;*.jpg;*.jpeg;*.webp;*.bmp)",),
        )
        if not result:
            return {"ok": False, "cancelled": True}
        path = Path(result[0])
        if not path.is_file():
            return {"ok": False, "error": "所选文件不存在"}
        mime = mimetypes.guess_type(path.name)[0] or "image/png"
        data = base64.b64encode(path.read_bytes()).decode("ascii")
        return {
            "ok": True,
            "path": str(path),
            "name": path.name,
            "url": f"data:{mime};base64,{data}",
        }

    def save_replacement(self, rel_path, source_path):
        if not self._workspace:
            return {"ok": False, "error": "尚未选择项目文件夹"}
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
        data.setdefault("tmp", tempfile.gettempdir())
        if self._workspace:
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
            "tmp": self._config.get("tmp", tempfile.gettempdir()),
        }

    def set_theme(self, theme):
        theme = str(theme or "").strip()
        self._config["theme"] = theme if theme in ("light", "dark", "system") else "light"
        self._save_config()
        return {"ok": True, "theme": self._config["theme"]}

    def get_app_dir(self):
        return {"ok": True, "path": str(APP_DIR)}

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

    def _on_closing(self):
        # 关闭窗口前自动保存所有未保存的替换
        for rel_path, source_path in list(self._pending.items()):
            self.save_replacement(rel_path, source_path)
        self._save_config()
        return True


def main():
    api = Api()
    window = webview.create_window(
        "aStar",
        str(BASE_DIR / "home.html"),
        js_api=api,
        width=1200,
        height=800,
    )
    api._window = window
    window.events.closing += api._on_closing
    # 启用 DevTools（不自动弹出）：按 Ctrl+Shift+I 或 F12 呼出控制台
    webview.settings["OPEN_DEVTOOLS_IN_DEBUG"] = False
    webview.start(debug=True)


if __name__ == "__main__":
    main()
