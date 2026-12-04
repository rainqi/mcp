import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from fastmcp import Client
from fastmcp.utilities.mcp_server_config.v1.sources.filesystem import FileSystemSource
from pydantic import SecretStr, ValidationError

from bmw_ai_mcp.client import (
    CHAT_PATH,
    CREATE_PATH,
    END_PATH,
    LOGIN_PATH,
    MAX_STREAM_DATA_BYTES,
    SIGNATURE_PATH,
    VOLC_BASE_URL,
    ByteBotAPIError,
    ByteBotClient,
    Settings,
    login_signature,
)
from bmw_ai_mcp.models import ChatRequest, CreateConversation, EndConversation
from bmw_ai_mcp.server import create_server, main

IDENTITY = {"requestId": "req-test", "bizPerson": "user-test"}
SIGNATURE = {
    "tenantId": "saas", "companyId": "test-company", "bytebotId": "580",
    "signature": "private-signature", "date": "2026-12-01T10:00:00Z",
}


def settings(**overrides: object) -> Settings:
    return Settings(
        _env_file=None, _env_prefix="BMW_MCP_TEST_UNUSED_",
        **{"company_id": "test-company", "wechat_key": "0123456789abcdef", **overrides},
    )


def envelope(result: object) -> dict[str, object]:
    return {"ResponseMetadata": {"RequestId": "upstream-request"}, "Result": result}


def stream_event(text: str | None = None, *, finished: bool = False, message_id: str = "message-1") -> str:
    result: dict[str, object] = {"ChatId": "chat-test", "Finished": finished}
    if text is not None:
        result["Message"] = {
            "MessageId": message_id, "Role": 2, "Content": {"Type": 2, "Text": text},
        }
    return json.dumps(envelope(result), ensure_ascii=False)


def sse_response(*events: str) -> httpx.Response:
    return httpx.Response(
        200, text="".join(f"data: {event}\n\n" for event in events),
        headers={"Content-Type": "text/event-stream"},
    )


class Fixture:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.signed_content: list[str] = []
        self.login_count = 0
        self.sign_count = 0
        self.expire_count = 0
        self.stream_events = [stream_event("你好"), stream_event("，宝马", finished=True)]
        self.bytebot_response: httpx.Response | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == LOGIN_PATH:
            self.login_count += 1
            return httpx.Response(200, json={"code": 200, "data": f"private-token-{self.login_count}"})
        if request.url.path == SIGNATURE_PATH:
            self.sign_count += 1
            self.signed_content.append(json.loads(request.content)["content"])
            if self.expire_count:
                self.expire_count -= 1
                return httpx.Response(200, json={"code": 7001, "success": True})
            return httpx.Response(200, json={"code": 200, "data": SIGNATURE})
        if self.bytebot_response is not None:
            return self.bytebot_response
        if request.url.path == CREATE_PATH:
            return httpx.Response(200, json=envelope({
                "ChatId": "chat-test", "CommonQuestions": ["你好"],
                "Messages": [{"Content": {"Type": 9, "Mixtures": [{"Type": 2, "Image": {"Url": "test"}}]}}],
            }))
        if request.url.path == END_PATH:
            return httpx.Response(200, json=envelope({"ChatId": "chat-test", "Ended": True}))
        if request.url.path == CHAT_PATH:
            return sse_response(*self.stream_events)
        raise AssertionError(f"Unexpected path: {request.url.path}")

    def client(self, **overrides: object) -> ByteBotClient:
        return ByteBotClient(settings(**overrides), httpx.MockTransport(self))


class ChunkedStream(httpx.AsyncByteStream):
    def __init__(self, content: bytes, *, delay: float = 0, fail: bool = False) -> None:
        self.content = content
        self.delay = delay
        self.fail = fail

    async def __aiter__(self):
        if self.delay:
            await asyncio.sleep(self.delay)
        for byte in self.content:
            yield bytes([byte])
        if self.fail:
            raise httpx.ReadError("private-network-detail")


class ByteBotClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_login_signing_exact_utf8_bytes_and_pascal_case_payloads(self) -> None:
        fixture = Fixture()
        client = fixture.client()
        with patch("bmw_ai_mcp.client.secrets.randbelow", return_value=123456):
            created = await client.create_conversation(CreateConversation(**IDENTITY, ext={"来源": "测试\n\""}))
        ended = await client.end_conversation(EndConversation(**IDENTITY, chatId="chat-test", reason="用户结束", ext={}))
        login = fixture.requests[0]
        self.assertEqual(str(login.url), settings().gateway_url + LOGIN_PATH)
        self.assertEqual(login.headers["AppID"], "WeChatOfficialApplet")
        self.assertNotIn("Authorization", login.headers)
        self.assertEqual(json.loads(login.content), {
            "appID": "WeChatOfficialApplet", "random": "123456",
            "sign": "K5O3WT1WlsqyK3Cud3x0QlBElACxR8gd856K0rwTQUo=",
        })
        self.assertEqual(fixture.login_count, 1)
        self.assertEqual(fixture.sign_count, 2)
        bytebot_requests = [r for r in fixture.requests if r.url.host == "speech.bytedance.com"]
        for request, signed in zip(bytebot_requests, fixture.signed_content, strict=True):
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.content, signed.encode("utf-8"))
            self.assertEqual(request.headers["X-Api-Signature"], "private-signature")
            self.assertEqual(request.headers["X-Api-Tenant-Id"], "saas")
            self.assertEqual(request.headers["X-Api-Company-Id"], "test-company")
            self.assertEqual(request.headers["X-Date"], SIGNATURE["date"])
            self.assertNotIn("Authorization", request.headers)
            self.assertNotIn("AppID", request.headers)
        self.assertEqual(str(bytebot_requests[0].url), VOLC_BASE_URL + CREATE_PATH)
        self.assertEqual(json.loads(bytebot_requests[0].content), {
            "MetaData": {
                "RequestId": "req-test", "BizPerson": "user-test", "TenantId": "saas",
                "CompanyId": "test-company", "BotVersion": "",
            },
            "Payload": {"ByteBot": {"Id": 580, "ChannelId": "API"}, "Ext": {"来源": "测试\n\""}},
        })
        self.assertEqual(json.loads(bytebot_requests[1].content)["Payload"], {
            "ByteBot": {"Id": 580, "ChannelId": "API"},
            "ChatId": "chat-test", "Reason": "用户结束", "Ext": {},
        })
        self.assertEqual(created.Result.model_dump(exclude_unset=True)["Messages"][0]["Content"]["Mixtures"][0]["Type"], 2)
        self.assertTrue(ended.Result.Ended)

    async def test_expired_gateway_token_refreshes_once_without_replaying_bytebot(self) -> None:
        for expiry_count, succeeds in ((1, True), (2, False)):
            with self.subTest(expiry_count=expiry_count):
                fixture = Fixture()
                fixture.expire_count = expiry_count
                client = fixture.client()
                if succeeds:
                    await client.create_conversation(CreateConversation(**IDENTITY))
                else:
                    with self.assertRaises(ByteBotAPIError):
                        await client.create_conversation(CreateConversation(**IDENTITY))
                self.assertEqual(fixture.login_count, 2)
                self.assertEqual(fixture.sign_count, 2)
                signs = [r for r in fixture.requests if r.url.path == SIGNATURE_PATH]
                self.assertEqual([r.headers["Authorization"] for r in signs], ["private-token-1", "private-token-2"])
                self.assertEqual(fixture.signed_content[0], fixture.signed_content[1])
                self.assertEqual(sum(r.url.path == CREATE_PATH for r in fixture.requests), int(succeeds))

    async def test_concurrent_calls_share_login_but_not_signatures_or_user_identity(self) -> None:
        fixture = Fixture()

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == LOGIN_PATH:
                await asyncio.sleep(0.01)
            return fixture(request)

        client = ByteBotClient(settings(), httpx.MockTransport(handler))
        await asyncio.gather(
            client.create_conversation(CreateConversation(requestId="req-a", bizPerson="user-a")),
            client.create_conversation(CreateConversation(requestId="req-b", bizPerson="user-b")),
        )
        self.assertEqual((fixture.login_count, fixture.sign_count), (1, 2))
        self.assertEqual(
            {json.loads(content)["MetaData"]["BizPerson"] for content in fixture.signed_content},
            {"user-a", "user-b"},
        )

    async def test_gateway_errors_and_mismatched_configuration_stop_before_bytebot(self) -> None:
        invalid_signatures = [
            {**SIGNATURE, "companyId": "other"}, {**SIGNATURE, "tenantId": "other"},
            {**SIGNATURE, "bytebotId": "999"}, {**SIGNATURE, "signature": ""},
        ]
        failures = [
            (LOGIN_PATH, httpx.Response(200, json={"code": 401, "data": "private-detail"})),
            (LOGIN_PATH, httpx.Response(200, json={"code": 200, "data": ""})),
            (LOGIN_PATH, httpx.Response(200, json={"code": 200, "success": False, "data": "private-detail"})),
            (SIGNATURE_PATH, httpx.Response(200, text="private-detail")),
            (SIGNATURE_PATH, httpx.Response(200, json={"code": 403, "data": {}})),
            *[(SIGNATURE_PATH, httpx.Response(200, json={"code": 200, "data": data})) for data in invalid_signatures],
        ]
        for path, response in failures:
            with self.subTest(path=path, response=response):
                fixture = Fixture()

                def handler(request: httpx.Request) -> httpx.Response:
                    return response if request.url.path == path else fixture(request)

                with self.assertRaises(ByteBotAPIError) as caught:
                    await ByteBotClient(settings(), httpx.MockTransport(handler)).create_conversation(
                        CreateConversation(**IDENTITY)
                    )
                self.assertNotIn("private-detail", str(caught.exception))
                self.assertFalse(any(r.url.host == "speech.bytedance.com" for r in fixture.requests))

    async def test_http_network_and_bytebot_business_errors_are_explicit_and_sanitized(self) -> None:
        responses = [
            httpx.Response(503, text="private-detail"),
            httpx.Response(302, headers={"Location": "https://example.invalid"}),
            httpx.Response(200, text="private-detail"),
            httpx.Response(200, json=envelope(None)),
            httpx.Response(200, json=envelope({"ChatId": ""})),
            httpx.Response(200, json={
                "ResponseMetadata": {"RequestId": "test", "Error": {"Code": 10102, "Message": "private-detail"}},
            }),
            httpx.Response(200, json={
                **envelope({"ChatId": "chat-test"}), "Error": {"Code": "47001", "Message": "private-detail"},
            }),
        ]
        for response in responses:
            with self.subTest(response=response):
                fixture = Fixture()
                fixture.bytebot_response = response
                with self.assertRaises(ByteBotAPIError) as caught:
                    await fixture.client().create_conversation(CreateConversation(**IDENTITY))
                self.assertNotIn("private-detail", str(caught.exception))
                self.assertEqual(sum(r.url.path == CREATE_PATH for r in fixture.requests), 1)
        for error_type in (httpx.ReadTimeout, httpx.ConnectError):
            with self.subTest(error_type=error_type):
                def fail(request: httpx.Request) -> httpx.Response:
                    raise error_type("private-detail", request=request)
                with self.assertRaises(ByteBotAPIError) as caught:
                    await ByteBotClient(settings(), httpx.MockTransport(fail)).create_conversation(
                        CreateConversation(**IDENTITY)
                    )
                self.assertNotIn("private-detail", str(caught.exception))

    async def test_end_requires_positive_confirmation_for_the_requested_chat(self) -> None:
        for result in ({"ChatId": "chat-test", "Ended": False}, {"ChatId": "other", "Ended": True}):
            fixture = Fixture()
            fixture.bytebot_response = httpx.Response(200, json=envelope(result))
            with self.subTest(result=result), self.assertRaises(ByteBotAPIError):
                await fixture.client().end_conversation(EndConversation(**IDENTITY, chatId="chat-test"))

    async def test_chat_variables_history_and_stream_aggregation(self) -> None:
        fixture = Fixture()
        fixture.stream_events = [
            stream_event('{"output":"你好"}'),
            stream_event('{"output":"，宝马"}', finished=True),
        ]
        result = await fixture.client().send_message(ChatRequest.model_validate({
            **IDENTITY, "chatId": "chat-test", "messageId": "input-message",
            "inputContent": {
                "type": 1, "text": "车型\n介绍", "variables": {"车系": "i"}, "customVariables": {"channel": "MCP"},
            },
            "historyContents": [{"type": 2, "text": "历史", "role": 2}],
        }))
        request = fixture.requests[-1]
        self.assertEqual(request.content, fixture.signed_content[0].encode("utf-8"))
        self.assertEqual(request.headers["Accept"], "text/event-stream")
        self.assertEqual(json.loads(request.content)["Payload"], {
            "ByteBot": {"Id": 580, "ChannelId": "API"}, "ChatId": "chat-test", "MessageId": "input-message",
            "InputContent": {
                "Type": 1, "Text": "车型\n介绍",
                "Variables": {"Default": '{"车系":"i"}', "Custom": '{"channel":"MCP"}'},
            },
            "HistoryContents": [{"Type": 2, "Text": "历史", "Role": 2}], "FullContent": False,
        })
        self.assertEqual((result.chatId, result.text, result.finished), ("chat-test", "你好，宝马", True))
        self.assertEqual(result.events[0].Result.Message.Content.Text, '{"output":"你好"}')

    async def test_full_content_replaces_snapshots_per_message_without_losing_other_messages(self) -> None:
        fixture = Fixture()
        fixture.stream_events = [
            stream_event("你"), stream_event("你好"),
            stream_event("宝马", message_id="message-2"), stream_event(finished=True),
        ]
        result = await fixture.client().send_message(ChatRequest(
            **IDENTITY, chatId="chat-test", inputContent={"text": "介绍"}, fullContent=True,
        ))
        self.assertEqual(result.text, "你好宝马")

    async def test_sse_utf8_chunk_boundaries_comments_multiline_data_and_structured_content(self) -> None:
        fixture = Fixture()
        card = envelope({
            "ChatId": "chat-test", "Finished": True,
            "Message": {"MessageId": "card", "Role": 2, "Content": {
                "Type": 9, "Mixtures": [{"Type": 2, "Image": {"Url": "test"}}], "RecommendQuestions": ["宝马？"],
            }},
            "CallbackContent": {"test": True},
        })
        card_json = json.dumps(card, ensure_ascii=False, indent=2)
        wire = ": heartbeat\r\n\r\n" + f"data: {stream_event('宝马')}\r\n\r\n"
        wire += "".join(f"data: {line}\r\n" for line in card_json.splitlines()) + "\r\n"
        fixture.bytebot_response = httpx.Response(
            200, headers={"Content-Type": "text/event-stream; charset=utf-8"},
            stream=ChunkedStream(wire.encode("utf-8")),
        )
        result = await fixture.client().send_message(ChatRequest(
            **IDENTITY, chatId="chat-test", inputContent={"text": "图片"},
        ))
        self.assertEqual(result.text, "宝马")
        raw = result.events[-1].model_dump(exclude_unset=True)
        self.assertEqual(raw["Result"]["Message"]["Content"], card["Result"]["Message"]["Content"])
        self.assertTrue(raw["Result"]["CallbackContent"]["test"])

    async def test_incomplete_malformed_mismatched_and_business_error_streams_fail(self) -> None:
        fixtures = [
            [], [stream_event("partial")], ["[DONE]"], ["private-detail"],
            [json.dumps({"ResponseMetadata": {"RequestId": "test", "Error": {"Code": 47001}}})],
            [json.dumps({**envelope(None), "Error": {"Code": 10102}})],
            [json.dumps(envelope({"ChatId": "other", "Finished": True}))],
            [json.dumps(envelope({"ChatId": "chat-test", "Finished": "true"}))],
            [json.dumps(envelope({
                "ChatId": "chat-test", "Finished": False,
                "Message": {"MessageId": "m", "End": True, "Content": {"Type": 1, "Text": "partial"}},
            }))],
        ]
        for events in fixtures:
            with self.subTest(events=events):
                fixture = Fixture()
                fixture.stream_events = events
                with self.assertRaises(ByteBotAPIError) as caught:
                    await fixture.client().send_message(ChatRequest(
                        **IDENTITY, chatId="chat-test", inputContent={"text": "测试"},
                    ))
                self.assertNotIn("private-detail", str(caught.exception))
                self.assertEqual(sum(r.url.path == CHAT_PATH for r in fixture.requests), 1)
        fixture = Fixture()
        fixture.bytebot_response = httpx.Response(200, json={"unexpected": True})
        with self.assertRaises(ByteBotAPIError):
            await fixture.client().send_message(ChatRequest(
                **IDENTITY, chatId="chat-test", inputContent={"text": "测试"},
            ))

    async def test_stream_data_limit_at_exact_boundary_and_one_byte_over(self) -> None:
        base = json.loads(stream_event(finished=True))
        base["Padding"] = ""
        padding_size = MAX_STREAM_DATA_BYTES - len(json.dumps(base).encode("utf-8"))
        for extra in (0, 1):
            with self.subTest(extra=extra):
                fixture = Fixture()
                fixture.stream_events = [json.dumps({**base, "Padding": "x" * (padding_size + extra)})]
                request = ChatRequest(**IDENTITY, chatId="chat-test", inputContent={"text": "测试"})
                if extra:
                    with self.assertRaisesRegex(ByteBotAPIError, "8 MiB"):
                        await fixture.client().send_message(request)
                else:
                    result = await fixture.client().send_message(request)
                    self.assertTrue(result.finished)

    async def test_stream_deadline_and_disconnect_never_return_partial_success_or_retry(self) -> None:
        for kwargs in ({"delay": 0.05}, {"fail": True}):
            with self.subTest(kwargs=kwargs):
                fixture = Fixture()
                fixture.bytebot_response = httpx.Response(
                    200, headers={"Content-Type": "text/event-stream"},
                    stream=ChunkedStream(f"data: {stream_event('partial')}\n\n".encode(), **kwargs),
                )
                with self.assertRaises(ByteBotAPIError):
                    await fixture.client(stream_timeout_seconds=0.01).send_message(ChatRequest(
                        **IDENTITY, chatId="chat-test", inputContent={"text": "测试"},
                    ))
                self.assertEqual(sum(r.url.path == CHAT_PATH for r in fixture.requests), 1)

    async def test_missing_local_credentials_fail_before_network_access(self) -> None:
        fixture = Fixture()
        with self.assertRaisesRegex(ByteBotAPIError, "BMW_COMPANY_ID"):
            await fixture.client(wechat_key="").create_conversation(CreateConversation(**IDENTITY))
        self.assertEqual(fixture.requests, [])

    async def test_mcp_discovery_calls_resource_and_error_propagation(self) -> None:
        fixture = Fixture()
        async with Client(create_server(fixture.client())) as client:
            tools = await client.list_tools()
            self.assertEqual({tool.name for tool in tools}, {"create_conversation", "send_message", "end_conversation"})
            for tool in tools:
                self.assertFalse(tool.annotations.readOnlyHint)
                self.assertFalse(tool.annotations.idempotentHint)
                self.assertEqual(tool.annotations.destructiveHint, tool.name == "end_conversation")
            created = await client.call_tool("create_conversation", {"request": IDENTITY})
            self.assertEqual(created.structured_content["Result"]["ChatId"], "chat-test")
            response = await client.call_tool("send_message", {"request": {
                **IDENTITY, "chatId": "chat-test", "inputContent": {"text": "你好"},
            }})
            self.assertEqual(response.structured_content["text"], "你好，宝马")
            ended = await client.call_tool("end_conversation", {"request": {**IDENTITY, "chatId": "chat-test"}})
            self.assertTrue(ended.structured_content["Result"]["Ended"])
            resources = await client.list_resources()
            self.assertEqual(str(resources[0].uri), "bmw-ai://api-contract")
            resource = await client.read_resource("bmw-ai://api-contract")
            self.assertNotIn("private-", str(resource))
            fixture.bytebot_response = httpx.Response(401)
            error = await client.call_tool("create_conversation", {"request": IDENTITY}, raise_on_error=False)
            self.assertTrue(error.is_error)
            self.assertIsNone(error.structured_content)

    async def test_deployment_entry_loads_with_fastmcp_file_discovery(self) -> None:
        entry = Path(__file__).resolve().parents[1] / "mcp_entry.py"
        with patch("bmw_ai_mcp.server.Settings", return_value=settings()):
            server = await FileSystemSource(path=str(entry)).load_server()
        async with Client(server) as client:
            tools = await client.list_tools()
            self.assertEqual({tool.name for tool in tools}, {"create_conversation", "send_message", "end_conversation"})

    async def test_stateless_http_initialization_and_tools_without_session_id(self) -> None:
        app = create_server(Fixture().client()).http_app(
            path="/mcp", stateless_http=True, json_response=True,
        )
        headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-03-26"}
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost", headers=headers,
            ) as client:
                initialized = await client.post("/mcp", json={
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                               "clientInfo": {"name": "test", "version": "1"}},
                })
                self.assertEqual(initialized.status_code, 200)
                self.assertNotIn("Mcp-Session-Id", initialized.headers)
                tools = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
                self.assertEqual(len(tools.json()["result"]["tools"]), 3)
                health = await client.get("/health")
                self.assertEqual(health.json(), {"status": "ok", "service": "bmw-ai", "environment": "int"})


class ValidationTests(unittest.TestCase):
    def test_javascript_compatible_aes_reference_vector(self) -> None:
        self.assertEqual(
            login_signature("123456", "WeChatOfficialApplet", SecretStr("0123456789abcdef")),
            "K5O3WT1WlsqyK3Cud3x0QlBElACxR8gd856K0rwTQUo=",
        )

    def test_invalid_inputs_urls_keys_and_remote_binding_are_rejected(self) -> None:
        for override in (
            {"official_mall_url": "http://example.invalid"}, {"official_mall_url": "https://user:pass@example.invalid"},
            {"official_mall_url": "https://example.invalid/path"}, {"mcp_host": "203.0.113.10"},
            {"official_mall_url": "https://example.invalid:not-a-port"},
            {"official_mall_url": "https://example.invalid:0"}, {"official_mall_url": "https://example.invalid\n"},
            {"wechat_key": "private-invalid-key"}, {"bytebot_id": 0}, {"env": "unknown"},
        ):
            with self.subTest(override=override), self.assertRaises(ValidationError):
                settings(**override)
        for override in (
            {"chatId": " "}, {"requestId": ""}, {"bizPerson": "x" * 129},
            {"inputContent": {"text": " "}}, {"inputContent": {"text": "test", "type": 2}},
            {"fullContent": "false"}, {"inputContent": {"text": "test", "variables": {"number": 123}}},
            {"authorization": "not-a-tool-argument"},
        ):
            with self.subTest(override=override), self.assertRaises(ValidationError):
                ChatRequest.model_validate({
                    **IDENTITY, "chatId": "chat-test", "inputContent": {"text": "test"}, **override,
                })

    def test_private_and_unspecified_mcp_bind_addresses_are_allowed(self) -> None:
        for host in ("192.168.1.10", "10.0.0.5", "fd00::10", "0.0.0.0", "::"):
            with self.subTest(host=host):
                self.assertEqual(settings(mcp_host=host).mcp_host, host)

    def test_tls_requires_both_existing_files(self) -> None:
        with TemporaryDirectory() as directory:
            certificate = Path(directory) / "server-cert.pem"
            key = Path(directory) / "server-key.pem"
            certificate.touch()
            key.touch()
            for override, message in (
                ({"mcp_ssl_certfile": certificate}, "must be configured together"),
                ({"mcp_ssl_keyfile": key}, "must be configured together"),
                (
                    {"mcp_ssl_certfile": certificate, "mcp_ssl_keyfile": Path(directory) / "missing-key.pem"},
                    "Path does not point to a file",
                ),
                (
                    {"mcp_ssl_certfile": Path(directory) / "missing-cert.pem", "mcp_ssl_keyfile": key},
                    "Path does not point to a file",
                ),
            ):
                with self.subTest(override=override), self.assertRaisesRegex(ValidationError, message):
                    settings(**override)

    def test_startup_preserves_http_and_forwards_tls_files(self) -> None:
        with TemporaryDirectory() as directory:
            certificate = Path(directory) / "server-cert.pem"
            key = Path(directory) / "server-key.pem"
            certificate.touch()
            key.touch()
            for host in (None, "127.0.0.1", "192.168.1.10"):
                for enable_tls in (False, True):
                    overrides: dict[str, object] = (
                        {"mcp_ssl_certfile": certificate, "mcp_ssl_keyfile": key} if enable_tls else {}
                    )
                    if host is not None:
                        overrides["mcp_host"] = host
                    with self.subTest(host=host, enable_tls=enable_tls):
                        configured = settings(**overrides)
                        with (
                            patch("bmw_ai_mcp.server.Settings", return_value=configured),
                            patch("bmw_ai_mcp.server.create_server") as factory,
                        ):
                            main()
                        factory.return_value.run.assert_called_once_with(
                            transport="http",
                            host=host if host is not None else "0.0.0.0",
                            port=configured.mcp_port,
                            path="/mcp",
                            stateless_http=True,
                            json_response=True,
                            uvicorn_config={
                                "ssl_certfile": str(certificate),
                                "ssl_keyfile": str(key),
                            } if enable_tls else None,
                        )
