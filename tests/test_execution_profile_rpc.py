"""Проверить клиент рабочего профиля без внешней сети, секретов и модели."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from messenger_worksheets import codex_rpc
from messenger_worksheets.thread_workspace import ThreadScope, ThreadWorkspace


ENDPOINT = "https://127.0.0.1:8445/v1/codex-worksheet-jobs"
SCOPE = ThreadScope("0/0/11111111-1111-4111-8111-111111111111", 1797587891742209)
METADATA = {"model": "test-model", "reasoning_effort": "high", "mode": "sandbox_admin", "task_supported": True}


class ExecutionProfileRpcTest(unittest.TestCase):
    def test_request_uses_bounded_post_and_validated_scope(self):
        """Передать только scope, тот же transport profile и трёхсекундный timeout."""
        result = {**METADATA, "workdir": "/srv/worker/threads/test"}
        with patch.object(codex_rpc, "control_request", return_value=result) as request:
            self.assertEqual(codex_rpc.worker_execution_profile(ENDPOINT, SCOPE.encode(),
                             transport_token="fixture-only", ca_file="/fixture/ca.crt"), result)
        request.assert_called_once_with(ENDPOINT, "/execution-profile", method="POST", body={"thread": SCOPE.encode()},
                                        transport_token="fixture-only", ca_file="/fixture/ca.crt", timeout=3)

    def test_unknown_paths_and_extra_fields_are_rejected_before_display(self):
        """Не принять произвольные пути или лишние конфигурационные поля worker."""
        for result in ({**METADATA, "workdir": "/srv/../private"},
                       {**METADATA, "workdir": "/srv/`bad`"},
                       {**METADATA, "workdir": "/srv/worker", "token": "PRIVATE_FIXTURE"},
                       {**METADATA},
                       {**METADATA, "mode": "responses_direct", "workdir": "/srv/service-cwd"}):
            with self.subTest(result=result), patch.object(codex_rpc, "control_request", return_value=result):
                with self.assertRaises(ValueError):
                    codex_rpc.worker_execution_profile(ENDPOINT, SCOPE.encode())

    def test_invalid_scope_is_rejected_without_transport(self):
        """Произвольный path и неверный chat ID не вызывают даже metadata RPC."""
        for scope in ({**SCOPE.encode(), "path": "/tmp"}, {**SCOPE.encode(), "chat_id": "../other"}):
            with self.subTest(scope=scope), patch.object(codex_rpc, "control_request") as request:
                with self.assertRaises(ValueError):
                    codex_rpc.worker_execution_profile(ENDPOINT, scope)
                request.assert_not_called()

    def test_only_old_endpoint_404_allows_capabilities_fallback(self):
        """Старый worker сохраняет модельные metadata; неизвестный cwd не угадывается."""
        missing = HTTPError(ENDPOINT, 404, "fixture", {}, None)
        with patch.object(codex_rpc, "control_request", side_effect=[missing, METADATA]) as request:
            result = codex_rpc.worker_execution_profile(ENDPOINT, SCOPE.encode())
            self.assertEqual(result, {**METADATA, "workdir": None})
            self.assertEqual(request.call_args_list[1].args[1], "/capabilities")
        for status in (401, 403, 503):
            with self.subTest(status=status), patch.object(codex_rpc, "control_request",
                    side_effect=HTTPError(ENDPOINT, status, "fixture", {}, None)) as request:
                with self.assertRaises(HTTPError):
                    codex_rpc.worker_execution_profile(ENDPOINT, SCOPE.encode())
                self.assertEqual(request.call_count, 1)

    def test_effective_profile_matches_real_workspace_and_api_has_no_cwd(self):
        """Server metadata совпадают с фактическим root и не создают каталог заранее."""
        with tempfile.TemporaryDirectory() as directory, patch.object(codex_rpc, "effective_capabilities", return_value=METADATA):
            state = Path(directory)
            result = codex_rpc.effective_execution_profile(SCOPE, state)
            self.assertEqual(list(state.iterdir()), [])
            self.assertEqual(result["workdir"], str(ThreadWorkspace(state, SCOPE).root))
        with patch.object(codex_rpc, "effective_capabilities", return_value={**METADATA, "mode": "responses_direct"}):
            self.assertIsNone(codex_rpc.effective_execution_profile(SCOPE, Path("/fixture/not-created"))["workdir"])


if __name__ == "__main__":
    unittest.main()
