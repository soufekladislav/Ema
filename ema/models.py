"""EMA V0.1. Explicitly scoped persistence; SQLite for local tests, MariaDB in production."""
from datetime import datetime, timezone
from sqlalchemy import (
    Boolean, DateTime, ForeignKey, Index, Integer, BigInteger, LargeBinary,
    Numeric, String, Text, UniqueConstraint, create_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(190), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    superadmin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)


class Organization(Base):
    __tablename__ = "organizations"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Membership(Base):
    __tablename__ = "memberships"
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False, default="member")
    __table_args__ = (UniqueConstraint("organization_id", "user_id"),)


class Project(Base):
    __tablename__ = "projects"
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(190), nullable=False)
    status: Mapped[str] = mapped_column(String(40), default="planning", nullable=False)
    kind: Mapped[str] = mapped_column(String(20), default="other", nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    __table_args__ = (Index("ix_project_org", "organization_id"),)


class ProjectGrant(Base):
    __tablename__ = "project_grants"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    role: Mapped[str] = mapped_column(String(20), default="viewer", nullable=False)
    __table_args__ = (UniqueConstraint("project_id", "user_id"),)


class Company(Base):
    __tablename__ = "companies"
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(190), nullable=False)
    ico: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    email: Mapped[str] = mapped_column(String(190), default="", nullable=False)
    phone: Mapped[str] = mapped_column(String(60), default="", nullable=False)
    notes: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    __table_args__ = (Index("ix_company_org", "organization_id"),)


class Contact(Base):
    __tablename__ = "contacts"
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id", ondelete="SET NULL"))
    name: Mapped[str] = mapped_column(String(190), nullable=False)
    email: Mapped[str] = mapped_column(String(190), default="", nullable=False)
    phone: Mapped[str] = mapped_column(String(60), default="", nullable=False)
    # Source and extra CSV fields are preserved within the same organization boundary.
    metadata_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    __table_args__ = (Index("ix_contact_org", "organization_id"),)


class ContactOrigin(Base):
    """Provenance of a canonical CRM contact. Not a second contact database."""
    __tablename__ = "contact_origins"
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    contact_id: Mapped[int] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"), nullable=False)
    source_site: Mapped[str] = mapped_column(String(250), nullable=False)
    source_kind: Mapped[str] = mapped_column(String(40), nullable=False)
    external_id: Mapped[str] = mapped_column(String(190), nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    __table_args__ = (
        UniqueConstraint("organization_id", "source_site", "source_kind", "external_id"),
        Index("ix_crm_origin_contact", "organization_id", "contact_id"),
    )



class CompanyOrigin(Base):
    """One source assertion for a CRM company, not a duplicate company record."""
    __tablename__ = "company_origins"
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    source_site: Mapped[str] = mapped_column(String(250), nullable=False)
    source_kind: Mapped[str] = mapped_column(String(40), nullable=False)
    external_id: Mapped[str] = mapped_column(String(190), nullable=False)
    metadata_json: Mapped[str | None] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    __table_args__ = (
        UniqueConstraint("organization_id", "source_site", "source_kind", "external_id"),
        Index("ix_crm_company_origin", "organization_id", "company_id"),
    )



class FreshCoreSource(Base):
    """A web-to-company mapping. Credential encrypted; never expose it in UI/logs."""
    __tablename__ = "fresh_core_sources"
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    site_url: Mapped[str] = mapped_column(String(250), nullable=False)
    credential: Mapped[str] = mapped_column(Text, nullable=False)
    users_after_id: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    forms_after_id: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str] = mapped_column(String(240), default="", nullable=False)
    __table_args__ = (
        UniqueConstraint("organization_id", "site_url"),
        Index("ix_core_source_org", "organization_id"),
    )


class Opportunity(Base):
    __tablename__ = "opportunities"
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id", ondelete="SET NULL"))
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"))
    title: Mapped[str] = mapped_column(String(190), nullable=False)
    stage: Mapped[str] = mapped_column(String(24), default="lead", nullable=False)
    value: Mapped[float | None] = mapped_column(Numeric(14, 2))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    __table_args__ = (Index("ix_opp_org", "organization_id"),)


class Task(Base):
    __tablename__ = "tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    # Nullable for additive migration of existing MariaDB installations.
    description: Mapped[str | None] = mapped_column(Text, default="", nullable=True)
    due_at: Mapped[datetime | None] = mapped_column(DateTime)
    done: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    __table_args__ = (Index("ix_task_org", "organization_id"),)


class ChatMessage(Base):
    __tablename__ = "chat_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    __table_args__ = (Index("ix_chat_scope", "organization_id", "project_id", "id"),)


class AIEngineConnection(Base):
    """One platform-wide encrypted API credential; never visible in GET responses."""
    __tablename__ = "ai_engine_connections"
    id: Mapped[int] = mapped_column(primary_key=True)
    encrypted_key: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    check_status: Mapped[str] = mapped_column(String(40), default="not_tested", nullable=False)


class AssistantThread(Base):
    """Private per-user conversation, optionally scoped to a permitted project."""
    __tablename__ = "assistant_threads"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"))
    title: Mapped[str] = mapped_column(String(120), default="Nový rozhovor", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    __table_args__ = (Index("ix_assistant_thread_user_date", "user_id", "updated_at"),)


class AssistantMessageAttempt(Base):
    """One attempt per nonce: no automatic second billable call on timeout."""
    __tablename__ = "assistant_message_attempts"
    id: Mapped[int] = mapped_column(primary_key=True)
    nonce: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    thread_id: Mapped[int] = mapped_column(ForeignKey("assistant_threads.id", ondelete="CASCADE"), nullable=False)
    state: Mapped[str] = mapped_column(String(24), default="pending", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)


class AssistantTurn(Base):
    """Personal AI conversation. Kept separate from shared project/team notes."""
    __tablename__ = "assistant_turns"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    thread_id: Mapped[int | None] = mapped_column(ForeignKey("assistant_threads.id", ondelete="SET NULL"))
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    __table_args__ = (Index("ix_assistant_user_project", "user_id", "project_id", "id"),)


class Mailbox(Base):
    __tablename__ = "mailboxes"
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    label: Mapped[str] = mapped_column(String(120), nullable=False)
    address: Mapped[str] = mapped_column(String(190), nullable=False)
    username: Mapped[str] = mapped_column(String(190), nullable=False)  # IMAP login
    smtp_username: Mapped[str] = mapped_column(String(190), default="", nullable=False)
    signature_html: Mapped[str] = mapped_column(Text, default="", nullable=False)
    imap_host: Mapped[str] = mapped_column(String(190), nullable=False)
    imap_port: Mapped[int] = mapped_column(Integer, default=993)
    smtp_host: Mapped[str] = mapped_column(String(190), nullable=False)
    smtp_port: Mapped[int] = mapped_column(Integer, default=465)
    credential: Mapped[str] = mapped_column(Text, nullable=False)  # Fernet ciphertext
    status: Mapped[str] = mapped_column(String(24), default="not_synced", nullable=False)
    sync_error: Mapped[str] = mapped_column(String(400), default="", nullable=False)
    last_sync: Mapped[datetime | None] = mapped_column(DateTime)
    # Snapshot of IMAP INBOX message count; not the size of our metadata index.
    server_message_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    __table_args__ = (Index("ix_mailbox_org", "organization_id"),)


class MailboxConnectionCheck(Base):
    """Most recent real IMAP/SMTP authentication check, no credentials or mail data."""
    __tablename__ = "mailbox_connection_checks"
    id: Mapped[int] = mapped_column(primary_key=True)
    mailbox_id: Mapped[int] = mapped_column(ForeignKey("mailboxes.id", ondelete="CASCADE"),
                                           nullable=False, unique=True)
    imap_ok: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    smtp_ok: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    imap_detail: Mapped[str] = mapped_column(String(240), default="", nullable=False)
    smtp_detail: Mapped[str] = mapped_column(String(240), default="", nullable=False)
    checked_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)


class MailboxView(Base):
    """Per-user mailbox order and inclusion in the combined inbox."""
    __tablename__ = "mailbox_views"
    id: Mapped[int] = mapped_column(primary_key=True)
    mailbox_id: Mapped[int] = mapped_column(ForeignKey("mailboxes.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    position: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    included: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    __table_args__ = (UniqueConstraint("mailbox_id", "user_id"), Index("ix_mailbox_view_user", "user_id"),)


class MailFolderView(Base):
    """Per-user display order, never an IMAP folder reorganization."""
    __tablename__ = "mail_folder_views"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    mailbox_id: Mapped[int] = mapped_column(ForeignKey("mailboxes.id", ondelete="CASCADE"), nullable=False)
    folder_id: Mapped[int] = mapped_column(ForeignKey("mail_folders.id", ondelete="CASCADE"), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    __table_args__ = (
        UniqueConstraint("user_id", "folder_id"),
        Index("ix_folder_order_user_mailbox", "user_id", "mailbox_id", "position"),
    )


class MailboxGrant(Base):
    __tablename__ = "mailbox_grants"
    id: Mapped[int] = mapped_column(primary_key=True)
    mailbox_id: Mapped[int] = mapped_column(ForeignKey("mailboxes.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    can_send: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    __table_args__ = (UniqueConstraint("mailbox_id", "user_id"),)


class MailFolder(Base):
    __tablename__ = "mail_folders"
    id: Mapped[int] = mapped_column(primary_key=True)
    mailbox_id: Mapped[int] = mapped_column(ForeignKey("mailboxes.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(190), nullable=False, default="INBOX")
    # IMAP LIST flags identify \All / \Trash; names remain server encoded for SELECT.
    special_use: Mapped[str] = mapped_column(String(190), default="", nullable=False)
    delimiter: Mapped[str] = mapped_column(String(10), default="/", nullable=False)
    uidvalidity: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_uid: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    __table_args__ = (UniqueConstraint("mailbox_id", "name"),)


class MailMessage(Base):
    __tablename__ = "mail_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    mailbox_id: Mapped[int] = mapped_column(ForeignKey("mailboxes.id", ondelete="CASCADE"), nullable=False)
    folder_id: Mapped[int] = mapped_column(ForeignKey("mail_folders.id", ondelete="CASCADE"), nullable=False)
    uidvalidity: Mapped[int] = mapped_column(Integer, nullable=False)
    uid: Mapped[int] = mapped_column(Integer, nullable=False)
    message_id: Mapped[str] = mapped_column(String(240), default="", nullable=False)
    subject: Mapped[str] = mapped_column(String(500), default="", nullable=False)
    sender: Mapped[str] = mapped_column(String(500), default="", nullable=False)
    recipients: Mapped[str] = mapped_column(String(600), default="", nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    flags: Mapped[str] = mapped_column(String(160), default="", nullable=False)
    moved: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id", ondelete="SET NULL"))
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    __table_args__ = (UniqueConstraint("folder_id", "uidvalidity", "uid"), Index("ix_mail_box_date", "mailbox_id", "id"))


class MailHarvestCursor(Base):
    """Resumable read-only IMAP UID progress, independent of inbox display cursor."""
    __tablename__ = "mail_harvest_cursors"
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    mailbox_id: Mapped[int] = mapped_column(ForeignKey("mailboxes.id", ondelete="CASCADE"), nullable=False)
    folder_name: Mapped[str] = mapped_column(String(190), nullable=False)
    uidvalidity: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    last_uid: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    complete: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    scanned: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    new_contacts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reviewed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str] = mapped_column(String(200), default="", nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    __table_args__ = (
        UniqueConstraint("mailbox_id", "folder_name"),
        Index("ix_mail_harvest_org", "organization_id", "mailbox_id"),
    )


class MailHarvestReview(Base):
    """Candidates excluded from automatic CRM entry, retained for human review."""
    __tablename__ = "mail_harvest_reviews"
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    mailbox_id: Mapped[int] = mapped_column(ForeignKey("mailboxes.id", ondelete="CASCADE"), nullable=False)
    email: Mapped[str] = mapped_column(String(190), nullable=False)
    name: Mapped[str] = mapped_column(String(190), default="", nullable=False)
    reason: Mapped[str] = mapped_column(String(36), nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    occurrences: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    __table_args__ = (
        UniqueConstraint("mailbox_id", "email"),
        Index("ix_mail_harvest_reviews_org", "organization_id", "mailbox_id"),
    )


class MailUserState(Base):
    """Personal read/star actions in Ema; never modify the remote IMAP mailbox."""
    __tablename__ = "mail_user_states"
    id: Mapped[int] = mapped_column(primary_key=True)
    mail_id: Mapped[int] = mapped_column(ForeignKey("mail_messages.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    read_override: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    starred: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    __table_args__ = (UniqueConstraint("mail_id", "user_id"), Index("ix_mail_state_user", "user_id"),)


class Outbound(Base):
    __tablename__ = "outbound"
    id: Mapped[int] = mapped_column(primary_key=True)
    nonce: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    mailbox_id: Mapped[int] = mapped_column(ForeignKey("mailboxes.id", ondelete="CASCADE"), nullable=False)
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    recipient: Mapped[str] = mapped_column(String(500), nullable=False)
    subject: Mapped[str] = mapped_column(String(500), nullable=False)
    state: Mapped[str] = mapped_column(String(20), default="sending", nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)


class Audit(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int | None] = mapped_column(ForeignKey("organizations.id"))
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    action: Mapped[str] = mapped_column(String(90), nullable=False)
    target: Mapped[str] = mapped_column(String(150), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)



class OpsIncident(Base):
    """Redacted exception occurrence, never paths, payloads or traceback."""
    __tablename__ = "ops_incidents"
    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[str] = mapped_column(String(40), unique=True, nullable=False)
    endpoint: Mapped[str] = mapped_column(String(90), default="unknown", nullable=False)
    category: Mapped[str] = mapped_column(String(32), default="unexpected_error", nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    __table_args__ = (Index("ix_ops_incidents_time", "occurred_at"),)


class OpsDeployment(Base):
    """Actual operator-recorded deployment fingerprint, never a GitHub merge."""
    __tablename__ = "ops_deployments"
    id: Mapped[int] = mapped_column(primary_key=True)
    sha: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    source: Mapped[str] = mapped_column(String(32), default="unknown", nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    label: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    __table_args__ = (Index("ix_ops_deployments_time", "recorded_at"),)


class OpsJobRun(Base):
    """Non-sensitive summary of explicit CLI sync job execution."""
    __tablename__ = "ops_job_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(20), default="running", nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    processed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    __table_args__ = (Index("ix_ops_jobs_name_time", "name", "started_at"),)


def make_session(database_url):
    engine = create_engine(database_url, pool_pre_ping=True, pool_recycle=1800)
    return engine, sessionmaker(bind=engine, expire_on_commit=False)