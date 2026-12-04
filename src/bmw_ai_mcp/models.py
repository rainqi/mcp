from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, SecretStr, StringConstraints

NonBlank = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]
IdentityValue = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"\S")]


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Identity(InputModel):
    requestId: IdentityValue = Field(description="调用方维护的 req- 标识，同一用户会话沿用；不同用户隔离。")
    bizPerson: IdentityValue = Field(description="调用方维护的匿名 user- 标识，不传手机号或 openid。")


class CreateConversation(Identity):
    ext: dict[str, str] | None = None


class EndConversation(Identity):
    chatId: NonBlank
    reason: str | None = None
    ext: dict[str, str] | None = None


class InputContent(InputModel):
    type: Literal[1, 9] = 1
    text: NonBlank
    variables: dict[str, str] | None = None
    customVariables: dict[str, str] | None = None


class HistoryContent(InputModel):
    type: Literal[1, 2]
    text: str
    role: Literal[1, 2]


class ChatRequest(Identity):
    chatId: NonBlank
    inputContent: InputContent
    messageId: NonBlank | None = None
    historyContents: list[HistoryContent] | None = None
    fullContent: bool = False


class UpstreamModel(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)


class GatewayEnvelope(UpstreamModel):
    code: int | str
    data: JsonValue = None
    success: bool | None = None


class Signature(UpstreamModel):
    tenantId: NonBlank
    companyId: NonBlank
    signature: SecretStr = Field(min_length=1)
    date: NonBlank
    bytebotId: NonBlank | int


class APIError(UpstreamModel):
    Code: str | int | None = None
    Message: str | None = None


class ResponseMetadata(UpstreamModel):
    RequestId: NonBlank
    Error: APIError | None = None


class ByteBotEnvelope(UpstreamModel):
    ResponseMetadata: ResponseMetadata
    Result: dict[str, JsonValue] | None = None
    Error: APIError | None = None


class MessageContent(UpstreamModel):
    Type: int
    Text: str | None = None


class ConversationMessage(UpstreamModel):
    MessageId: NonBlank | None = None
    Content: MessageContent | None = None
    Role: Literal[1, 2] | None = None


class CreatedConversation(UpstreamModel):
    ChatId: NonBlank
    Existed: bool | None = None
    CommonQuestions: list[str] | None = None
    Messages: list[ConversationMessage] | None = None
    Ext: dict[str, str] | None = None


class CreateResponse(UpstreamModel):
    ResponseMetadata: ResponseMetadata
    Result: CreatedConversation


class EndedConversation(UpstreamModel):
    ChatId: NonBlank
    Ended: bool
    Ext: dict[str, str] | None = None


class EndResponse(UpstreamModel):
    ResponseMetadata: ResponseMetadata
    Result: EndedConversation


class StreamMessage(ConversationMessage):
    MessageId: NonBlank


class StreamResult(UpstreamModel):
    ChatId: NonBlank
    Finished: bool
    Message: StreamMessage | None = None


class StreamEvent(UpstreamModel):
    ResponseMetadata: ResponseMetadata
    Result: StreamResult | None = None


class ChatResponse(BaseModel):
    chatId: NonBlank
    text: str
    finished: Literal[True] = True
    events: list[StreamEvent] = Field(description="原始 SSE 事件，保留卡片、多模态、推荐问题等字段；不是合并后的消息。")
