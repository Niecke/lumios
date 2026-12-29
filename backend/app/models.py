from flask_sqlalchemy import SQLAlchemy
from password_handler import hash_password, password_hasher, verify_password
from argon2.exceptions import VerifyMismatchError
from config import MIN_PASSWORD_LENGTH, SUBSCRIPTION_LIMITS
from datetime import datetime, timedelta, timezone
from flask_migrate import Migrate
import enum
import uuid as uuid_module
from tracing import traced
from sqlalchemy.types import TypeDecorator, LargeBinary


class UUIDBinary(TypeDecorator):
    """Store a UUID as 16 bytes (BYTEA in PostgreSQL) — compact, no integer overflow risk."""

    impl = LargeBinary(16)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, uuid_module.UUID):
            return value.bytes
        return uuid_module.UUID(str(value)).bytes

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return uuid_module.UUID(bytes=bytes(value))



# An unfinished watermark run older than this is considered lost (not active)
WATERMARK_RUN_STALE_AFTER = timedelta(hours=6)

db = SQLAlchemy()
migrate = Migrate()


class SubscriptionType(enum.Enum):
    free = "free"
    standard = "standard"
    premium = "premium"


class CustomerState(enum.Enum):
    none = "none"
    liked = "liked"


class NotificationType(enum.Enum):
    library_marked = "library_marked"
    library_viewed = "library_viewed"
    ticket_comment_added = "ticket_comment_added"
    upload_rejected = "upload_rejected"


roles_users = db.Table(
    "roles_users",
    db.Column("user_id", db.Integer(), db.ForeignKey("user.id")),
    db.Column("role_id", db.Integer(), db.ForeignKey("role.id")),
    db.Index("ix_roles_users_user_id", "user_id"),
    db.Index("ix_roles_users_role_id", "role_id"),
)


class Role(db.Model):
    id = db.Column(db.Integer(), primary_key=True)
    name = db.Column(db.String(80), unique=True)
    description = db.Column(db.String(255))


class User(db.Model):
    id = db.Column(db.Integer(), primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False)
    active = db.Column(db.Boolean(), nullable=False, default=True)
    activation_pending = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    activation_token = db.Column(db.String(64), nullable=True, unique=True)
    activation_token_created_at = db.Column(db.DateTime, nullable=True)
    account_type = db.Column(db.String(16), nullable=False, default="local")
    auth_string = db.Column(db.String(255), nullable=True)
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    last_login = db.Column(db.DateTime, nullable=True)
    deleted_at = db.Column(db.DateTime, nullable=True)
    agb_accepted_at = db.Column(db.DateTime, nullable=True)
    agb_version = db.Column(db.String(50), nullable=True)
    # Last password change; sessions and JWTs issued before it are rejected
    password_changed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    # UI language chosen by the user; NULL means no preference yet
    language = db.Column(db.String(5), nullable=True)
    is_system = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    subscription = db.Column(
        db.Enum(SubscriptionType, name="subscriptiontype"),
        nullable=False,
        default=SubscriptionType.free,
        server_default=SubscriptionType.free.value,
    )
    roles = db.relationship(
        "Role", secondary=roles_users, backref=db.backref("users", lazy="dynamic")
    )

    @property
    def is_authenticated(self):
        return self.active and self.deleted_at is None

    @property
    def effective_limits(self) -> dict:
        """Return the enforced limits for this user.

        The limits are defined solely by the user's subscription tier.
        """
        tier = SUBSCRIPTION_LIMITS[self.subscription.value]
        return {
            "max_libraries": tier["max_libraries"],
            "max_images_per_library": tier["max_images_per_library"],
            "max_storage_bytes": tier["max_storage_bytes"],
        }

    def set_password(self, password, *, invalidate_sessions=True):
        """Hash and store ``password``. Unless ``invalidate_sessions`` is False
        (a rehash of the same password), every session and JWT issued before
        now stops working."""
        if len(password) < MIN_PASSWORD_LENGTH:
            raise ValueError(f"Password needs to be longer than {MIN_PASSWORD_LENGTH}")
        self.account_type = "local"
        self.auth_string = hash_password(password)
        if invalidate_sessions:
            self.password_changed_at = datetime.now(timezone.utc)

    @property
    def password_changed_at_epoch(self) -> int | None:
        """``password_changed_at`` in whole UTC seconds (JWT ``iat`` precision)."""
        changed = self.password_changed_at
        if changed is None:
            return None
        if changed.tzinfo is None:
            changed = changed.replace(tzinfo=timezone.utc)
        return int(changed.timestamp())

    @traced()
    def verify_password(self, password):
        if self.account_type != "local" or not self.auth_string:
            return False
        try:
            password_hasher.verify(self.auth_string, password)
        except VerifyMismatchError:
            return False
        if password_hasher.check_needs_rehash(self.auth_string):
            self.set_password(password, invalidate_sessions=False)
            db.session.flush()
        return True


# Gallery passwords are passed on by chat or on paper, so their rule is separate
# from the account password (MIN_PASSWORD_LENGTH).
GALLERY_PASSWORD_MIN_LENGTH = 6
GALLERY_PASSWORD_MAX_LENGTH = 128


class Library(db.Model):
    __table_args__ = (
        db.Index("ix_library_user_id_created_at", "user_id", "created_at"),
    )

    id = db.Column(db.Integer(), primary_key=True)
    uuid = db.Column(
        db.String(36),
        unique=True,
        nullable=False,
        index=True,
        default=lambda: str(uuid_module.uuid4()),
    )
    user_id = db.Column(db.Integer(), db.ForeignKey("user.id"), nullable=False)
    name = db.Column(db.String(255), nullable=False)
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    archived_at = db.Column(db.DateTime, nullable=True)
    deleted_at = db.Column(db.DateTime, nullable=True)
    finished_at = db.Column(db.DateTime, nullable=True)
    use_original_as_preview = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    download_enabled = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    is_private = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    public_upload_enabled = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    # Argon2id hash of the optional gallery password; NULL = no password
    password_hash = db.Column(db.String(255), nullable=True)
    last_viewed_at = db.Column(db.DateTime, nullable=True)
    watermark_gcs_key = db.Column(db.String(512), nullable=True)
    cover_key = db.Column(db.String(512), nullable=True)
    watermark_scale = db.Column(db.Float, nullable=True)
    watermark_position = db.Column(db.String(32), nullable=True)
    # Progress of the last "apply watermark" run (one process_photo job per image)
    watermark_run_id = db.Column(db.String(36), nullable=True)
    watermark_run_total = db.Column(
        db.Integer(), nullable=False, default=0, server_default="0"
    )
    watermark_run_done = db.Column(
        db.Integer(), nullable=False, default=0, server_default="0"
    )
    watermark_run_failed = db.Column(
        db.Integer(), nullable=False, default=0, server_default="0"
    )
    watermark_run_started_at = db.Column(db.DateTime, nullable=True)

    photographer = db.relationship(
        "User", backref=db.backref("libraries", lazy="dynamic")
    )

    @property
    def has_password(self) -> bool:
        return self.password_hash is not None

    def set_password(self, password: str | None) -> None:
        """Set the gallery password; None removes it."""
        if password is None:
            self.password_hash = None
        else:
            # surrogatepass: JSON can carry a lone surrogate, which must not be a 500
            self.password_hash = hash_password(password.encode("utf-8", "surrogatepass"))

    def verify_password(self, password: str) -> bool:
        # No rehash on success: the customer cookies are bound to the hash, so a
        # new one would lock out every visitor who is already in.
        if self.password_hash is None:
            return False
        return verify_password(
            password.encode("utf-8", "surrogatepass"), self.password_hash
        )

    def to_dict(self):
        return {
            "id": self.id,
            "uuid": self.uuid,
            "name": self.name,
            "created_at": self.created_at.isoformat(),
            "archived_at": self.archived_at.isoformat() if self.archived_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "use_original_as_preview": self.use_original_as_preview,
            "download_enabled": self.download_enabled,
            "is_private": self.is_private,
            "public_upload_enabled": self.public_upload_enabled,
            "has_password": self.has_password,
            "watermark_gcs_key": self.watermark_gcs_key,
            "watermark_scale": self.watermark_scale,
            "watermark_position": self.watermark_position,
            "watermark_run": self.watermark_run_state(),
        }

    def watermark_run_is_stale(self, now: datetime | None = None) -> bool:
        """True once the last run started more than WATERMARK_RUN_STALE_AFTER ago.

        A stale run counts as lost: it is no longer active, so it never blocks
        re-applying the watermark (or keeps the SPA polling) for good.
        """
        started = self.watermark_run_started_at
        if started is None:
            return False
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        now = now or datetime.now(timezone.utc)
        return now - started >= WATERMARK_RUN_STALE_AFTER

    def watermark_run_state(self) -> dict | None:
        """Progress of the last watermark run, or None before the first one.

        done + failed is clamped to total: a job retried after it had already
        counted (dead worker) must not push the run past 100 %. A run older than
        WATERMARK_RUN_STALE_AFTER is not active, even if it never completed.
        """
        if self.watermark_run_id is None:
            return None
        total = self.watermark_run_total or 0
        done = min(self.watermark_run_done or 0, total)
        failed = min(self.watermark_run_failed or 0, total - done)
        return {
            "total": total,
            "done": done,
            "failed": failed,
            "active": done + failed < total and not self.watermark_run_is_stale(),
        }


class ImageProcessingStatus(enum.Enum):
    processing = "processing"
    ready = "ready"
    failed = "failed"


class ScanStatus(enum.Enum):
    """Result of the structural upload check run by the photo/video worker."""

    pending = "pending"
    clean = "clean"
    rejected = "rejected"


class Image(db.Model):
    __table_args__ = (
        db.Index(
            "ix_image_library_id_created_at",
            "library_id",
            "created_at",
            postgresql_where=db.text("deleted_at IS NULL"),
        ),
    )

    id = db.Column(db.Integer(), primary_key=True)
    uuid = db.Column(
        db.String(36),
        unique=True,
        nullable=False,
        index=True,
        default=lambda: str(uuid_module.uuid4()),
    )
    library_id = db.Column(db.Integer(), db.ForeignKey("library.id"), nullable=False)
    s3_key = db.Column(db.String(255), nullable=False)
    original_filename = db.Column(db.String(255), nullable=False)
    content_type = db.Column(db.String(32), nullable=False)
    size = db.Column(db.Integer(), nullable=False)
    width = db.Column(db.Integer(), nullable=True)
    height = db.Column(db.Integer(), nullable=True)
    customer_state = db.Column(
        db.Enum(CustomerState, name="customerstate"),
        nullable=False,
        default=CustomerState.none,
        server_default=CustomerState.none.value,
    )
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    deleted_at = db.Column(db.DateTime, nullable=True)
    is_external = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    # The upload path sets processing explicitly; rows created otherwise (and all
    # rows that existed before the photo worker) have their previews already.
    processing_status = db.Column(
        db.Enum(ImageProcessingStatus, name="imageprocessingstatus"),
        nullable=False,
        default=ImageProcessingStatus.ready,
        server_default=ImageProcessingStatus.ready.value,
    )
    # The upload path sets pending explicitly; rows created otherwise (and all
    # rows that existed before the upload check) count as checked.
    scan_status = db.Column(
        db.Enum(ScanStatus, name="scanstatus"),
        nullable=False,
        default=ScanStatus.clean,
        server_default=ScanStatus.clean.value,
    )
    scan_reason = db.Column(db.String(32), nullable=True)

    library = db.relationship("Library", backref=db.backref("images", lazy="dynamic"))

    def storage_path(
        self, variant: str = "originals", user_id: int | None = None
    ) -> str:
        """Build full object storage key for a variant: originals, previews, thumbs
        or quarantine (the original of a rejected upload).

        Pass user_id (the library owner) when it is known to avoid a lazy load
        of the library relationship.

        s3_key stores: {uuid}.{ext}
        Returns:       photos/{photographer_id}/{library_id}/{variant}/{uuid}.{ext}
        """
        uid = user_id if user_id is not None else self.library.user_id
        return f"photos/{uid}/{self.library_id}/{variant}/{self.s3_key}"

    def to_dict(
        self,
        original_url: str | None = None,
        preview_url: str | None = None,
        thumb_url: str | None = None,
    ):
        return {
            "id": self.id,
            "uuid": self.uuid,
            "filename": self.original_filename,
            "content_type": self.content_type,
            "size": self.size,
            "width": self.width,
            "height": self.height,
            "media_type": "photo",
            "processing_status": self.processing_status.value,
            "scan_status": self.scan_status.value,
            "scan_reason": self.scan_reason,
            "customer_state": self.customer_state.value,
            "is_external": self.is_external,
            "created_at": self.created_at.isoformat(),
            "original_url": original_url,
            "preview_url": preview_url,
            "thumb_url": thumb_url,
        }


class SupportTicketStatus(enum.Enum):
    open = "open"
    closed = "closed"


class SupportTicket(db.Model):
    id = db.Column(db.Integer(), primary_key=True)
    user_id = db.Column(
        db.Integer(), db.ForeignKey("user.id"), nullable=False, index=True
    )
    subject = db.Column(db.String(255), nullable=False)
    body = db.Column(db.Text(), nullable=False)
    status = db.Column(
        db.Enum(SupportTicketStatus, name="supportticketstatus"),
        nullable=False,
        default=SupportTicketStatus.open,
        server_default=SupportTicketStatus.open.value,
    )
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    user = db.relationship(
        "User", backref=db.backref("support_tickets", lazy="dynamic")
    )
    comments = db.relationship(
        "SupportTicketComment",
        backref="ticket",
        order_by="SupportTicketComment.created_at",
        lazy="select",
    )

    def to_dict(self):
        return {
            "id": self.id,
            "subject": self.subject,
            "body": self.body,
            "status": self.status.value,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "comments": [c.to_dict() for c in self.comments],
        }


class SupportTicketComment(db.Model):
    id = db.Column(db.Integer(), primary_key=True)
    ticket_id = db.Column(
        db.Integer(), db.ForeignKey("support_ticket.id"), nullable=False, index=True
    )
    body = db.Column(db.Text(), nullable=False)
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    def to_dict(self):
        return {
            "id": self.id,
            "body": self.body,
            "created_at": self.created_at.isoformat(),
        }


class Notification(db.Model):
    __table_args__ = (
        db.Index("ix_notification_user_id_created_at", "user_id", "created_at"),
    )

    id = db.Column(db.Integer(), primary_key=True)
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    seen_at = db.Column(db.DateTime, nullable=True)
    type = db.Column(
        db.Enum(NotificationType, name="notificationtype"),
        nullable=False,
    )
    user_id = db.Column(db.Integer(), db.ForeignKey("user.id"), nullable=False)
    related_object = db.Column(db.String(255), nullable=True)

    user = db.relationship("User", backref=db.backref("notifications", lazy="dynamic"))

    def to_dict(self):
        return {
            "id": self.id,
            "type": self.type.value,
            "created_at": self.created_at.isoformat(),
            "seen_at": self.seen_at.isoformat() if self.seen_at else None,
            "related_object": self.related_object,
        }


class Waitlist(db.Model):
    id = db.Column(db.Integer(), primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False)
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )


class VideoProcessingStatus(enum.Enum):
    uploading = "uploading"
    processing = "processing"
    ready = "ready"
    failed = "failed"


class Video(db.Model):
    __table_args__ = (
        db.Index(
            "ix_video_library_id_created_at",
            "library_id",
            "created_at",
            postgresql_where=db.text("deleted_at IS NULL"),
        ),
    )

    id = db.Column(db.Integer(), primary_key=True)
    uuid = db.Column(
        db.String(36),
        unique=True,
        nullable=False,
        index=True,
        default=lambda: str(uuid_module.uuid4()),
    )
    library_id = db.Column(db.Integer(), db.ForeignKey("library.id"), nullable=False)
    s3_key = db.Column(db.String(255), nullable=False)
    original_filename = db.Column(db.String(255), nullable=False)
    content_type = db.Column(db.String(32), nullable=False)
    size = db.Column(db.Integer(), nullable=False)
    width = db.Column(db.Integer(), nullable=True)
    height = db.Column(db.Integer(), nullable=True)
    duration_ms = db.Column(db.Integer(), nullable=True)
    video_codec = db.Column(db.String(32), nullable=True)
    audio_codec = db.Column(db.String(32), nullable=True)
    bitrate = db.Column(db.Integer(), nullable=True)
    processing_status = db.Column(
        db.Enum(VideoProcessingStatus, name="videoprocessingstatus"),
        nullable=False,
        default=VideoProcessingStatus.uploading,
        server_default=VideoProcessingStatus.uploading.value,
    )
    # The init path sets pending explicitly; rows created otherwise (and all
    # rows that existed before the upload check) count as checked.
    scan_status = db.Column(
        db.Enum(ScanStatus, name="scanstatus"),
        nullable=False,
        default=ScanStatus.clean,
        server_default=ScanStatus.clean.value,
    )
    scan_reason = db.Column(db.String(32), nullable=True)
    hevc_warning = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    customer_state = db.Column(
        db.Enum(CustomerState, name="customerstate"),
        nullable=False,
        default=CustomerState.none,
        server_default=CustomerState.none.value,
    )
    is_external = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    deleted_at = db.Column(db.DateTime, nullable=True)

    library = db.relationship("Library", backref=db.backref("videos", lazy="dynamic"))

    def storage_path(
        self, variant: str = "originals", user_id: int | None = None
    ) -> str:
        """Build full object storage key for a variant: originals, thumbs,
        uploads (staging key of the presigned PUT, until the upload check has
        written the checked bytes to originals) or quarantine (the original of
        a rejected upload).

        Pass user_id (the library owner) when it is known to avoid a lazy load
        of the library relationship.

        Videos have no previews/ variant — originals are served for streaming.
        Thumbnails are always JPEG regardless of the video container format.
        s3_key stores: {uuid}.{ext}
        Returns:       photos/{photographer_id}/{library_id}/{variant}/{...}
        """
        uid = user_id if user_id is not None else self.library.user_id
        if variant == "thumbs":
            base = self.s3_key.rsplit(".", 1)[0]
            return f"photos/{uid}/{self.library_id}/thumbs/{base}.jpg"
        return f"photos/{uid}/{self.library_id}/{variant}/{self.s3_key}"

    def to_dict(
        self,
        original_url: str | None = None,
        thumb_url: str | None = None,
    ):
        return {
            "id": self.id,
            "uuid": self.uuid,
            "filename": self.original_filename,
            "content_type": self.content_type,
            "size": self.size,
            "width": self.width,
            "height": self.height,
            "duration_ms": self.duration_ms,
            "media_type": "video",
            "processing_status": self.processing_status.value,
            "scan_status": self.scan_status.value,
            "scan_reason": self.scan_reason,
            "hevc_warning": self.hevc_warning,
            "customer_state": self.customer_state.value,
            "is_external": self.is_external,
            "created_at": self.created_at.isoformat(),
            "original_url": original_url,
            "preview_url": original_url,
            "thumb_url": thumb_url,
        }


class AuditLogType(enum.Enum):
    # System / user management
    user_created = "user_created"
    user_activated = "user_activated"
    user_deactivated = "user_deactivated"
    user_reactivated = "user_reactivated"
    user_deleted = "user_deleted"
    password_changed = "password_changed"
    password_set_by_admin = "password_set_by_admin"
    login_backend = "login_backend"
    login_frontend = "login_frontend"
    login_failed = "login_failed"
    activation_token_resent = "activation_token_resent"
    worker_job_retried = "worker_job_retried"
    worker_job_discarded = "worker_job_discarded"
    # Photographer actions
    library_created = "library_created"
    library_edited = "library_edited"
    library_deleted = "library_deleted"
    library_finished = "library_finished"
    library_downloaded = "library_downloaded"
    picture_uploaded = "picture_uploaded"
    picture_deleted = "picture_deleted"
    picture_downloaded = "picture_downloaded"
    video_uploaded = "video_uploaded"
    video_deleted = "video_deleted"
    video_downloaded = "video_downloaded"
    upload_rejected = "upload_rejected"
    # Admin / compliance
    gdpr_export = "gdpr_export"


class AuditLog(db.Model):
    id = db.Column(
        UUIDBinary(),
        primary_key=True,
        default=uuid_module.uuid4,
    )
    audit_type = db.Column(db.Enum(AuditLogType, name="auditlogtype"), nullable=False)
    ip_address = db.Column(db.String(45), nullable=True)
    audit_date = db.Column(
        db.DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        index=True,
    )
    creator_id = db.Column(
        db.Integer(), db.ForeignKey("user.id"), nullable=True, index=True
    )
    related_object_type = db.Column(db.String(16), nullable=True)
    related_object_id = db.Column(db.String(255), nullable=True)

    creator = db.relationship("User", backref=db.backref("audit_logs", lazy="dynamic"))


class JobRun(db.Model):
    id = db.Column(db.Integer(), primary_key=True)
    job_name = db.Column(db.String(100), nullable=False, index=True)
    ran_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    status = db.Column(db.String(16), nullable=False)
    records_affected = db.Column(db.Integer(), nullable=True)
    error_message = db.Column(db.Text(), nullable=True)


class WorkerHeartbeat(db.Model):
    """Last sign of life of a worker pod, per pipeline (written by entrypoint.py worker)."""

    __tablename__ = "worker_heartbeats"

    hostname = db.Column(db.String(255), primary_key=True)
    queue_name = db.Column(db.String(128), nullable=False, index=True)
    started_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    last_heartbeat = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )


class WorkerJobError(db.Model):
    """Last error line of a job run, kept beside the queue (its tables belong to Procrastinate)."""

    __tablename__ = "worker_job_errors"

    job_id = db.Column(db.BigInteger(), primary_key=True, autoincrement=False)
    queue_name = db.Column(db.String(128), nullable=False)
    task_name = db.Column(db.String(128), nullable=False)
    error_message = db.Column(db.Text(), nullable=False)
    created_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )


class Feedback(db.Model):
    id = db.Column(db.Integer(), primary_key=True)
    user_id = db.Column(
        db.Integer(), db.ForeignKey("user.id"), nullable=False, index=True
    )
    rating = db.Column(db.Integer(), nullable=False)
    body = db.Column(db.Text(), nullable=True)
    admin_note = db.Column(db.String(1000), nullable=True)
    created_at = db.Column(
        db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    user = db.relationship("User", backref=db.backref("feedbacks", lazy="dynamic"))

    def to_dict(self):
        return {
            "id": self.id,
            "rating": self.rating,
            "body": self.body,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


class AgbUpdate(db.Model):
    """Append-only record of each AGB/AVV change notification sent to users.

    When an admin sends an AGB update notification, a row is created here.
    The daily `apply_agb_acceptance` worker task (or `flask apply-agb-acceptance`) sets `applied_at` once the
    effective date has passed and all active users' agb_version has been updated.
    """

    __tablename__ = "agb_updates"

    id = db.Column(db.Integer(), primary_key=True)
    version = db.Column(db.String(50), nullable=False)
    summary = db.Column(db.Text(), nullable=False)
    notified_at = db.Column(
        db.DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        index=True,
    )
    effective_at = db.Column(db.DateTime, nullable=False)
    applied_at = db.Column(db.DateTime, nullable=True)
