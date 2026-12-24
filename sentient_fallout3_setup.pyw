"""Nexus-safe pure-Python setup helper for Sentient DC.

Uses Python standard-library tkinter only (zero .NET 8 dependency). Preserves
user `.env`, saves/worlds, logs, and existing FOSE runtime config files while
checking Fallout 3 + FOSE prerequisites and writing `.sentient_launcher.json`.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import sentient_components

try:
    import sentient_oneclick
except ImportError:  # an older download without the one-click kit
    sentient_oneclick = None


PACKAGE_ROOT = Path(__file__).resolve().parent
CONFIG_NAME = ".sentient_launcher.json"
GAME_KEY = "fallout3"
PRESERVE_RELATIVE = {
    Path(".env"),
    Path(".env.txt"),
    Path(".sentient_launcher.json"),
    Path("daemon_ready.json"),
    Path("daemon_debug.log"),
    Path("daemon_debug.log.old"),
    Path("Fallout3AIChat.log"),
    Path("supervisor_debug.log"),
    Path("supervisor_status.json"),
    Path("Data/FOSE/Plugins/Sentient/pending_chat.json"),
    Path("Data/FOSE/Plugins/Sentient/config/gameplay.json"),
    Path("Data/FOSE/Plugins/Sentient/config/hotkeys.json"),
}


def release_files() -> list[Path]:
    """Return only files shipped in release_manifest.json (fallback safe core list)."""
    manifest = PACKAGE_ROOT / "release_manifest.json"
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        entries = payload.get("files", [])
        result: list[Path] = []
        for entry in entries:
            relative = Path(str(entry))
            if relative.is_absolute() or ".." in relative.parts:
                continue
            result.append(relative)
        if result:
            # The generator excludes the manifest itself from its files array.
            # A clean destination still needs the manifest for subsequent setup/updates.
            if not any(path.as_posix().casefold() == "release_manifest.json" for path in result):
                result.append(Path("release_manifest.json"))
            return result
    except (OSError, ValueError, AttributeError):
        pass
    return [
        Path("main.py"),
        Path("game_ipc.py"),
        Path("game_memory.py"),
        Path("prompt_generator.py"),
        Path("voice_adapter.py"),
        Path("fo3_lip.py"),
        Path("env_template.txt"),
        Path("README_NEXUS.txt"),
        Path("FO3_SENTIENT_PARITY.md"),
        Path("sentient_fallout3_setup.pyw"),
        Path("sentient_fallout3_launcher.pyw"),
    ]


def default_game_root() -> Path:
    """Detect Fallout 3 root folder if the archive was unpacked nearby."""
    for candidate in (PACKAGE_ROOT, PACKAGE_ROOT.parent, PACKAGE_ROOT.parent.parent):
        if (candidate / "Fallout3.exe").is_file() or (candidate / "Data").is_dir():
            return candidate
    return PACKAGE_ROOT


def check_prerequisites(game_root: Path) -> list[tuple[str, bool, str]]:
    """Return status tuples for required Fallout 3 / FOSE / Sentient files."""
    checks = [
        ("Fallout3.exe (1.7.0.3 GOG/Downgraded Steam)", (game_root / "Fallout3.exe").is_file(), str(game_root / "Fallout3.exe")),
        ("fose_loader.exe (FOSE 1.2.2 b2 / 1.3)", (game_root / "fose_loader.exe").is_file(), str(game_root / "fose_loader.exe")),
        ("Data\\Sentient.esp", (game_root / "Data" / "Sentient.esp").is_file(), str(game_root / "Data" / "Sentient.esp")),
        ("Data\\FOSE\\Plugins\\Fallout3AIChat.dll", (game_root / "Data" / "FOSE" / "Plugins" / "Fallout3AIChat.dll").is_file(), str(game_root / "Data" / "FOSE" / "Plugins" / "Fallout3AIChat.dll")),
    ]
    return checks


def copy_package(destination: Path) -> tuple[int, int]:
    """Copy packaged Sentient files into destination while preserving user state."""
    destination.mkdir(parents=True, exist_ok=True)
    copied = 0
    preserved = 0
    for relative in release_files():
        source = PACKAGE_ROOT / relative
        if not source.is_file() and relative.parts and relative.parts[0].lower() == "data":
            # Mod Organizer 2 / Vortex install Data\ files at the mod's root. The mod manager keeps serving the
            # plugin DLL and Sentient.esp; only the lore files Python reads must also exist in the real Data folder.
            if relative.suffix.lower() in (".dll", ".esp"):
                continue
            source = PACKAGE_ROOT.joinpath(*relative.parts[1:])
        if not source.is_file():
            continue
        if relative.parts and relative.parts[0].lower() == "fomod":
            continue
        if relative.as_posix().lower() == "release_manifest.json":
            target = destination / relative
            if source.resolve() == target.resolve():
                continue
        target = destination / relative
        if source.resolve() == target.resolve():
            continue
        if relative in PRESERVE_RELATIVE and target.exists():
            preserved += 1
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        copied += 1
    return copied, preserved


def _update_env_file(
    destination: Path,
    *,
    provider: str,
    local_url: str,
    local_model: str,
    api_key: str,
    theme: str,
) -> None:
    env_path = destination / ".env"
    template_path = destination / "env_template.txt"
    if not env_path.exists() and template_path.is_file():
        shutil.copyfile(template_path, env_path)
    if not env_path.exists():
        env_path.write_text("", encoding="utf-8")

    updates = {
        "API_PROVIDER": provider.strip().lower() or "local",
        "PIPBOY_THEME": theme.strip().lower() or "green",
    }
    if updates["API_PROVIDER"] == "local":
        if local_url.strip():
            updates["LOCAL_LLM_URL"] = local_url.strip()
        if local_model.strip():
            updates["LOCAL_LLM_MODEL"] = local_model.strip()
    elif api_key.strip():
        if updates["API_PROVIDER"] == "gemini":
            updates["GEMINI_API_KEY"] = api_key.strip()
        elif updates["API_PROVIDER"] == "openrouter":
            updates["OPENROUTER_API_KEY"] = api_key.strip()

    lines = env_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    seen: set[str] = set()
    out_lines: list[str] = []
    for line in lines:
        raw = line.strip()
        check = raw.lstrip("#").strip() if raw.startswith("#") else raw
        key, sep, _ = check.partition("=")
        k = key.strip()
        if sep and k in updates and k not in seen:
            out_lines.append(f"{k}={updates[k]}")
            seen.add(k)
        elif raw.startswith("#") or not sep:
            out_lines.append(line)
        else:
            out_lines.append(line)
    for k, v in updates.items():
        if k not in seen:
            out_lines.append(f"{k}={v}")
    env_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")

    try:
        import sys
        if str(destination) not in sys.path:
            sys.path.insert(0, str(destination))
        from sentient_core import gameplay
        gameplay.write_engine_config(destination / "Data" / "FOSE" / "Plugins" / "Sentient" / "config", env_path=env_path)
    except Exception:
        pass


def write_launcher_config(destination: Path, launch_exe: str, provider: str) -> None:
    payload = {
        "install_root": str(destination),
        "launch_exe": launch_exe,
        "provider": provider,
    }
    (destination / CONFIG_NAME).write_text(
        json.dumps(payload, indent=2) + "\n", encoding="utf-8"
    )


class SetupWindow:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Sentient DC Setup")
        self.root.resizable(False, False)

        detected = default_game_root()
        self.destination = tk.StringVar(value=str(detected))
        self.launch_exe = tk.StringVar(value=str(detected / "fose_loader.exe") if (detected / "fose_loader.exe").is_file() else "")
        self.provider = tk.StringVar(value="local")
        self.local_url = tk.StringVar(value="http://127.0.0.1:1234/v1")
        self.local_model = tk.StringVar(value="google/gemma-4-12b-qat")
        self.api_key = tk.StringVar(value="")
        self.theme = tk.StringVar(value="green")
        self.status = tk.StringVar(value="Verify your Fallout 3 directory and AI provider, then click Save & Prepare.")
        self.prereq_text = tk.StringVar(value="")

        frame = ttk.Frame(root, padding=16)
        frame.grid(sticky="nsew")
        ttk.Label(frame, text="Sentient DC — Setup", font=("Segoe UI", 15, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w"
        )
        ttk.Label(
            frame,
            text="Requires Fallout 3 1.7.0.3 (GOG or Steam Anniversary-downgraded) + FOSE 1.2.2 b2 / 1.3. Preserves saves and existing .env settings.",
            wraplength=540,
        ).grid(row=1, column=0, columnspan=3, pady=(4, 12), sticky="w")

        ttk.Label(frame, text="Fallout 3 folder:").grid(row=2, column=0, sticky="w")
        ttk.Entry(frame, textvariable=self.destination, width=60).grid(row=3, column=0, columnspan=2, sticky="ew")
        ttk.Button(frame, text="Browse…", command=self.browse_destination).grid(row=3, column=2, padx=(8, 0))

        ttk.Label(frame, text="Launch executable (fose_loader.exe or ModOrganizer.exe):").grid(row=4, column=0, columnspan=3, pady=(10, 2), sticky="w")
        ttk.Entry(frame, textvariable=self.launch_exe, width=60).grid(row=5, column=0, columnspan=2, sticky="ew")
        ttk.Button(frame, text="Browse…", command=self.browse_launcher).grid(row=5, column=2, padx=(8, 0))

        ttk.Label(frame, textvariable=self.prereq_text, wraplength=540, justify="left").grid(
            row=6, column=0, columnspan=3, pady=(10, 6), sticky="w"
        )

        ttk.Label(frame, text="AI Model Provider:").grid(row=7, column=0, pady=(8, 2), sticky="w")
        prov_row = ttk.Frame(frame)
        prov_row.grid(row=8, column=0, columnspan=3, sticky="w")
        ttk.Radiobutton(prov_row, text="Local (LM Studio)", variable=self.provider, value="local", command=self._refresh_provider).pack(side="left", padx=(0, 12))
        ttk.Radiobutton(prov_row, text="Google Gemini", variable=self.provider, value="gemini", command=self._refresh_provider).pack(side="left", padx=(0, 12))
        ttk.Radiobutton(prov_row, text="OpenRouter", variable=self.provider, value="openrouter", command=self._refresh_provider).pack(side="left")

        self.local_lbl = ttk.Label(frame, text="Local LLM URL / Model:")
        self.local_lbl.grid(row=9, column=0, pady=(8, 2), sticky="w")
        self.url_entry = ttk.Entry(frame, textvariable=self.local_url, width=28)
        self.url_entry.grid(row=10, column=0, sticky="ew", padx=(0, 6))
        self.model_entry = ttk.Entry(frame, textvariable=self.local_model, width=28)
        self.model_entry.grid(row=10, column=1, columnspan=2, sticky="ew")

        self.key_lbl = ttk.Label(frame, text="Cloud API Key (optional, saved locally in .env):")
        self.key_lbl.grid(row=11, column=0, columnspan=3, pady=(8, 2), sticky="w")
        self.key_entry = ttk.Entry(frame, textvariable=self.api_key, width=60, show="*")
        self.key_entry.grid(row=12, column=0, columnspan=3, sticky="ew")

        theme_row = ttk.Frame(frame)
        theme_row.grid(row=13, column=0, columnspan=3, pady=(10, 0), sticky="w")
        ttk.Label(theme_row, text="Pip-Boy Control Panel Phosphor:").pack(side="left", padx=(0, 10))
        ttk.Radiobutton(theme_row, text="Amber", variable=self.theme, value="amber").pack(side="left", padx=(0, 10))
        ttk.Radiobutton(theme_row, text="Green", variable=self.theme, value="green").pack(side="left")

        self.parts = sentient_components.ComponentsPanel(frame, row=14)
        ttk.Label(frame, textvariable=self.status, wraplength=540).grid(
            row=15, column=0, columnspan=3, pady=(14, 10), sticky="w"
        )
        self.install_button = ttk.Button(frame, text="Install everything", command=self.install)
        self.install_button.grid(row=16, column=0, columnspan=3, sticky="ew")

        self._refresh_checks()
        self._refresh_provider()

    def _refresh_checks(self) -> None:
        dest = Path(self.destination.get().strip() or PACKAGE_ROOT)
        lines = ["Prerequisite check:"]
        for label, ok, _ in check_prerequisites(dest):
            lines.append(f"  [{'OK' if ok else 'MISSING'}] {label}")
        self.prereq_text.set("\n".join(lines))

    def _refresh_provider(self) -> None:
        is_local = self.provider.get() == "local"
        self.url_entry.configure(state="normal" if is_local else "disabled")
        self.model_entry.configure(state="normal" if is_local else "disabled")
        self.key_entry.configure(state="disabled" if is_local else "normal")

    def browse_destination(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.destination.get() or str(PACKAGE_ROOT))
        if chosen:
            self.destination.set(chosen)
            fose = Path(chosen) / "fose_loader.exe"
            if fose.is_file() and not self.launch_exe.get().strip():
                self.launch_exe.set(str(fose))
            self._refresh_checks()

    def browse_launcher(self) -> None:
        chosen = filedialog.askopenfilename(
            title="Select fose_loader.exe or ModOrganizer.exe",
            filetypes=[("Executables", "*.exe"), ("All files", "*.*")],
        )
        if chosen:
            self.launch_exe.set(chosen)

    def install(self) -> None:
        destination = Path(self.destination.get().strip().strip('"')).expanduser()
        if not destination:
            messagebox.showerror("Sentient DC", "Choose a Fallout 3 folder first.")
            return
        if not (destination / "Fallout3.exe").is_file():
            if not messagebox.askyesno(
                "Check Fallout 3 folder",
                "Fallout3.exe was not found in the selected folder. Continue anyway?",
            ):
                return
        try:
            copied, preserved = copy_package(destination)
            _update_env_file(
                destination,
                provider=self.provider.get(),
                local_url=self.local_url.get(),
                local_model=self.local_model.get(),
                api_key=self.api_key.get(),
                theme=self.theme.get(),
            )
            launch_exe = self.launch_exe.get().strip() or str(destination / "fose_loader.exe")
            write_launcher_config(destination, launch_exe, self.provider.get())
        except OSError as exc:
            messagebox.showerror("Setup failed", str(exc))
            return

        self._refresh_checks()
        self.status.set(f"Files ready: {copied} updated, {preserved} preserved. Installing the ticked parts...")
        self.install_button.configure(state="disabled")
        if sentient_oneclick is not None:
            try:
                sentient_oneclick.unpack_runtime(PACKAGE_ROOT, self.parts.log)
            except (OSError, ValueError) as exc:
                self.parts.log(f"The private Python could not be unpacked: {exc}")

        def finished(failed: list[str]) -> None:
            self.install_button.configure(state="normal")
            note = f" These parts failed and can be retried: {', '.join(failed)}." if failed else ""
            done = f"Ready: {copied} updated, {preserved} preserved. Config written to .env & {CONFIG_NAME}."
            if sentient_oneclick is not None:
                cfg = sentient_oneclick.GAMES[GAME_KEY]
                shortcut = ""
                try:
                    sentient_oneclick.play_shortcut(cfg, destination)
                    try:
                        sentient_oneclick.install_mo2_startup(destination, PACKAGE_ROOT, self.parts.log)
                    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                        self.parts.log(f"MO2 startup setup: {exc}")
                    shortcut = f" Your desktop now has 'Play {cfg['title']}'."
                except Exception as exc:
                    self.parts.log(f"Desktop shortcut: {exc}")
                problems = sentient_oneclick.install_checks(cfg, destination, PACKAGE_ROOT)
                self.status.set(f"{done}{note}{shortcut}")
                if problems:
                    messagebox.showwarning("Almost there", "Fix these, then play:\n\n- " + "\n- ".join(problems))
                    return
                if messagebox.askyesno(f"{cfg['title']} is ready",
                                       f"Everything is installed.{shortcut}\n\nPlay now? (starts LM Studio, the AI and the game)"):
                    pythonw = sentient_oneclick.runtime_python(windowed=True)
                    launcher = destination / cfg["launcher"]
                    if pythonw and launcher.is_file():
                        subprocess.Popen([str(pythonw), *sentient_oneclick.PY_FLAGS, str(launcher), "--play"], cwd=str(destination))
                        self.root.destroy()
                return
            self.status.set(f"Ready: {copied} updated, {preserved} preserved. Config written to .env & {CONFIG_NAME}.{note}")
            if messagebox.askyesno("Sentient DC is ready", "Setup complete. Open the Sentient DC launcher now?"):
                launcher = destination / "sentient_fallout3_launcher.pyw"
                if launcher.is_file():
                    os.startfile(str(launcher))

        self.parts.run(destination, finished)


if __name__ == "__main__":
    app = tk.Tk()
    SetupWindow(app)
    app.mainloop()
