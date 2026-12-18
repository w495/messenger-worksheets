"""Проверить сохранение рабочего треда от gateway до следующего хода Codex."""

from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import URLError
import uuid

from messenger_worksheets import codex_rpc, codex_worker
from messenger_worksheets.thread_workspace import ThreadScope, ThreadWorkspace


CHAT = "0/0/11111111-1111-4111-8111-111111111111"
ROOT_STAMP = 1797587891742209


def finished(argv, text="Ответ готов."):
    """Вернуть искусственный успешный поток Codex без обращения к модели."""
    events = [
        {"type": "thread.started", "thread_id": str(uuid.uuid4())},
        {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
        {"type": "turn.completed"},
    ]
    return subprocess.CompletedProcess(argv, 0, "\n".join(json.dumps(row) for row in events), "")


def material(name, content):
    """Создать пакет материала с искусственными bytes и проверяемым SHA-256."""
    return {"name": name, "original_name": name, "digest": hashlib.sha256(content).hexdigest(),
            "data": base64.b64encode(content).decode()}


class WorkerWorkspaceFlowTest(unittest.TestCase):
    def request(self, text="Продолжи работу", **fields):
        """Создать запрос реального треда с необязательными дополнительными данными."""
        return codex_worker.Request.decode({
            "text": text, "task": True, "session": None, "images": [],
            "thread": ThreadScope(CHAT, ROOT_STAMP).encode(), **fields,
        })

    def test_followup_reuses_sources_work_and_previous_outputs(self):
        """Второй ход видит исходник, промежуточный файл и результат первого.

        Папка out каждого хода отдельная: старые вложения не отправляются
        автоматически повторно. Рабочий cwd при этом остаётся одним и тем же.
        """
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            scope = ThreadScope(CHAT, ROOT_STAMP)
            store = ThreadWorkspace(state, scope)
            transcript = json.dumps({"stamp": ROOT_STAMP, "role": "user", "text": "Исходное задание"}, ensure_ascii=False) + "\n"
            with store.locked():
                store.sync([material("original.pdf", b"%PDF-original")], transcript)
            first, second = str(uuid.uuid4()), str(uuid.uuid4())
            workspaces = []

            def invoke(argv, *, workspace, text, **kwargs):
                """Имитировать инструменты, проверив весь материал непосредственно в cwd."""
                workspaces.append(workspace)
                self.assertEqual((workspace / "input/history/original.pdf").read_bytes(), b"%PDF-original")
                self.assertIn("Исходное задание", (workspace / "input/conversation.jsonl").read_text())
                self.assertIn("input/materials.json", text)
                output = workspace / "turns" / (first if len(workspaces) == 1 else second) / "out"
                instructions = next(item for item in argv if item.startswith("developer_instructions="))
                self.assertIn(str(output), instructions)
                if len(workspaces) == 1:
                    (workspace / "working.txt").write_text("Промежуточный результат")
                    (output / "first.txt").write_text("one")
                else:
                    self.assertTrue((workspace / "working.txt").is_file())
                    self.assertEqual((workspace / "turns" / first / "out/first.txt").read_text(), "one")
                    (output / "second.txt").write_text("two")
                return finished(argv)

            with patch.dict(os.environ, {"WORKSHEET_CODEX_PROVIDER": "sandbox_admin", "WORKSHEET_CODEX_BINARY": "/bin/true"}, clear=True), \
                    patch.object(codex_worker, "run_codex_process", side_effect=invoke):
                first_result = codex_worker.execute(self.request(), state, first)
                second_result = codex_worker.execute(self.request("Пришли следующий файл"), state, second)
            self.assertEqual(workspaces, [store.root, store.root])
            self.assertEqual([row["name"] for row in first_result["files"]], ["first.txt"])
            self.assertEqual([row["name"] for row in second_result["files"]], ["second.txt"])
            self.assertTrue((store.root / "working.txt").exists())

    def test_failure_preserves_work_and_reports_undelivered_large_files(self):
        """Ошибка процесса не стирает работу, а лимит вложений явно отражается в ответе."""
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            scope = ThreadScope(CHAT, ROOT_STAMP)
            store = ThreadWorkspace(state, scope)
            job_id = str(uuid.uuid4())

            def fail(argv, *, workspace, **kwargs):
                """Оставить промежуточный файл перед отказом модели."""
                (workspace / "recover.txt").write_text("recoverable")
                raise subprocess.TimeoutExpired(argv, 1)

            with patch.dict(os.environ, {"WORKSHEET_CODEX_PROVIDER": "sandbox_admin", "WORKSHEET_CODEX_BINARY": "/bin/true"}, clear=True), \
                    patch.object(codex_worker, "run_codex_process", side_effect=fail):
                with self.assertRaises(subprocess.TimeoutExpired):
                    codex_worker.execute(self.request(), state, job_id)
            self.assertEqual((store.root / "recover.txt").read_text(), "recoverable")
            next_job = str(uuid.uuid4())

            def oversized(argv, *, workspace, **kwargs):
                """Создать два файла, вместе превышающих уменьшенную тестовую квоту."""
                output = workspace / "turns" / next_job / "out"
                (output / "a.txt").write_bytes(b"a" * 8)
                (output / "b.txt").write_bytes(b"b" * 8)
                return finished(argv)

            with patch.dict(os.environ, {"WORKSHEET_CODEX_PROVIDER": "sandbox_admin", "WORKSHEET_CODEX_BINARY": "/bin/true"}, clear=True), \
                    patch.object(codex_worker, "run_codex_process", side_effect=oversized), \
                    patch.object(codex_worker, "MAX_RESULT_BYTES", 10):
                result = codex_worker.execute(self.request(), state, next_job)
            self.assertEqual(len(result["files"]), 1)
            self.assertIn("Часть подготовленных файлов не отправлена", result["text"])
            self.assertEqual((store.root / "turns" / next_job / "out/b.txt").stat().st_size, 8)

    def test_missing_old_materials_are_visible_as_data_and_strictly_validated(self):
        """Не скрывать от модели ошибки прежних вложений и не принимать свободный stderr."""
        error = {"stamp": ROOT_STAMP, "code": "material_download_failed", "attempts": 3}
        request = self.request(material_errors=[error])
        prompt = codex_worker.context_prompt(request, None)
        self.assertIn("Некоторые прежние вложения не удалось загрузить", prompt)
        self.assertIn("material_download_failed", prompt)
        for invalid in ([{**error, "code": "unsafe\nraw failure"}], [{**error, "attempts": 4}], [error] * 129):
            with self.subTest(invalid=invalid[:1]), self.assertRaises(ValueError):
                self.request(material_errors=invalid)


class WorkspaceRpcFlowTest(unittest.TestCase):
    @contextmanager
    def server(self, state, *, occupied=False):
        """Запустить локальный HTTP-handler с искусственным токеном и временным state.

        В тесте проверяется только HTTP-обработчик. Production оборачивает его
        в TLS, а клиентская проверка HTTPS выполняется отдельно.
        """
        with patch.dict(os.environ, {codex_rpc.TRANSPORT_KEY: "test-only-token", "STATE_DIRECTORY": str(state)}):
            with codex_rpc.BoundedThreadingHTTPServer(("127.0.0.1", 0), codex_rpc.JobHandler, max_concurrent_jobs=4) as server:
                if occupied:
                    for _ in range(4):
                        server.job_slots.acquire(blocking=False)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    yield server.server_address
                finally:
                    server.shutdown()
                    thread.join(timeout=3)

    def post(self, address, payload, authorized=True, endpoint=codex_rpc.WORKSPACE_PATH):
        """Выполнить один loopback-запрос к тестовому endpoint без реальных секретов."""
        connection = HTTPConnection(*address, timeout=5)
        headers = {"Content-Type": "application/json"}
        if authorized:
            headers["Authorization"] = "Bearer test-only-token"
        try:
            connection.request("POST", endpoint, json.dumps(payload).encode(), headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_execution_profile_requires_auth_and_never_uses_slot_or_files(self):
        """Профиль доступен при всех занятых model slots, но только с bearer и строгим scope."""
        from messenger_worksheets.thread_workspace import workspace_path

        scope = ThreadScope(CHAT, ROOT_STAMP, ROOT_STAMP + 100)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            "WORKSHEET_CODEX_PROVIDER": "sandbox_admin", "WORKSHEET_CODEX_MODEL": "test-model",
            "WORKSHEET_CODEX_REASONING_EFFORT": "high",
        }):
            state = Path(directory)
            with self.server(state, occupied=True) as address:
                endpoint = codex_rpc.EXECUTION_PROFILE_PATH
                self.assertEqual(self.post(address, {"thread": scope.encode()}, authorized=False, endpoint=endpoint)[0], 401)
                status, result = self.post(address, {"thread": scope.encode()}, endpoint=endpoint)
                self.assertEqual(status, 200)
                self.assertEqual(result["workdir"], str(workspace_path(state, scope)))
                self.assertEqual(result["model"], "test-model")
                for payload in ({"thread": {**scope.encode(), "path": "/etc"}},
                                {"thread": scope.encode(), "path": "/etc"},
                                {"thread": scope.encode(), "text": "x" * 5000}):
                    self.assertEqual(self.post(address, payload, endpoint=endpoint)[0], 422)
                self.assertEqual(list(state.iterdir()), [])
                with patch.dict(os.environ, {"WORKSHEET_CODEX_PROVIDER": "responses_direct"}):
                    status, result = self.post(address, {"thread": scope.encode()}, endpoint=endpoint)
                    self.assertEqual((status, result["workdir"]), (200, None))
                self.assertEqual(list(state.iterdir()), [])

    def test_sync_inventory_authentication_and_busy_thread(self):
        """Защитить новый endpoint bearer, строгой schema и блокировкой треда."""
        scope = ThreadScope(CHAT, ROOT_STAMP)
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            with self.server(state) as address:
                self.assertEqual(self.post(address, {"thread": scope.encode()}, authorized=False)[0], 401)
                self.assertFalse((state / "threads").exists())
                self.assertEqual(self.post(address, {"thread": scope.encode(), "unexpected": True})[0], 422)
                item = material("input.pdf", b"%PDF-fixture")
                transcript = json.dumps({"role": "user", "text": "Проверь PDF", "stamp": ROOT_STAMP}) + "\n"
                self.assertEqual(self.post(address, {"thread": scope.encode(), "files": [item], "transcript": transcript})[0], 200)
                status, result = self.post(address, {"thread": scope.encode()})
                self.assertEqual(status, 200)
                self.assertEqual(result, {"files": [{"name": item["name"], "digest": item["digest"]}]})
                workspace = ThreadWorkspace(state, scope)
                self.assertEqual((workspace.history / "input.pdf").read_bytes(), b"%PDF-fixture")
                with workspace.locked():
                    self.assertEqual(self.post(address, {"thread": scope.encode()})[0], 423)
                self.assertEqual(self.post(address, {"thread": scope.encode(), "files": [material("../bad", b"bad")]})[0], 422)


class GatewayWorkspaceFlowTest(unittest.TestCase):
    def test_gateway_batches_entire_archive_and_skips_known_bytes(self):
        """Передать более32 прежних материалов, не потеряв PDF или старый исходник.

        Проверяются именно данные финального model RPC: координаты треда
        сохраняются, а файлы не дублируются в ограниченном history_files.
        """
        with patch.dict(os.environ, {"WORKSHEET_MESSENGER_CHAT_ID": CHAT, "WORKSHEET_MESSENGER_EMAIL": "user@example.test"}):
            from messenger_worksheets.cloud_gateway import CloudBridge

        bridge = object.__new__(CloudBridge)
        bridge.messenger = SimpleNamespace(chat=CHAT, download_images=lambda *args: ())
        with tempfile.TemporaryDirectory() as directory:
            materials = []
            for index in range(34):
                path = Path(directory) / f"source-{index}.pdf"
                path.write_bytes(f"original-{index}".encode())
                materials.append({"name": path.name, "original_name": path.name, "path": str(path),
                                  "size": path.stat().st_size, "digest": hashlib.sha256(path.read_bytes()).hexdigest()})
            known = {"files": [{"name": materials[0]["name"], "digest": materials[0]["digest"]}]}
            snapshot = {"messages": [], "files": [], "archive": {"files": materials, "transcript": ""}, "cutoff": 0,
                        "material_errors": [{"stamp": ROOT_STAMP, "code": "material_download_failed", "attempts": 3}]}
            with patch.object(codex_rpc, "workspace_request", return_value=known) as sync, \
                    patch("messenger_worksheets.cloud_gateway.submit", return_value={"text": "ok", "session": None, "files": []}) as submit:
                bridge.transfer(ROOT_STAMP, ROOT_STAMP + 1, {"text": "Продолжи", "media": [], "_thread_context": snapshot},
                                task=True, session=None, worker_url="https://127.0.0.1:8445" + codex_rpc.JOB_PATH)
            batches = [call.kwargs["files"] for call in sync.call_args_list if call.kwargs.get("files")]
            self.assertEqual([len(batch) for batch in batches], [32, 1])
            self.assertEqual({row["name"] for batch in batches for row in batch}, {row["name"] for row in materials[1:]})
            payload = submit.call_args.args[2]
            self.assertEqual(payload["thread"], ThreadScope(CHAT, ROOT_STAMP).encode())
            self.assertEqual(payload["history_files"], [])
            self.assertEqual(payload["material_errors"], snapshot["material_errors"])
            self.assertEqual(sync.call_args_list[-1].kwargs["transcript"], "")
            with patch.object(codex_rpc, "workspace_request", side_effect=URLError("fixture")), \
                    patch("messenger_worksheets.cloud_gateway.submit") as submit:
                with self.assertRaises(URLError):
                    bridge.transfer(ROOT_STAMP, ROOT_STAMP + 2, {"text": "Продолжи", "media": [], "_thread_context": snapshot},
                                    task=True, session=None, worker_url="https://127.0.0.1:8445" + codex_rpc.JOB_PATH)
                submit.assert_not_called()


class DeploymentWorkspaceSmokeTest(unittest.TestCase):
    def test_second_prompt_cannot_guess_source_or_intermediate_nonce(self):
        """Live-smoke проверяет чтение сохранённых данных, не подсказку в prompt.

        Случайный исходник известен только sync-запросу и проверяющему коду.
        Случайное содержимое промежуточного файла задаётся в первом ходе и
        не повторяется в задании второго. Пропущенный файл даёт отказ smoke.
        """
        from deployment import smoke_test_worker

        source, intermediate = b"", b""

        def sync(endpoint, scope, *, files, **kwargs):
            """Сохранить искусственный исходник из фактического sync-запроса."""
            nonlocal source
            source = base64.b64decode(files[0]["data"])
            return {"files": []}

        def submit(endpoint, identifier, job):
            """Вернуть ожидаемые bytes, проверив отсутствие подсказки во втором ходе."""
            nonlocal intermediate
            if not intermediate:
                intermediate = re.search(r"THREAD_WORK_[a-f0-9]{32}", job["text"]).group().encode()
                self.assertNotIn(source.decode(), job["text"])
                name, content = "first.txt", source
            else:
                self.assertNotIn(source.decode(), job["text"])
                self.assertNotIn(intermediate.decode(), job["text"])
                name, content = "second.txt", source + b"\n" + intermediate
            return {"session": None, "files": [{"name": name, "data": base64.b64encode(content).decode()}]}

        with patch.dict(os.environ, {"WORKSHEET_CODEX_WORKER_URL": "https://127.0.0.1" + codex_rpc.JOB_PATH}), \
                patch.object(smoke_test_worker, "workspace_request", side_effect=sync), \
                patch.object(smoke_test_worker, "submit", side_effect=submit):
            smoke_test_worker.smoke_thread_workspace()


if __name__ == "__main__":
    unittest.main()
