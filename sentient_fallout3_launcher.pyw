"""Pure-Python one-click launcher for Sentient DC.

Starts the Sentient Python daemon (`main.py`), waits for `daemon_ready.json`,
opens the Pip-Boy 3000 Web Control Panel at `http://127.0.0.1:50008`, launches
FOSE (`fose_loader.exe`) or the user's configured Mod Organizer 2 executable,
and cleanly stops the daemon when Fallout 3 exits.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

try:
    import sentient_oneclick
except ImportError:  # an older download without the one-click kit
    sentient_oneclick = None


SCRIPT_ROOT = Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_ROOT / ".sentient_launcher.json"
READY_PATH_NAME = "daemon_ready.json"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
GAME_KEY = "fallout3"


def load_config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {
            "install_root": str(SCRIPT_ROOT),
            "launch_exe": str(SCRIPT_ROOT / "fose_loader.exe"),
        }


def save_config(cfg: dict) -> None:
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


class LauncherWindow:
    def __init__(self, root_window: tk.Tk) -> None:
        self.window = root_window
        self.window.title("Sentient DC")
        self.window.resizable(False, False)
        self.config = load_config()
        self.install_root = Path(self.config.get("install_root") or SCRIPT_ROOT).expanduser()
        default_exe = self.config.get("launch_exe") or str(self.install_root / "fose_loader.exe")
        self.launch_exe = tk.StringVar(value=str(default_exe))
        self.open_panel = tk.BooleanVar(value=True)
        self.status = tk.StringVar(value="Press Start: it starts LM Studio's server, the model, the AI and Fallout 3.")
        self.autoplay = "--play" in sys.argv[1:]
        self.daemon: subprocess.Popen | None = None
        self.game: subprocess.Popen | None = None

        frame = ttk.Frame(root_window, padding=16)
        frame.grid(sticky="nsew")
        ttk.Label(frame, text="Sentient DC", font=("Segoe UI", 15, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w"
        )
        ttk.Label(frame, text=f"Game folder: {self.install_root}", wraplength=540).grid(
            row=1, column=0, columnspan=3, pady=(4, 10), sticky="w"
        )
        ttk.Label(frame, text="Launch executable (fose_loader.exe or ModOrganizer.exe):").grid(
            row=2, column=0, columnspan=3, sticky="w"
        )
        ttk.Entry(frame, textvariable=self.launch_exe, width=58).grid(
            row=3, column=0, columnspan=2, pady=(4, 0), sticky="ew"
        )
        ttk.Button(frame, text="Browse…", command=self.browse_exe).grid(
            row=3, column=2, padx=(8, 0), pady=(4, 0)
        )
        ttk.Checkbutton(
            frame,
            text="Open Pip-Boy 3000 Web Control Panel when ready (http://127.0.0.1:50008)",
            variable=self.open_panel,
        ).grid(row=4, column=0, columnspan=3, pady=(10, 0), sticky="w")

        ttk.Label(frame, textvariable=self.status, wraplength=540).grid(
            row=5, column=0, columnspan=3, pady=(12, 10), sticky="w"
        )
        self.start_button = ttk.Button(frame, text="Start Sentient DC", command=self.start)
        self.start_button.grid(row=6, column=0, columnspan=3, sticky="ew")
        btn_row = ttk.Frame(frame)
        btn_row.grid(row=7, column=0, columnspan=3, pady=(8, 0), sticky="ew")
        btn_row.columnconfigure((0, 1, 2), weight=1)
        ttk.Button(btn_row, text="Open Control Panel", command=lambda: webbrowser.open("http://127.0.0.1:50008")).grid(
            row=0, column=0, sticky="ew", padx=(0, 4)
        )
        ttk.Button(btn_row, text="Setup Wizard", command=self.open_setup).grid(
            row=0, column=1, sticky="ew", padx=4
        )
        ttk.Button(btn_row, text="Stop AI Daemon", command=self.manual_stop).grid(
            row=0, column=2, sticky="ew", padx=(4, 0)
        )
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        if self.autoplay:
            self.window.after(300, self.start)

    def browse_exe(self) -> None:
        chosen = filedialog.askopenfilename(
            title="Select fose_loader.exe or ModOrganizer.exe",
            filetypes=[("Executables", "*.exe"), ("All files", "*.*")],
        )
        if chosen:
            self.launch_exe.set(chosen)
            self.config["launch_exe"] = chosen
            save_config(self.config)

    def open_setup(self) -> None:
        setup_script = self.install_root / "sentient_fallout3_setup.pyw"
        if setup_script.is_file():
            os.startfile(str(setup_script))
        else:
            messagebox.showinfo("Sentient DC", f"Setup script not found at:\n{setup_script}")

    def manual_stop(self) -> None:
        self.stop_daemon()
        self.start_button.configure(state="normal")
        self.status.set("AI Daemon stopped.")

    def _preflight(self) -> Path | None:
        missing = []
        if not (self.install_root / "Fallout3.exe").is_file():
            missing.append("Fallout3.exe")
        if not (self.install_root / "Data" / "Sentient.esp").is_file():
            missing.append("Data\\Sentient.esp")
        if not (self.install_root / "Data" / "FOSE" / "Plugins" / "Fallout3AIChat.dll").is_file():
            missing.append("Data\\FOSE\\Plugins\\Fallout3AIChat.dll")
        if sentient_oneclick is not None:
            missing = sentient_oneclick.install_checks(sentient_oneclick.GAMES[GAME_KEY], self.install_root)
        if missing:
            if not messagebox.askyesno(
                "Missing Fallout 3 / Sentient files",
                f"Could not verify:\n- " + "\n- ".join(missing) + "\n\nStart anyway?",
            ):
                return None

        exe = Path(self.launch_exe.get().strip().strip('"')).expanduser()
        if not exe.is_file() and sentient_oneclick is None:
            chosen = filedialog.askopenfilename(
                title="Locate fose_loader.exe (or ModOrganizer.exe)",
                filetypes=[("Executables", "*.exe"), ("All files", "*.*")],
            )
            if not chosen:
                return None
            exe = Path(chosen)
            self.launch_exe.set(str(exe))
        self.config["install_root"] = str(self.install_root)
        self.config["launch_exe"] = str(exe)
        save_config(self.config)
        return exe

    def start(self) -> None:
        if self.daemon is not None and self.daemon.poll() is None:
            messagebox.showinfo("Sentient DC", "Sentient AI Daemon is already running.")
            return
        main_py = self.install_root / "main.py"
        if not main_py.is_file():
            messagebox.showerror("Sentient DC", f"main.py was not found in:\n{self.install_root}")
            return
        game_path = self._preflight()
        if game_path is None:
            return

        ready_path = self.install_root / READY_PATH_NAME
        try:
            ready_path.unlink(missing_ok=True)
        except OSError:
            pass
        env_template = self.install_root / "env_template.txt"
        env_path = self.install_root / ".env"
        if not env_path.exists() and env_template.is_file():
            try:
                shutil.copyfile(env_template, env_path)
            except OSError as exc:
                messagebox.showerror("Sentient DC", f"Could not create .env:\n{exc}")
                return

        self.start_button.configure(state="disabled")
        if sentient_oneclick is None:
            self._spawn_daemon(main_py, game_path)
            return
        self.status.set("Starting LM Studio and the AI model...")

        def say(message: str) -> None:
            self.window.after(0, lambda: self.status.set(message))

        def prepare() -> None:
            try:
                sentient_oneclick.ensure_ai_running(self.install_root, say)
            except Exception as exc:
                error = str(exc)
                self.window.after(0, lambda: self.fail_start(error))
                return
            self.window.after(0, lambda: self._spawn_daemon(main_py, game_path))

        threading.Thread(target=prepare, daemon=True).start()

    def _spawn_daemon(self, main_py: Path, game_path: Path) -> None:
        try:
            private = sentient_oneclick.runtime_python() if sentient_oneclick else None
            python_exe = private or Path(sys.executable)
            if python_exe.name.lower() == "pythonw.exe" and (python_exe.parent / "python.exe").is_file():
                python_exe = python_exe.parent / "python.exe"
            flags = sentient_oneclick.PY_FLAGS if private else []
            self.daemon = subprocess.Popen(
                [str(python_exe), *flags, "-B", str(main_py)],
                cwd=str(self.install_root),
                creationflags=CREATE_NO_WINDOW,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            self.fail_start(f"Could not start AI daemon:\n{exc}")
            return

        self.status.set("Starting Sentient AI Daemon…")
        self._wait_for_daemon(game_path)

    def _wait_for_daemon(self, game_path: Path, started_at: float | None = None) -> None:
        if started_at is None:
            started_at = time.time()
        if self.daemon is None or self.daemon.poll() is not None:
            self.fail_start("The AI daemon stopped before becoming ready. Check daemon_debug.log.")
            return
        ready_path = self.install_root / READY_PATH_NAME
        try:
            if ready_path.is_file() and ready_path.stat().st_mtime >= started_at:
                ready = json.loads(ready_path.read_text(encoding="utf-8"))
                if ready.get("pid") == self.daemon.pid and ready.get("contract") == "sentient_fallout3.daemon_ready.v1":
                    if self.open_panel.get():
                        webbrowser.open(str(ready.get("web_panel_url") or "http://127.0.0.1:50008"))
                    self._start_game(game_path)
                    return
        except (OSError, ValueError):
            pass
        if time.time() - started_at > 45:
            self.fail_start("The AI daemon did not become ready within 45 seconds. Check daemon_debug.log.")
            return
        self.window.after(250, lambda: self._wait_for_daemon(game_path, started_at))

    def _start_game(self, game_path: Path) -> None:
        if sentient_oneclick is not None:
            try:
                cfg = sentient_oneclick.GAMES[GAME_KEY]
                said = sentient_oneclick.launch_game(cfg, self.install_root, SCRIPT_ROOT)
            except Exception as exc:
                self.fail_start(f"Fallout 3 could not start: {exc}")
                return
            self.status.set(said + " Close this window when you are done to stop the AI.")
            return
        try:
            self.game = subprocess.Popen([str(game_path)], cwd=str(game_path.parent))
        except OSError as exc:
            self.fail_start(f"Could not start {game_path.name}: {exc}")
            return
        self.status.set(f"AI ready. Launched {game_path.name}. Close the game to stop Sentient.")
        self.window.after(500, self._poll_game)

    def _poll_game(self) -> None:
        if self.game is not None and self.game.poll() is None:
            self.window.after(500, self._poll_game)
            return
        self.stop_daemon()
        self.status.set("Fallout 3 exited. Sentient AI Daemon stopped.")
        self.start_button.configure(state="normal")

    def fail_start(self, message: str) -> None:
        self.stop_daemon()
        self.status.set(message)
        self.start_button.configure(state="normal")
        messagebox.showerror("Sentient DC", message)

    def stop_daemon(self) -> None:
        if self.daemon is not None and self.daemon.poll() is None:
            try:
                self.daemon.terminate()
                self.daemon.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    self.daemon.kill()
                except OSError:
                    pass
        self.daemon = None

    def close(self) -> None:
        if self.game is not None and self.game.poll() is None:
            if not messagebox.askyesno(
                "Sentient DC",
                "Fallout 3 appears to still be running. Stop the AI daemon and close this launcher?",
            ):
                return
        self.stop_daemon()
        self.window.destroy()


if __name__ == "__main__":
    app = tk.Tk()
    LauncherWindow(app)
    app.mainloop()
