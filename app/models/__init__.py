"""ORM models. Importing this package registers everything on Base.metadata, which is
what Alembic's autogenerate diffs against."""

from app.models.account import (
    AuthSession,
    EmailCode,
    EmailSend,
    SyncRecord,
    UsedRefreshToken,
    User,
    VerifyCall,
)
from app.models.announcement import Announcement
from app.models.chat import ChatConversation, ChatMessage, ChatPrompt, ChatRequest
from app.models.plan import PlanGrant
from app.models.push import PushBookVersion, PushDevice, PushOutbox, PushPreference, PushUserBook
from app.models.stats import (
    BookDownloads,
    ServerSample,
    TrafficError,
    TrafficHour,
    TrafficPeople,
)
from app.models.store_purchase import StoreHealth, StorePurchase
from app.models.library import (
    Author,
    Book,
    ImportLog,
    Language,
    Library,
    LibraryWork,
    Page,
    Section,
    ShamelaCollection,
    Subject,
    Work,
    WorkSubject,
)

__all__ = [
    "AuthSession",
    "EmailCode",
    "EmailSend",
    "SyncRecord",
    "UsedRefreshToken",
    "User",
    "VerifyCall",
    "Author",
    "Book",
    "Announcement",
    "ChatConversation",
    "ChatMessage",
    "ChatPrompt",
    "ChatRequest",
    "PlanGrant",
    "PushBookVersion",
    "PushDevice",
    "PushOutbox",
    "PushPreference",
    "PushUserBook",
    "ImportLog",
    "Language",
    "Library",
    "LibraryWork",
    "Page",
    "Section",
    "ShamelaCollection",
    "Subject",
    "Work",
    "WorkSubject",
    "BookDownloads",
    "ServerSample",
    "TrafficError",
    "TrafficHour",
    "TrafficPeople",
    "StoreHealth",
    "StorePurchase",
]
