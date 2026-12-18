# -*- coding: utf-8 -*-
"""Тесты API-адаптеров WhoSaid без выхода в интернет."""
import json
import threading
import unittest
import urllib.error
import urllib.parse
from io import BytesIO
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import whosaid_ai as ai
import whosaid_providers as providers


REQUESTS: list[dict] = []


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:  # noqa: BLE001
            body = {}
        path = urllib.parse.urlparse(self.path).path
        REQUESTS.append({
            "path": path,
            "query": urllib.parse.urlparse(self.path).query,
            "headers": {key.lower(): value for key, value in self.headers.items()},
            "body": body,
        })
        if "/fail" in path:
            self._json(401, {"error": {"message": "bad key"}})
            return
        if path.endswith("/chat/completions"):
            self._json(200, {"choices": [{"message": {"content": "chat-ok"}}]})
        elif path.endswith("/codex/responses") or path.endswith("/responses"):
            self._sse([
                {"type": "response.output_text.delta", "delta": "resp-"},
                {"type": "response.output_text.delta", "delta": "ok"},
                {"type": "response.completed", "response": {}},
            ])
        elif path.endswith("/v1/messages"):
            self._json(200, {
                "content": [{"type": "text", "text": "anthropic-ok"}],
            })
        elif path.endswith(":generateContent"):
            self._json(200, {
                "candidates": [{
                    "content": {"parts": [{"text": "google-ok"}]},
                }],
            })
        elif path.endswith("/api/chat"):
            self._json(200, {"message": {"content": "ollama-ok"}})
        else:
            self._json(404, {"error": {"message": "not found"}})

    def _json(self, status: int, data: dict) -> None:
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _sse(self, events: list[dict]) -> None:
        lines: list[str] = []
        for event in events:
            lines.append("data: " + json.dumps(event) + "\n\n")
        raw = "".join(lines).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, _format, *_args):
        return


def _messages() -> list[dict]:
    return [
        {"role": "system", "content": "system-text"},
        {"role": "user", "content": "user-text"},
    ]


class ProviderAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = int(cls.server.server_address[1])
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(
            target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self) -> None:
        REQUESTS.clear()

    def test_chat_completions(self) -> None:
        answer = providers.chat("glm-4.7-flash", _messages(), {
            "api": "openai-completions",
            "base_url": self.base + "/v1",
            "api_key": "secret",
            "provider_id": "zai",
            "max_tokens": 321,
        })
        self.assertEqual(answer, "chat-ok")
        request = REQUESTS[-1]
        self.assertEqual(request["path"], "/v1/chat/completions")
        self.assertEqual(request["headers"]["authorization"], "Bearer secret")
        self.assertEqual(request["body"]["max_tokens"], 321)
        self.assertEqual(request["body"]["thinking"], {"type": "disabled"})

    def test_ollama(self) -> None:
        answer = providers.chat("gemma4:12b", _messages(), {
            "api": "ollama",
            "base_url": self.base,
            "api_key": "",
        })
        self.assertEqual(answer, "ollama-ok")
        self.assertEqual(REQUESTS[-1]["path"], "/api/chat")
        self.assertEqual(
            REQUESTS[-1]["body"]["options"]["num_predict"], 8192)

    def test_anthropic_api_key(self) -> None:
        answer = providers.chat("claude-test", _messages(), {
            "api": "anthropic-messages",
            "base_url": self.base,
            "api_key": "key",
            "oauth": False,
        })
        self.assertEqual(answer, "anthropic-ok")
        request = REQUESTS[-1]
        self.assertEqual(request["headers"]["x-api-key"], "key")
        self.assertNotIn("authorization", request["headers"])
        self.assertEqual(
            request["body"]["system"][0]["text"], "system-text")

    def test_google_gemini(self) -> None:
        answer = providers.chat("gemini-test", _messages(), {
            "api": "google-generative-ai",
            "base_url": self.base + "/v1beta",
            "api_key": "google-key",
        })
        self.assertEqual(answer, "google-ok")
        request = REQUESTS[-1]
        self.assertEqual(
            request["path"],
            "/v1beta/models/gemini-test:generateContent")
        # 0.8.7: ключ — заголовком, в адресе его быть не должно.
        self.assertEqual(request["headers"].get("x-goog-api-key"), "google-key")
        self.assertNotIn("google-key", request["query"])
        self.assertEqual(request["body"]["contents"][0]["role"], "user")
        self.assertEqual(
            request["body"]["system_instruction"]["parts"][0]["text"],
            "system-text")

    def test_openai_responses(self) -> None:
        answer = providers.chat("gpt-test", _messages(), {
            "api": "openai-responses",
            "base_url": self.base + "/v1",
            "api_key": "openai-key",
        })
        self.assertEqual(answer, "resp-ok")
        request = REQUESTS[-1]
        self.assertEqual(request["path"], "/v1/responses")
        self.assertEqual(request["body"]["store"], False)
        self.assertEqual(request["body"]["input"][0]["role"], "developer")
        self.assertEqual(request["body"]["input"][1]["role"], "user")
        self.assertEqual(request["headers"]["authorization"], "Bearer openai-key")

    def test_http_error_is_clear(self) -> None:
        with self.assertRaises(providers.ProviderError) as caught:
            providers.chat("m", _messages(), {
                "api": "openai-completions",
                "base_url": self.base + "/fail",
                "api_key": "x",
            })
        self.assertIn("401", str(caught.exception))
        self.assertIn("bad key", str(caught.exception))

    def test_http_429_quota_and_retry_after_are_parsed(self) -> None:
        exc = urllib.error.HTTPError(
            "http://example.test/chat", 429, "Too Many",
            {"Retry-After": "7"},
            BytesIO(b'{"error":{"message":"insufficient_quota"}}'),
        )
        error = providers._http_error(exc)
        self.assertEqual(error.status, 429)
        self.assertEqual(error.retry_after, 7.0)
        self.assertFalse(error.retryable)

    def test_http_429_balance_is_quota(self) -> None:
        exc = urllib.error.HTTPError(
            "http://example.test/chat", 429, "Too Many", {},
            BytesIO(b'{"error":{"message":"Insufficient balance or no '
                    b'resource package. Please recharge."}}'),
        )
        error = providers._http_error(exc)
        self.assertEqual(error.status, 429)
        self.assertFalse(error.retryable)

    def test_ai_chat_uses_provider_settings(self) -> None:
        settings = {
            "api": "openai-completions",
            "base_url": self.base + "/v1",
            "api_key": "secret",
            "provider_id": "openai",
        }
        self.assertEqual(ai.chat("m", "hello", provider_settings=settings),
                         "chat-ok")

    def test_429_is_retried(self) -> None:
        messages: list[str] = []
        with mock.patch.object(
                providers, "_chat_once",
                side_effect=[
                    providers.ProviderError(
                        "API ответил ошибкой 429: limit",
                        status=429, retry_after=0, retryable=True),
                    "ok",
                ]) as chat_once:
            answer = providers.chat(
                "m", _messages(), {"api": "openai-completions"},
                on_retry=messages.append)
        self.assertEqual(answer, "ok")
        self.assertEqual(chat_once.call_count, 2)
        self.assertTrue(any("429" in message for message in messages))

    def test_429_after_retries_has_clear_error(self) -> None:
        error = providers.ProviderError(
            "API ответил ошибкой 429: limit",
            status=429, retry_after=0, retryable=True)
        with mock.patch.object(
                providers, "_chat_once", side_effect=[error, error, error]
        ) as chat_once:
            with self.assertRaises(providers.ProviderError) as caught:
                providers.chat("m", _messages(),
                               {"api": "openai-completions"})
        self.assertEqual(chat_once.call_count, 3)
        text = str(caught.exception)
        self.assertIn("ограничил частоту", text)
        self.assertIn("Автоматические повторы не помогли", text)

    def test_quota_429_is_not_retried(self) -> None:
        error = providers.ProviderError(
            "API ответил ошибкой 429: insufficient_quota",
            status=429, retryable=False)
        with mock.patch.object(
                providers, "_chat_once", side_effect=error) as chat_once:
            with self.assertRaises(providers.ProviderError) as caught:
                providers.chat("m", _messages(),
                               {"api": "openai-completions"})
        self.assertEqual(chat_once.call_count, 1)
        self.assertIn("квота", str(caught.exception))
        self.assertIn("баланс", str(caught.exception))

    def test_401_is_not_retried(self) -> None:
        error = providers.ProviderError(
            "API ответил ошибкой 401: bad key",
            status=401, retryable=False)
        with mock.patch.object(
                providers, "_chat_once", side_effect=error) as chat_once:
            with self.assertRaises(providers.ProviderError) as caught:
                providers.chat("m", _messages(),
                               {"api": "openai-completions"})
        self.assertEqual(chat_once.call_count, 1)
        self.assertIn("Проверьте API-ключ", str(caught.exception))

    def test_cancel_stops_retry_wait(self) -> None:
        event = threading.Event()
        messages: list[str] = []
        error = providers.ProviderError(
            "API ответил ошибкой 429: limit",
            status=429, retry_after=60, retryable=True)

        def on_retry(message: str) -> None:
            messages.append(message)
            event.set()

        with mock.patch.object(
                providers, "_chat_once", side_effect=[error, "ok"]
        ) as chat_once:
            with self.assertRaises(providers.ProviderCancelled):
                providers.chat(
                    "m", _messages(), {"api": "openai-completions"},
                    cancelled=event, on_retry=on_retry)
        self.assertEqual(chat_once.call_count, 1)
        self.assertTrue(messages)

    def test_protocol_routes(self):
        import os
        import tempfile
        from pathlib import Path
        import whosaid_models as models

        with tempfile.TemporaryDirectory() as d, mock.patch.dict(
                os.environ, {
                    "WHOSAID_ZAI_KEY_FILE": str(Path(d) / "absent")
                }):
            s = models.ModelStore(
                settings_path=Path(d) / "s",
                credentials_path=Path(d) / "c")
            for p, root, mid, path in (
                ("openrouter", "/api/v1",
                 "~anthropic/claude-fable-latest",
                 "/api/v1/messages"),
                ("fireworks", "/inference",
                 "accounts/fireworks/models/glm-5p3",
                 "/inference/v1/chat/completions"),
            ):
                with self.subTest(p=p):
                    s.add_catalog_provider(p)
                    s.set_api_key(p, "K")
                    s.update_provider(p, base_url=self.base + root)
                    rt = s.resolve_runtime(p, mid)
                    self.assertEqual(
                        urllib.parse.urlsplit(rt["base_url"]).netloc,
                        urllib.parse.urlsplit(self.base).netloc)
                    providers.chat(mid, _messages(), rt)
                    self.assertEqual(REQUESTS[-1]["path"], path)
                    self.assertEqual(REQUESTS[-1]["body"]["model"], mid)


    def test_body_failure_preserves_first_chunk(self):
        from http.client import IncompleteRead

        src = "а" * 6500 + "\n" + "б" * 6500
        rt = {"api": "openai-completions", "base_url": self.base}

        for exc in (TimeoutError(), IncompleteRead(b"x")):
            with self.subTest(exc=type(exc)):
                first = BytesIO(json.dumps({
                    "choices": [
                        {"message": {"content": "# Тема\nПервый текст"}}
                    ]
                }).encode())
                second = mock.MagicMock()
                second.__enter__.return_value = second
                second.read.side_effect = exc

                with mock.patch.object(
                        providers.urllib.request, "urlopen",
                        side_effect=[first, second]), \
                        self.assertRaises(ai.PartialResult) as cm:
                    ai.process_text(
                        src, "literary", "m", provider_settings=rt)

                second.read.assert_called_once()
                e = cm.exception
                self.assertEqual((e.done, e.total), (1, 2))
                self.assertIn("Первый текст", e.markdown)
    def test_incomplete_responses_stream_is_partial(self):
        def stream(*events):
            body = b"".join(
                b"data: " + json.dumps(event).encode() + b"\n\n"
                for event in events)
            response = BytesIO(body)
            response.headers = {"Content-Type": "text/event-stream"}
            return response

        def delta(text):
            return {
                "type": "response.output_text.delta",
                "delta": text,
            }

        src = "а" * 6500 + "\n" + "б" * 6500
        rt = {"api": "openai-responses", "base_url": self.base}

        for terminal in (
            (),
            ({"type": "response.incomplete",
              "response": {"status": "incomplete"}},),
        ):
            with self.subTest(terminal=terminal):
                first = stream(
                    delta("# Тема\nГотовая часть."),
                    {"type": "response.completed", "response": {}})
                second = stream(delta("Полфра"), *terminal)

                with mock.patch.object(
                        providers.urllib.request, "urlopen",
                        side_effect=[first, second]), \
                        self.assertRaises(ai.PartialResult) as cm:
                    ai.process_text(
                        src, "verbatim", "m", provider_settings=rt)

                self.assertEqual(
                    (cm.exception.done, cm.exception.total), (1, 2))
                self.assertIn("Готовая часть.", cm.exception.markdown)
_R6_RT = {"api": "openai-responses", "base_url": "https://relay.invalid/v1"}


def _response(data):
    stream = BytesIO(json.dumps(data).encode())
    stream.headers = {"Content-Type": "application/json"}
    return stream


def _events(deltas, final):
    lines = []
    for delta in deltas:
        item = delta if isinstance(delta, dict) else {
            "type": "response.output_text.delta", "delta": delta}
        lines.append("{" if delta is None else json.dumps(item))
    lines.append(json.dumps({"type": "response.completed", "response": final}))
    stream = BytesIO("".join("data: " + line + "\n\n" for line in lines).encode())
    stream.headers = {"Content-Type": "text/event-stream"}
    return stream


def _message(*parts):
    return {"type": "message", "role": "assistant", "content": [
        {"type": "output_text", "text": text, "annotations": []} for text in parts
    ]}


def _reply(stream):
    with mock.patch.object(providers.urllib.request, "urlopen", return_value=stream):
        return providers.chat("m", [{"role": "user", "content": "Текст"}], _R6_RT)


def _partial_reply(case, second, reason):
    first = _response({"status": "completed", "output_text": "# Тема\nГотовая часть."})
    src = "а" * 6500 + "\n" + "б" * 6500
    with mock.patch.object(providers.urllib.request, "urlopen",
                           side_effect=[first, second]) as send:
        with case.assertRaises(ai.PartialResult) as err:
            ai.process_text(src, "verbatim", "m", provider_settings=_R6_RT)
    case.assertEqual(send.call_count, 2)
    exc = err.exception
    case.assertEqual((exc.done, exc.total), (1, 2))
    case.assertIn(reason, str(exc))
    case.assertIn("Готовая часть.", exc.markdown)
    case.assertNotIn("Полфра", exc.markdown)
    case.assertNotIn("Второй.", exc.markdown)


class ResponsesOfflineTests(unittest.TestCase):
    def test_json_terminal_status(self):
        for status in ("incomplete", "failed", "cancelled", "in_progress", "queued"):
            with self.subTest(status=status):
                data = {"status": status, "output_text": "Полфра"}
                _partial_reply(self, _response(data), status)
    # ROLLBACK: r4 — new/whosaid_providers.py:288-291

    def test_sse_authoritative_final(self):
        text = "Полная фраза."
        full = {"status": "completed", "output": [_message(text)]}
        for deltas, final in ((["Пол", None, "за."], full), ([], full),
                              (["Полная ", "фраза."], {})):
            with self.subTest(deltas=deltas):
                self.assertEqual(_reply(_events(deltas, final)), text)
    # ROLLBACK: r4 — new/whosaid_providers.py:245,302-303,332-339

    def test_completed_payload_cannot_truncate_deltas(self):
        deltas = ["Первый.\n", "Второй."]
        both = [_message("Первый."), _message("Второй.")]
        for final in ({"output": both[1:]}, {"output": both, "output_text": "Второй."}):
            with self.subTest(final=final):
                _partial_reply(self, _events(deltas, final), "несовпадающих")
        self.assertEqual(_reply(_events(deltas, {"output": both})), "".join(deltas))
        msg = _message("Первый.", "Второй.")
        msg["content"][0]["annotations"] = [
            {"type": "url_citation", "start_index": 0, "end_index": 6,
             "url": "https://example.invalid/", "title": "Источник"}]
        parts = [{"type": "response.output_text.delta", "item_id": "msg_1",
                  "output_index": 0, "content_index": i, "delta": text}
                 for i, text in enumerate(("Первый. ", "Второй."))]
        parts.insert(1, {"type": "response.output_text.annotation.added",
                         "annotation": msg["content"][0]["annotations"][0]})
        wire = _events(parts, {"output": [msg]})
        self.assertEqual(_reply(wire), "Первый. Второй.")
    # ROLLBACK: r5 — new/whosaid_providers.py:340-346

    def test_nested_incomplete_status(self):
        item = {"status": "incomplete", "output_text": "Полфра"}
        for wire in (_response({"response": item}), _events([], item),
                     _events([], {"response": item})):
            with self.subTest(wire=wire):
                _partial_reply(self, wire, "incomplete")
    # ROLLBACK: r5 — new/whosaid_providers.py:255-262,288-291,328-329

    def test_damaged_stream_without_terminal_text(self):
        wire = _events(["Пол", None, "фра"], {})
        _partial_reply(self, wire, "повреждёнными")
    # ROLLBACK: r5 — new/whosaid_providers.py:245,302-303,332-339

    def test_reasoning_item_excluded(self):
        hidden = {"type": "reasoning",
                  "content": [{"type": "reasoning_text", "text": "Служебный текст."}]}
        for kind in ("message", "assistant_message", None):
            msg = _message("Текст.")
            if kind:
                msg["type"] = kind
            else:
                del msg["type"]
            final = {"status": "completed", "output": [hidden, msg]}
            for wire in (_events([], final), _response(final)):
                with self.subTest(kind=kind, wire=wire):
                    self.assertEqual(_reply(wire), "Текст.")
    # ROLLBACK: r5 — new/whosaid_providers.py:222-227


if __name__ == "__main__":
    unittest.main()
