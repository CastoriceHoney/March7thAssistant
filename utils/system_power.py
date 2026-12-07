import ctypes
import os
import shutil
import subprocess
import sys
from typing import Callable, Optional


_REAL_OS_SYSTEM = os.system
_REAL_SUBPROCESS_RUN = subprocess.run


class _PytestPowerActionBlocked(RuntimeError):
    pass


def _assert_not_live_pytest_power_action(runner) -> None:
    if os.environ.get("PYTEST_CURRENT_TEST") and runner in (_REAL_OS_SYSTEM, _REAL_SUBPROCESS_RUN):
        raise _PytestPowerActionBlocked("测试环境中禁止执行真实的系统电源命令，请先 mock 系统调用")


def run_user_script(script_path: Optional[str], logger=None) -> bool:
    if not script_path or not isinstance(script_path, str) or not os.path.exists(script_path):
        if logger:
            logger.warning(f"指定的路径无效或不存在：{script_path}")
        return False

    try:
        abs_path = os.path.abspath(script_path)
        script_dir = os.path.dirname(abs_path)
        file_ext = os.path.splitext(abs_path)[1].lower()

        if sys.platform == "win32":
            original_cwd = os.getcwd()
            try:
                os.chdir(script_dir)
                if file_ext == ".ps1":
                    shell = shutil.which("pwsh.exe") or "powershell.exe"
                    subprocess.Popen(
                        [shell, "-ExecutionPolicy", "Bypass", "-File", abs_path],
                        creationflags=subprocess.CREATE_NEW_CONSOLE,
                    )
                    if logger:
                        logger.info(f"已启动PowerShell脚本：{abs_path}")
                elif file_ext == ".bat":
                    subprocess.Popen([abs_path], shell=True, creationflags=subprocess.CREATE_NEW_CONSOLE)
                    if logger:
                        logger.info(f"已启动Batch脚本：{abs_path}")
                elif file_ext == ".exe":
                    subprocess.Popen([abs_path], creationflags=subprocess.CREATE_NEW_CONSOLE)
                    if logger:
                        logger.info(f"已启动可执行文件：{abs_path}")
                else:
                    if logger:
                        logger.warning(f"不支持的文件类型：{file_ext}")
                    return False
                return True
            finally:
                os.chdir(original_cwd)

        if sys.platform == "darwin":
            if file_ext == ".app" and os.path.isdir(abs_path):
                subprocess.Popen(["open", abs_path], cwd=script_dir)
                if logger:
                    logger.info(f"已启动应用程序：{abs_path}")
                return True
            if file_ext in (".sh", ".command"):
                shell = "/bin/zsh" if os.path.exists("/bin/zsh") else "/bin/sh"
                subprocess.Popen([shell, abs_path], cwd=script_dir)
                if logger:
                    logger.info(f"已启动脚本：{abs_path}")
                return True
            if os.access(abs_path, os.X_OK) and os.path.isfile(abs_path):
                subprocess.Popen([abs_path], cwd=script_dir)
                if logger:
                    logger.info(f"已启动可执行文件：{abs_path}")
                return True
            if logger:
                logger.warning(f"不支持的 macOS 脚本或文件类型：{abs_path}")
            return False

        if os.access(abs_path, os.X_OK) and os.path.isfile(abs_path):
            subprocess.Popen([abs_path], cwd=script_dir)
            if logger:
                logger.info(f"已启动可执行文件：{abs_path}")
            return True
        if file_ext == ".sh":
            subprocess.Popen(["/bin/sh", abs_path], cwd=script_dir)
            if logger:
                logger.info(f"已启动脚本：{abs_path}")
            return True
        if logger:
            logger.warning(f"不支持的文件类型：{file_ext}")
        return False
    except Exception as exc:
        if logger:
            logger.error(f"启动脚本时发生错误：{exc}")
        return False


def execute_power_action(
    action: str,
    *,
    script_path: Optional[str] = None,
    logger=None,
    system_fn: Optional[Callable[[str], int]] = None,
) -> bool:
    try:
        if action == "RunScript":
            return run_user_script(script_path, logger=logger)

        sys_call = system_fn if system_fn is not None else os.system
        if sys.platform == "win32":
            if action == "TurnOffDisplay":
                _assert_not_live_pytest_power_action(_REAL_OS_SYSTEM)
                ctypes.windll.user32.SendMessageW(0xFFFF, 0x0112, 0xF170, 2)
                return True
            _assert_not_live_pytest_power_action(sys_call)
            if action == "Shutdown":
                sys_call("shutdown /s /t 0")
            elif action == "Sleep":
                sys_call("powercfg -h off")
                sys_call("rundll32.exe powrprof.dll,SetSuspendState 0,1,0")
                sys_call("powercfg -h on")
            elif action == "Hibernate":
                sys_call("shutdown /h")
            elif action == "Restart":
                sys_call("shutdown /r")
            elif action == "Logoff":
                sys_call("shutdown /l")
            else:
                return False
            return True

        if sys.platform == "darwin":
            if system_fn is not None:
                _assert_not_live_pytest_power_action(sys_call)
                cmd_map = {
                    "Shutdown": "osascript -e 'tell application \"System Events\" to shut down'",
                    "Sleep": "pmset sleepnow",
                    "Hibernate": "pmset sleepnow",
                    "Restart": "osascript -e 'tell application \"System Events\" to restart'",
                    "Logoff": "osascript -e 'tell application \"System Events\" to log out'",
                    "TurnOffDisplay": "pmset displaysleepnow",
                }
                cmd = cmd_map.get(action)
                if not cmd:
                    return False
                sys_call(cmd)
                return True
            _assert_not_live_pytest_power_action(subprocess.run)
            if action == "Shutdown":
                subprocess.run(["osascript", "-e", 'tell application "System Events" to shut down'], check=True)
            elif action in ("Sleep", "Hibernate"):
                subprocess.run(["pmset", "sleepnow"], check=True)
            elif action == "Restart":
                subprocess.run(["osascript", "-e", 'tell application "System Events" to restart'], check=True)
            elif action == "Logoff":
                subprocess.run(["osascript", "-e", 'tell application "System Events" to log out'], check=True)
            elif action == "TurnOffDisplay":
                subprocess.run(["pmset", "displaysleepnow"], check=True)
            else:
                return False
            return True

        if logger:
            logger.warning(f"当前平台暂不支持系统操作：{action}")
        return False
    except _PytestPowerActionBlocked:
        raise
    except Exception as exc:
        if logger:
            logger.error(f"执行系统操作时发生错误：{action}, 错误：{exc}")
        return False
