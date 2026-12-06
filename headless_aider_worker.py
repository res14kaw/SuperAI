"""Isolated entry point for producing a local Workbench edit proposal."""

import importlib
import json
import os
import sys
from pathlib import Path
from weakref import WeakSet


def _restrict_process() -> None:
    scratch = Path.cwd().resolve()
    mutations = {"os.remove", "os.rmdir", "os.mkdir", "os.chmod", "os.utime", "os.truncate"}
    process_events = {"subprocess.Popen", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.startfile"}
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
    ollama = ("127.0.0.1", 11434)
    wakeup_sockets = WeakSet()

    def check_path(path) -> None:
        if not isinstance(path, int) and not Path(os.fsdecode(path)).resolve().is_relative_to(scratch):
            raise PermissionError("Aider writes are restricted to the staging directory.")

    def audit(event: str, args: tuple) -> None:
        if event in process_events or event in {"os.chdir", "os.link", "os.symlink", "socket.sendto"}:
            raise PermissionError("This operation is disabled in the Workbench.")
        if event == "open" and args[2] & write_flags:
            check_path(args[0])
        if event in mutations:
            check_path(args[0])
        if event == "os.rename":
            check_path(args[0])
            check_path(args[1])
        if event == "socket.getaddrinfo" and (args[0], args[1]) != ollama:
            raise PermissionError("Only local Ollama is available in the Workbench.")
        if event in {"socket.gethostbyname", "socket.gethostbyaddr"} and args[0] not in {"localhost", ollama[0]}:
            raise PermissionError("Only local Ollama is available in the Workbench.")
        if event == "socket.bind":
            # Windows event loops create a paired wake-up connection on a fresh local port.
            if args[1] != (ollama[0], 0):
                raise PermissionError("Listening on this address is disabled in the Workbench.")
            wakeup_sockets.add(args[0])
        if (event == "socket.connect" and args[1] != ollama
                and not any(sock.fileno() >= 0 and sock.getsockname() == args[1] for sock in wakeup_sockets)):
            raise PermissionError("Only local Ollama is available in the Workbench.")

    sys.addaudithook(audit)


def main() -> None:
    request = json.load(sys.stdin)
    files = {Path("files", name).resolve() for name in request["files"]}
    missing_file = str(Path.cwd() / "unselected")
    _restrict_process()
    models = importlib.import_module("aider.models")
    whole_file_coder = importlib.import_module("aider.coders.wholefile_coder").WholeFileCoder
    base_io = importlib.import_module("aider.io").InputOutput

    class StagedIO(base_io):
        def read_text(self, filename, silent=False):
            if Path(filename) not in files:
                return None
            return super().read_text(filename, silent)

        def write_text(self, filename, content):
            if Path(filename) not in files:
                raise PermissionError("Select this workspace file before requesting an edit.")
            return super().write_text(filename, content)

    class StagedCoder(whole_file_coder):
        def abs_root_path(self, path):
            candidate = Path(self.root) / path
            return str(candidate) if candidate in files else missing_file

        def allowed_to_edit(self, path):
            return (Path(self.root) / path) in files

    name = "ollama_chat/" + request["model"]
    models.model_info_manager.local_model_metadata[name] = {
        "max_input_tokens": request["context"],
        "litellm_provider": "ollama_chat",
        "input_cost_per_token": 0,
        "output_cost_per_token": 0,
    }
    model = models.Model(name, weak_model=False, editor_model=False)
    model.weak_model = model
    model.extra_params = {**(model.extra_params or {}), "num_ctx": request["context"]}
    io = StagedIO(
        yes=False, pretty=False, fancy_input=False, encoding="utf-8",
        input_history_file=None, chat_history_file=None, notifications=False,
    )
    coder = StagedCoder(
        main_model=model, io=io, fnames=sorted(map(str, files)), use_git=False,
        stream=False, auto_commits=False, dirty_commits=False, map_tokens=0, auto_lint=False,
        auto_test=False, suggest_shell_commands=False, detect_urls=False,
    )
    coder.run(with_message=request["instruction"], preproc=False)


if __name__ == "__main__":
    main()
