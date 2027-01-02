"""Application configuration, loaded from the environment (and .env in development).

Every path is resolved to an absolute path against the repo root at startup. That's what
lets `BOOKS_ROOT=data/books` mean the same thing on this Mac and on the Linux VPS without
anyone editing a config file — and it's what the download endpoint will later compare
against to prove a resolved file actually lives inside the library.
"""

from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str

    books_root: Path = Path("data/books")
    covers_root: Path = Path("data/covers")

    api_host: str = "127.0.0.1"
    api_port: int = 8000
    log_level: str = "INFO"

    # Websites allowed to call the API from a browser (CORS). The public site is served
    # from its own domain, so without this the browser blocks its requests to api.*.
    # Env override is a JSON list, e.g. CORS_ORIGINS='["https://www.example.com"]'.
    cors_origins: list[str] = [
        "https://www.thaqalaynlibrary.com",
        "https://thaqalaynlibrary.com",
    ]
    # Also allow http://localhost:<any port> / 127.0.0.1, for developing the site locally.
    cors_allow_localhost: bool = True

    # The conversion workbench's drafts folder (shared with the workbench container) and
    # its public address, for the admin panel's review list (/admin/drafts).
    workbench_root: Path = Path("data/workbench")
    workbench_url: str = "https://convert.thaqalaynlibrary.com"

    # The chatbot prototype (POST /api/chat): the question is embedded by the embedder
    # container, searched in Qdrant, and answered by Gemini from the passages found.
    # Off until GEMINI_API_KEY and QDRANT_API_KEY are set.
    gemini_api_key: str = ""
    # Free tier (per Google Cloud project): each flash-lite model has 500 requests a day and
    # 15 a minute, the flash models 20 a day and 5 a minute. A question takes one request on
    # each lite model: the answer here, the rewrite on the other.
    gemini_chat_model: str = "gemini-3.1-flash-lite"
    # Tried in order when the model above is busy (503), over quota (429) or too slow.
    gemini_fallback_models: str = "gemini-3.5-flash-lite,gemini-3.6-flash,gemini-3.8-flash"
    gemini_attempt_timeout: float = 45.0  # seconds one model gets before the next is tried
    # The paid backup (app/services/chat_backup.py), asked after every Gemini model above refused
    # or failed. Off until OPENAI_API_KEY is set. A question costs it about $0.001.
    openai_api_key: str = ""
    chat_backup_model: str = "gpt-6-luna"
    chat_backup_monthly_usd: float = 5.0  # spent in a calendar month (UTC), then it stops
    chat_backup_daily_limit: int = 300  # questions a day above CHAT_GLOBAL_DAILY_LIMIT
    chat_backup_input_usd: float = 0.10  # the model's prices, per million tokens
    chat_backup_output_usd: float = 0.50
    qdrant_url: str = "http://thaqalayn-qdrant:6333"
    qdrant_api_key: str = ""
    qdrant_collection: str = "library_bge_m3"
    embedder_url: str = "http://thaqalayn-embedder:8080"
    chat_passages: int = 12  # passages sent to Gemini with the question
    # Before the search, a cheap model turns the user's message into search texts written
    # the way the books would say it (CHAT_REWRITE=false: search the message as typed).
    # Seconds a catalogue answer (works list, work details) is reused before asking the
    # database again (CATALOG_CACHE_SECONDS; 0 turns the cache off).
    catalog_cache_seconds: float = 60
    chat_keep_warm: bool = True  # a search every 90 s, so the first question is not the slow one
    chat_rewrite: bool = True
    gemini_rewrite_model: str = "gemini-3.5-flash-lite"
    # Tried in order when the rewrite model is busy or over quota (comma-separated).
    gemini_rewrite_fallback_models: str = "gemini-3.1-flash-lite"
    # The rewrite's exact keywords also go to the library's word search (CHAT_WORD_SEARCH).
    chat_word_search: bool = True
    # A cheap model picks the best passages among the candidates (CHAT_RERANK=false: the
    # merged order). CHAT_CANDIDATES: passages the vector search brings for it to choose from.
    # Off by default: it costs a request per question, and the answer model reads
    # CHAT_PASSAGES of the merged list instead.
    chat_rerank: bool = False
    gemini_rerank_model: str = "gemini-3.5-flash-lite"
    chat_candidates: int = 20
    # Limits that keep the free Gemini quota from running out (app/services/chat_limits.py);
    # 0 = no limit. A question costs two Gemini calls (rewrite and answer).
    chat_daily_limit: int = 10  # questions per asker per day (midnight Pacific)
    chat_explain_daily_limit: int = 2  # "explain this page" per asker per day
    # The plus plan (app/services/plans.py), and how many of everyone's questions are kept for
    # its users at the end of a busy day (at most 10 for each of them).
    # A plus user's questions are not counted in, nor stopped by, everyone's daily total.
    chat_plus_daily_limit: int = 50
    # On a day a plus user needs more: up to this many above the limit, out of the questions
    # they left unused in the six days before (0 = no extra). Not promised in the stores.
    chat_plus_extra: int = 50
    chat_plus_explain_daily_limit: int = 15
    chat_plus_reserve: int = 50
    # The paid backup's cost for plus users, apart from CHAT_BACKUP_MONTHLY_USD: dollars a
    # calendar month for each user who was on plus in it, shared by all of them.
    chat_plus_monthly_usd: float = 2.5
    # "Explain this page" and "ask inside this book" (a request with `bookId`), on any plan.
    chat_page_features: bool = False
    chat_per_minute: int = 3  # questions per asker per minute
    chat_global_daily_limit: int = 450  # questions per day for everyone (500 free requests a model)
    chat_max_chars: int = 500  # longest question
    chat_history_messages: int = 6  # earlier messages the model sees in a follow-up
    chat_max_messages: int = 40  # per conversation, then the user starts a new one
    chat_max_conversations: int = 100  # per user

    # Push notifications (app/services/push_service.py). With the four APNS_* settings empty
    # the sender does nothing: notifications are marked skipped. APNS_KEY is the text of the
    # .p8 key file ("\\n" for line breaks is accepted).
    apns_key_id: str = ""
    apns_team_id: str = ""
    apns_bundle_id: str = ""
    apns_key: str = ""
    # Only when Apple gave a key for one environment: the key for devices of builds run from
    # Xcode ("sandbox"). Used when both are set; otherwise APNS_KEY serves every device.
    apns_sandbox_key_id: str = ""
    apns_sandbox_key: str = ""
    push_worker: bool = True  # the background loop that sends and watches the catalog
    push_digest_hour: int = 10  # local hour of the daily new-books digest

    # Accounts (docs/accounts_sync_spec.md). Sign-in codes are stored as HMAC-SHA256 keyed
    # with this pepper; without it, sign-in is switched off (503).
    auth_code_pepper: str = ""
    # The App Store review account: this email gets no email and accepts this fixed code.
    # Empty: no bypass.
    review_email: str = ""
    review_code: str = ""
    # Providers tried in order to send a code (cloudflare, brevo, resend; "console"
    # writes the code to the server log instead, for development and testing). A
    # provider without its key is skipped.
    email_providers: str = "cloudflare,brevo,resend"
    # Sign-in emails for everyone together per day (UTC); past it /auth/email/start answers
    # 429, so a flood from many addresses can't use up the email quota. 0 = no limit.
    auth_daily_email_limit: int = 2000
    # What each email service allows per day, for the bars of /admin/stats (only shown there).
    email_daily_limits: str = "cloudflare=2000,brevo=300"
    # «نتائج قريبة», GET /api/search/near (docs/near_search_api.md). Off: it answers
    # {"status": "off", "items": []} without touching the database, and the apps hide the group.
    near_search: bool = False
    # The interactive API docs (/docs, /redoc, /openapi.json). Set API_DOCS=false in
    # production once nobody needs them.
    api_docs: bool = True
    # Cloudflare Email Sending: the account id and an API token with "Email Sending: Edit"
    # ("Account Analytics: Read" too, for the delivery results of /admin/stats).
    cloudflare_account_id: str = ""
    cloudflare_email_token: str = ""
    brevo_api_key: str = ""
    resend_api_key: str = ""
    email_from: str = "مكتبة الثقلين <noreply@thaqalaynlibrary.com>"

    # Guards the /admin control panel (HTTP Basic). Required, no default -- an admin
    # panel with a guessable or absent credential is worse than no panel at all.
    admin_username: str
    admin_password: str

    @field_validator("books_root", "covers_root", "workbench_root")
    @classmethod
    def _resolve_against_repo_root(cls, value: Path) -> Path:
        """Relative paths are interpreted relative to the repo, not the working directory —
        so the API behaves identically whether it's started from the repo root, from a
        systemd unit, or from inside a container."""
        return value if value.is_absolute() else (REPO_ROOT / value).resolve()

    @property
    def alembic_database_url(self) -> str:
        """Alembic runs its own async engine; this exists so the sync driver form is a
        single obvious place to change if that ever stops being true."""
        return self.database_url


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
