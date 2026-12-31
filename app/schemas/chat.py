"""Request and response of POST /api/chat (the chatbot prototype)."""

from __future__ import annotations

import uuid

from pydantic import BaseModel, Field, model_validator


class ChatIn(BaseModel):
    # May be left out only with `sequence`: then the open page is explained.
    message: str = Field("", max_length=2000)
    # Ask inside one book (plus plan): the answer comes from this book's volumes only. With
    # `sequence`, about the page the reader has open.
    bookId: str | None = Field(None, pattern=r"^\d{1,9}$")
    sequence: int | None = Field(None, ge=1, le=1_000_000)
    # Continue this chat (the model sees its earlier messages). Omit to start a new one: its
    # id comes back in the answer.
    conversationId: uuid.UUID | None = None

    @model_validator(mode="after")
    def _page_of_a_book(self) -> ChatIn:
        if self.sequence is not None and self.bookId is None:
            raise ValueError("sequence needs bookId")
        return self


class ChatSource(BaseModel):
    n: int  # the number the answer cites it by: [n]
    bookId: str
    title: str
    author: str | None = None  # the book's author, as the catalogue names them
    volume: str | None = None  # as the book's metadata gives it
    page: str | None = None  # the printed page label
    sequence: int  # the page's position in the book: GET /api/books/{bookId}/pages/{sequence}
    text: str  # the passage itself (a ~220-word chunk of that page)
    score: float
    # "meaning" (vector search), "words" (exact word search), "page" (the page the user cited)
    # or "catalog" (a book request)
    foundBy: str | None = None
    # "passage", or "book": the answer recommends the book itself. `sequence` is then its first
    # page, `page` null and `text` a line about it (subject, volumes); workId is the whole title.
    kind: str = "passage"
    workId: str | None = None


class ChatUsage(BaseModel):
    promptTokens: int | None = None
    outputTokens: int | None = None
    thoughtsTokens: int | None = None
    totalTokens: int | None = None


class ChatQuota(BaseModel):
    limit: int  # questions per day (0 = no limit)
    remaining: int  # left today, after this one
    resetAt: str  # when the day's count starts again (UTC, ISO 8601)


class ExplainQuota(BaseModel):
    limit: int  # pages explained per day (0 = no limit)
    remaining: int


class ChatQuotaOut(ChatQuota):
    """GET /api/chat/quota: what the asker may do now, without asking a question."""

    maxChars: int  # longest question (0 = no limit)
    plan: str = "free"  # free | plus
    # the end of the paid period, as the store says it, or of the days given (UTC, ISO 8601)
    planUntil: str | None = None
    planSource: str | None = None  # apple | google | manual; on free only with billing_problem
    willRenew: bool | None = None  # null: not known, or given by hand
    planStatus: str | None = None  # active | grace | billing_problem; null on free
    # Whether "explain this page" and "ask inside this book" are offered at all; while false,
    # the app shows neither, `explain` is 0 and 0, and a request with `bookId` is a 403.
    pageFeatures: bool = False
    explain: ExplainQuota  # "explain this page", counted apart from the questions
    askInBook: bool = False  # whether the plan allows questions inside one book
    blocked: str | None = None  # why a question would be refused now (the 429 `code`), else null


class ChatOut(BaseModel):
    id: int  # the log row: quote it when reporting a bad answer
    status: str  # ok | no_results
    answer: str | None
    sources: list[ChatSource]
    model: str
    usage: ChatUsage
    # What was searched besides the message itself (the rewrite step's texts)
    searchQueries: list[str] = []
    timings: dict[str, int]
    quota: ChatQuota | None = None
    conversationId: str | None = None  # the chat this question and answer were added to
    messageId: int | None = None  # the answer's message in that chat


class ConversationOut(BaseModel):
    id: str
    title: str
    createdAt: str
    updatedAt: str


class ConversationList(BaseModel):
    items: list[ConversationOut]
    # Pass as `before` to get the next (older) page; null at the end.
    nextBefore: str | None = None


class MessageOut(BaseModel):
    id: int
    role: str  # user | assistant
    text: str  # an assistant message with status "no_results" has an empty text
    status: str | None = None  # assistant: ok | no_results
    sources: list[ChatSource] = []
    createdAt: str


class ConversationDetail(ConversationOut):
    messages: list[MessageOut]


class RenameIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=120)
