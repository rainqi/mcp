import asyncio
import base64
import ipaddress
import json
import secrets
from pathlib import Path
from typing import Literal, Self, TypeVar
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from httpx_sse import EventSource, SSEError
from pydantic import BaseModel, Field, FilePath, JsonValue, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .models import (
    ByteBotEnvelope,
    ChatRequest,
    ChatResponse,
    CreateConversation,
    CreateResponse,
    EndConversation,
    EndResponse,
    GatewayEnvelope,
    Identity,
    NonBlank,
    Signature,
    StreamEvent,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
GATEWAY_URLS = {
    "dev": "https://wechat-gateway-dev.bmw-emall.cn",
    "int": "https://wechat-gateway-int.bmw-emall.cn",
    "stg": "https://wechat-gateway-stg.bmw-emall.cn",
    "prod": "https://wechat-gateway.bmw-emall.cn",
}
VOLC_BASE_URL = "https://speech.bytedance.com"
LOGIN_PATH = "/miniprograms-consumer-auth/auth/login"
SIGNATURE_PATH = "/miniprograms-consumer-thirdparty/rest/signature/info"
CREATE_PATH = "/api/bytebot/v2/external/conversation/create"
CHAT_PATH = "/api/bytebot/v2/external/chat/stream"
END_PATH = "/api/bytebot/v2/external/conversation/end"
MAX_STREAM_DATA_BYTES = 8 * 1024 * 1024
PRIVATE_MCP_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
)
ResponseT = TypeVar("ResponseT", bound=BaseModel)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="BMW_",
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="forbid",
        hide_input_in_errors=True,
    )

    env: Literal["dev", "int", "stg", "prod"] = "int"
    official_mall_url: str | None = None
    company_id: str = ""
    bytebot_id: int = Field(default=580, gt=0)
    app_id: NonBlank = "WeChatOfficialApplet"
    wechat_key: SecretStr = SecretStr("")
    timeout_seconds: float = Field(default=20, gt=0, le=120, allow_inf_nan=False)
    stream_timeout_seconds: float = Field(default=120, gt=0, le=600, allow_inf_nan=False)
    mcp_host: str = "0.0.0.0"
    mcp_port: int = Field(default=8000, ge=1, le=65535)
    mcp_ssl_certfile: FilePath | None = None
    mcp_ssl_keyfile: FilePath | None = None

    @model_validator(mode="after")
    def validate_tls(self) -> Self:
        if (self.mcp_ssl_certfile is None) != (self.mcp_ssl_keyfile is None):
            raise ValueError("BMW_MCP_SSL_CERTFILE and BMW_MCP_SSL_KEYFILE must be configured together")
        return self

    @field_validator("official_mall_url")
    @classmethod
    def validate_base_url(cls, value: str | None) -> str | None:
        if value is not None:
            url = urlsplit(value)
            if (
                url.scheme != "https"
                or not url.hostname
                or url.username
                or url.password
                or url.query
                or url.fragment
                or url.path not in ("", "/")
                or any(character.isspace() for character in value)
                or (url.port is not None and url.port < 1)
            ):
                raise ValueError("BMW_OFFICIAL_MALL_URL must be an HTTPS origin without credentials")
            return value.rstrip("/")
        return value

    @field_validator("wechat_key")
    @classmethod
    def validate_key(cls, value: SecretStr) -> SecretStr:
        key = value.get_secret_value()
        if key and len(key.encode("utf-8")) not in (16, 24, 32):
            raise ValueError("BMW_WECHAT_KEY must contain 16, 24 or 32 UTF-8 bytes")
        return value

    @field_validator("mcp_host")
    @classmethod
    def validate_host(cls, value: str) -> str:
        if value in ("localhost",):
            return value
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            raise ValueError("BMW_MCP_HOST must be localhost or a private IP address") from None
        if not (
            address.is_loopback
            or address.is_unspecified
            or any(address.version == network.version and address in network for network in PRIVATE_MCP_NETWORKS)
        ):
            raise ValueError("BMW_MCP_HOST must be a loopback, private, or unspecified IP address")
        return value

    @property
    def gateway_url(self) -> str:
        return self.official_mall_url or GATEWAY_URLS[self.env]


class ByteBotAPIError(Exception):
    """Sanitized upstream failure safe to expose through MCP."""


def json_content(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def login_signature(random: str, app_id: str, key: SecretStr) -> str:
    # Match getEncryptSign: UTF-8 key, AES-CBC, PKCS7, Base64 ciphertext (no salt prefix).
    padder = padding.PKCS7(128).padder()
    plaintext = f"{random}{app_id}".encode("utf-8")
    padded = padder.update(plaintext) + padder.finalize()
    encryptor = Cipher(
        algorithms.AES(key.get_secret_value().encode("utf-8")), modes.CBC(b"1231234564567890")
    ).encryptor()
    return base64.b64encode(encryptor.update(padded) + encryptor.finalize()).decode("ascii")


class ByteBotClient:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.settings = settings
        self.transport = transport
        self._authorization: str | None = None
        self._auth_lock = asyncio.Lock()

    def _http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self.settings.timeout_seconds,
            follow_redirects=False,
            transport=self.transport,
        )

    def _check_configuration(self) -> None:
        if not self.settings.company_id.strip() or not self.settings.wechat_key.get_secret_value():
            raise ByteBotAPIError("Configure BMW_COMPANY_ID and BMW_WECHAT_KEY locally before calling ByteBot.")

    @staticmethod
    def _check_http(response: httpx.Response, service: str) -> None:
        if not response.is_success:
            raise ByteBotAPIError(f"{service} returned HTTP {response.status_code}; check access and configuration.")

    async def _gateway_post(
        self, client: httpx.AsyncClient, path: str, payload: dict[str, str], token: str | None = None
    ) -> GatewayEnvelope:
        headers = {"AppID": self.settings.app_id, "Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = token
        response = await client.post(self.settings.gateway_url + path, headers=headers, json=payload)
        self._check_http(response, "BMW gateway")
        try:
            return GatewayEnvelope.model_validate_json(response.content)
        except ValidationError:
            raise ByteBotAPIError("BMW gateway returned invalid JSON or an invalid response envelope.") from None

    async def _authorization_for(self, client: httpx.AsyncClient, expired: str | None = None) -> str:
        async with self._auth_lock:
            if self._authorization is None or self._authorization == expired:
                random = f"{secrets.randbelow(1_000_000):06d}"
                envelope = await self._gateway_post(client, LOGIN_PATH, {
                    "appID": self.settings.app_id,
                    "random": random,
                    "sign": login_signature(random, self.settings.app_id, self.settings.wechat_key),
                })
                if (
                    envelope.code not in (200, "200")
                    or envelope.success is False
                    or not isinstance(envelope.data, str)
                    or not envelope.data.strip()
                ):
                    raise ByteBotAPIError("BMW gateway login failed; check the application ID and key.")
                self._authorization = envelope.data
            return self._authorization

    async def _signed_headers(self, client: httpx.AsyncClient, content: str) -> dict[str, str]:
        token = await self._authorization_for(client)
        envelope = await self._gateway_post(client, SIGNATURE_PATH, {"content": content}, token)
        if envelope.code in (7001, "7001"):
            token = await self._authorization_for(client, expired=token)
            envelope = await self._gateway_post(client, SIGNATURE_PATH, {"content": content}, token)
        if envelope.code not in (200, "200") or envelope.success is False:
            raise ByteBotAPIError("BMW gateway signing failed; check access or expired credentials.")
        try:
            signature = Signature.model_validate(envelope.data)
        except ValidationError:
            raise ByteBotAPIError("BMW gateway signature data does not match the expected contract.") from None
        if (
            signature.tenantId != "saas"
            or signature.companyId != self.settings.company_id
            or str(signature.bytebotId) != str(self.settings.bytebot_id)
        ):
            raise ByteBotAPIError("BMW gateway company, tenant or ByteBot ID does not match the local configuration.")
        return {
            "X-Api-Tenant-Id": signature.tenantId,
            "X-Api-Company-Id": signature.companyId,
            "X-Api-Signature": signature.signature.get_secret_value(),
            "X-Date": signature.date,
            "Content-Type": "application/json",
        }

    def _payload(self, request: Identity, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return {
            "MetaData": {
                "RequestId": request.requestId,
                "BizPerson": request.bizPerson,
                "TenantId": "saas",
                "CompanyId": self.settings.company_id,
                "BotVersion": "",
            },
            "Payload": {"ByteBot": {"Id": self.settings.bytebot_id, "ChannelId": "API"}, **payload},
        }

    @staticmethod
    def _envelope(content: bytes | str) -> ByteBotEnvelope:
        try:
            envelope = ByteBotEnvelope.model_validate_json(content)
        except ValidationError:
            raise ByteBotAPIError("ByteBot returned invalid JSON or an invalid response envelope.") from None
        error = envelope.ResponseMetadata.Error or envelope.Error
        if error is not None:
            if str(error.Code) == "47001":
                raise ByteBotAPIError("ByteBot conversation has ended; create a new conversation.")
            if str(error.Code) == "10102":
                raise ByteBotAPIError("ByteBot rejected invalid request parameters.")
            raise ByteBotAPIError("ByteBot rejected the request; check access and configuration.")
        return envelope

    async def _post(
        self, path: str, payload: dict[str, JsonValue], schema: type[ResponseT]
    ) -> ResponseT:
        self._check_configuration()
        content = json_content(payload)
        try:
            async with self._http_client() as client:
                headers = await self._signed_headers(client, content)
                response = await client.post(VOLC_BASE_URL + path, content=content.encode("utf-8"), headers=headers)
                self._check_http(response, "ByteBot")
                envelope = self._envelope(response.content)
                try:
                    return schema.model_validate(envelope.model_dump(exclude_unset=True))
                except ValidationError:
                    raise ByteBotAPIError("ByteBot response data does not match the expected contract.") from None
        except httpx.TimeoutException:
            raise ByteBotAPIError("ByteBot or BMW gateway timed out; the operation may have reached the server.") from None
        except httpx.RequestError:
            raise ByteBotAPIError("ByteBot or BMW gateway connection failed; check VPN, proxy and certificates.") from None

    async def create_conversation(self, request: CreateConversation) -> CreateResponse:
        payload: dict[str, JsonValue] = {}
        if request.ext is not None:
            payload["Ext"] = request.ext
        return await self._post(CREATE_PATH, self._payload(request, payload), CreateResponse)

    async def end_conversation(self, request: EndConversation) -> EndResponse:
        payload: dict[str, JsonValue] = {"ChatId": request.chatId}
        if request.reason is not None:
            payload["Reason"] = request.reason
        if request.ext is not None:
            payload["Ext"] = request.ext
        response = await self._post(END_PATH, self._payload(request, payload), EndResponse)
        if response.Result.ChatId != request.chatId or not response.Result.Ended:
            raise ByteBotAPIError("ByteBot did not confirm that the requested conversation ended.")
        return response

    async def send_message(self, request: ChatRequest) -> ChatResponse:
        self._check_configuration()
        variables: dict[str, JsonValue] = {}
        if request.inputContent.variables:
            variables["Default"] = json_content(request.inputContent.variables)
        if request.inputContent.customVariables:
            variables["Custom"] = json_content(request.inputContent.customVariables)
        input_content: dict[str, JsonValue] = {
            "Type": request.inputContent.type, "Text": request.inputContent.text,
        }
        if variables:
            input_content["Variables"] = variables
        payload: dict[str, JsonValue] = {
            "ChatId": request.chatId,
            "MessageId": request.messageId or "",
            "InputContent": input_content,
            "FullContent": request.fullContent,
        }
        if request.historyContents is not None:
            payload["HistoryContents"] = [
                {"Type": item.type, "Text": item.text, "Role": item.role}
                for item in request.historyContents
            ]
        content = json_content(self._payload(request, payload))
        try:
            async with asyncio.timeout(self.settings.stream_timeout_seconds):
                async with self._http_client() as client:
                    headers = await self._signed_headers(client, content)
                    headers["Accept"] = "text/event-stream"
                    async with client.stream(
                        "POST", VOLC_BASE_URL + CHAT_PATH, content=content.encode("utf-8"), headers=headers
                    ) as response:
                        self._check_http(response, "ByteBot")
                        return await self._collect_stream(response, request)
        except (httpx.TimeoutException, TimeoutError):
            raise ByteBotAPIError("ByteBot stream timed out; no complete answer was received. Do not retry blindly.") from None
        except httpx.RequestError:
            raise ByteBotAPIError("ByteBot stream connection failed; no complete answer was received.") from None
        except (SSEError, UnicodeDecodeError):
            raise ByteBotAPIError("ByteBot returned an invalid SSE stream.") from None

    async def _collect_stream(self, response: httpx.Response, request: ChatRequest) -> ChatResponse:
        events: list[StreamEvent] = []
        texts: dict[tuple[str, int], str] = {}
        data_bytes = 0
        async for sse in EventSource(response).aiter_sse():
            data_bytes += len(sse.data.encode("utf-8"))
            if data_bytes > MAX_STREAM_DATA_BYTES:
                raise ByteBotAPIError("ByteBot stream exceeded the 8 MiB data limit; no complete answer was returned.")
            if not sse.data:
                continue
            if sse.data.strip() == "[DONE]":
                break
            envelope = self._envelope(sse.data)
            try:
                event = StreamEvent.model_validate(envelope.model_dump(exclude_unset=True))
            except ValidationError:
                raise ByteBotAPIError("ByteBot SSE event does not match the expected contract.") from None
            events.append(event)
            result = event.Result
            if result is None:
                continue
            if result.ChatId != request.chatId:
                raise ByteBotAPIError("ByteBot stream returned a different conversation ID.")
            message = result.Message
            if message is not None and message.Role != 1 and message.Content is not None:
                content = message.Content
                if content.Type in (1, 2) and content.Text is not None:
                    text = content.Text
                    if text.startswith("{"):
                        try:
                            wrapped = json.loads(text)
                        except json.JSONDecodeError:
                            wrapped = None
                        if isinstance(wrapped, dict) and isinstance(wrapped.get("output"), str):
                            text = wrapped["output"]
                    key = (message.MessageId, content.Type)
                    texts[key] = text if request.fullContent else texts.get(key, "") + text
            if result.Finished:
                return ChatResponse(chatId=result.ChatId, text="".join(texts.values()), events=events)
        raise ByteBotAPIError("ByteBot stream ended without Finished=true; no complete answer was received.")
