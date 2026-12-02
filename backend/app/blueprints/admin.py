import io
import secrets
import json
import zipfile

from flask import (
    Blueprint,
    render_template,
    request,
    flash,
    redirect,
    url_for,
    current_app,
)
from current_user import current_user
from datetime import datetime, timezone, timedelta, date
from sqlalchemy import select, func, desc
from sqlalchemy.orm import selectinload
from services import storage
from models import (
    db,
    User,
    Role,
    Library,
    Image,
    SupportTicket,
    SupportTicketComment,
    SupportTicketStatus,
    Notification,
    NotificationType,
    SubscriptionType,
    AuditLog,
    AuditLogType,
    JobRun,
    AgbUpdate,
    Feedback,
)
from config import ACCOUNT_RETENTION_DAYS, MAX_USERS, CURRENT_AGB_VERSION
from security import login_required, require_role
from services.audit import write_audit_log
from services.auth import occupies_registration_slot
from services.backups import get_backup_summary
from services.system import get_dashboard_status, get_system_status
from services.workers import (
    discard_failed_job,
    get_dashboard_workers_summary,
    get_workers_status,
    retry_failed_job,
)
from services.mail import (
    notify_activation_email,
    notify_agb_change,
    notify_account_cancellation,
    notify_registration,
)

AUDIT_LOG_PAGE_SIZE = 50
USERS_PAGE_SIZE = 25
SUPPORT_PAGE_SIZE = 25
FEEDBACK_PAGE_SIZE = 25
FEEDBACK_MAX_NOTE_LENGTH = 1000


admin = Blueprint("admin", __name__)


@admin.route("/")
@login_required
@require_role("admin")
def index():
    library_count = db.session.scalar(
        select(func.count(Library.id)).where(Library.deleted_at.is_(None))
    )
    image_count, total_size = db.session.execute(
        select(func.count(Image.id), func.coalesce(func.sum(Image.size), 0)).where(
            Image.deleted_at.is_(None)
        )
    ).one()
    beta_slots_used = db.session.scalar(
        select(func.count(User.id)).where(
            occupies_registration_slot(),
            User.deleted_at.is_(None),
        )
    )
    job_names = ["purge-deleted-accounts", "purge-audit-logs", "purge-notifications"]
    job_runs = {}
    for name in job_names:
        run = db.session.execute(
            select(JobRun)
            .where(JobRun.job_name == name)
            .order_by(desc(JobRun.ran_at))
            .limit(1)
        ).scalar_one_or_none()
        job_runs[name] = run

    return render_template(
        "index.html",
        library_count=library_count,
        image_count=image_count,
        total_size=total_size,
        beta_slots_used=beta_slots_used,
        beta_slots_max=MAX_USERS,
        job_runs=job_runs,
        system=get_dashboard_status(),
        worker_summary=get_dashboard_workers_summary(),
        backup_summary=get_backup_summary(),
    )


@admin.route("/admin/system")
@login_required
@require_role("admin")
def system_view():
    return render_template("admin/system.html", system=get_system_status())


@admin.route("/admin/workers")
@login_required
@require_role("admin")
def workers_view():
    pipeline = request.args.get("pipeline", "").strip() or None
    task = request.args.get("task", "").strip() or None
    return render_template(
        "admin/workers.html", workers=get_workers_status(pipeline=pipeline, task=task)
    )


def _worker_job_action(id, action, done_message):
    try:
        done = action(id, current_user.id)
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Worker job %s action failed", id)
        flash(f"Job {id} could not be changed.", "error")
        return redirect(url_for("admin.workers_view"))
    if done:
        current_app.logger.info(
            "Worker job %s %s by admin", id, done_message, extra={"log_type": "audit"}
        )
        flash(f"Job {id} {done_message}.", "success")
    else:
        flash(f"Job {id} is not a failed job.", "error")
    return redirect(url_for("admin.workers_view"))


@admin.route("/admin/workers/jobs/<int:id>/retry", methods=["POST"])
@login_required
@require_role("admin")
def worker_job_retry(id):
    return _worker_job_action(id, retry_failed_job, "queued again")


@admin.route("/admin/workers/jobs/<int:id>/discard", methods=["POST"])
@login_required
@require_role("admin")
def worker_job_discard(id):
    return _worker_job_action(id, discard_failed_job, "discarded")


@admin.route("/admin/users", methods=["GET", "POST"])
@login_required
@require_role("admin")
def users_view():
    users_paginated = db.paginate(
        select(User)
        .options(selectinload(User.roles))
        .order_by(User.id.desc()),
        page=request.args.get("page", 1, type=int),
        per_page=USERS_PAGE_SIZE,
        error_out=False,
    )

    # Per-user stats: libraries, photos, total size
    rows = db.session.execute(
        select(
            Library.user_id,
            func.count(func.distinct(Library.id)),
            func.count(Image.id),
            func.coalesce(func.sum(Image.size), 0),
        )
        .outerjoin(Image, (Image.library_id == Library.id) & Image.deleted_at.is_(None))
        .where(Library.deleted_at.is_(None))
        .group_by(Library.user_id)
    ).all()
    user_stats = {
        uid: {"libraries": libs, "photos": imgs, "total_size": size}
        for uid, libs, imgs, size in rows
    }

    # Soft-deleted users stay listed until `flask purge-deleted-accounts` removes them
    purge_dates = {
        user.id: user.deleted_at + timedelta(days=ACCOUNT_RETENTION_DAYS)
        for user in users_paginated.items
        if user.deleted_at is not None
    }

    return render_template(
        "admin/users_view.html",
        users_paginated=users_paginated,
        user_stats=user_stats,
        purge_dates=purge_dates,
    )


@admin.route("/admin/user_create", methods=["GET", "POST"])
@login_required
@require_role("admin")
def user_create():
    all_roles = db.session.execute(select(Role)).scalars().all()

    if request.method == "POST":
        email = request.form["email"]
        account_type = request.form.get("account_type", "local")
        active = "active" in request.form

        if account_type not in ("local", "google"):
            flash("Invalid account type.", "error")
            return render_template(
                "admin/user_create.html", email=email, all_roles=all_roles
            )

        # Check if user exists
        if db.session.execute(
            select(User).where(User.email == email)
        ).scalar_one_or_none():
            flash("Email already exists!", "error")
            return render_template(
                "admin/user_create.html", email=email, all_roles=all_roles
            )

        user = User(
            email=email,
            active=active,
            account_type=account_type,
            agb_accepted_at=datetime.now(timezone.utc),
            agb_version=CURRENT_AGB_VERSION,
        )

        if account_type == "local":
            password = request.form.get("password", "")
            try:
                user.set_password(password)
            except ValueError as ex:
                flash(str(ex), "error")
                return render_template(
                    "admin/user_create.html", email=email, all_roles=all_roles
                )

        selected_role_ids = set(int(r) for r in request.form.getlist("roles"))
        user.roles = [r for r in all_roles if r.id in selected_role_ids]

        db.session.add(user)
        db.session.flush()  # get user.id before commit

        write_audit_log(
            AuditLogType.user_created,
            creator_id=current_user.id,
            related_object_type="user",
            related_object_id=str(user.id),
        )
        db.session.commit()

        current_app.logger.info(
            "User created: %s (%s)", email, account_type, extra={"log_type": "audit"}
        )
        notify_registration(email, user.language)
        flash(f'User "{email}" created successfully!', "success")
        return redirect(url_for("admin.users_view"))

    return render_template("admin/user_create.html", all_roles=all_roles)


@admin.route("/admin/user_edit/<int:id>", methods=["GET", "POST"])
@login_required
@require_role("admin")
def user_edit(id):
    user = db.session.get(User, id)

    if not user:
        flash(f'User ID "{id}" unknown!', "error")
        return redirect(url_for("admin.users_view"))

    if user.deleted_at is not None:
        flash(f'User "{user.email}" is deleted and cannot be edited.', "error")
        return redirect(url_for("admin.users_view"))

    all_roles = db.session.execute(select(Role)).scalars().all()

    if request.method == "POST":
        submitted_email = request.form.get("email", "").strip()
        if user.is_system and submitted_email and submitted_email != user.email:
            flash("The email of a system user cannot be changed.", "error")
            return render_template(
                "admin/user_edit.html", user=user, all_roles=all_roles
            )

        password = request.form.get("password", "").strip()
        active = "active" in request.form
        selected_role_ids = set(int(r) for r in request.form.getlist("roles"))
        subscription_value = request.form.get("subscription", "").strip()

        changes = []
        if password:
            try:
                user.set_password(password)
            except ValueError as ex:
                flash(str(ex), "error")
                return render_template(
                    "admin/user_edit.html",
                    user=user,
                    all_roles=all_roles,
                    subscription_types=SubscriptionType,
                )
            changes.append("password")

        activated_pending = active and user.activation_pending and not user.is_system
        if active != user.active:
            changes.append(f"active={active}")
        user.active = active
        if activated_pending:
            user.activation_pending = False
            user.activation_token = None
            changes.append("activated")

        new_roles = [r for r in all_roles if r.id in selected_role_ids]
        if set(r.id for r in user.roles) != selected_role_ids:
            changes.append("roles")
        user.roles = new_roles

        if subscription_value:
            try:
                new_subscription = SubscriptionType(subscription_value)
                if new_subscription != user.subscription:
                    changes.append(f"subscription={new_subscription.value}")
                user.subscription = new_subscription
            except ValueError:
                flash("Invalid subscription type.", "error")
                return render_template(
                    "admin/user_edit.html",
                    user=user,
                    all_roles=all_roles,
                    subscription_types=SubscriptionType,
                )

        if "password" in changes:
            write_audit_log(
                AuditLogType.password_set_by_admin,
                creator_id=current_user.id,
                related_object_type="user",
                related_object_id=str(user.id),
            )
        if "activated" in changes:
            write_audit_log(
                AuditLogType.user_activated,
                creator_id=current_user.id,
                related_object_type="user",
                related_object_id=str(user.id),
            )
        elif f"active={True}" in changes:
            write_audit_log(
                AuditLogType.user_reactivated,
                creator_id=current_user.id,
                related_object_type="user",
                related_object_id=str(user.id),
            )
        elif f"active={False}" in changes:
            write_audit_log(
                AuditLogType.user_deactivated,
                creator_id=current_user.id,
                related_object_type="user",
                related_object_id=str(user.id),
            )
        db.session.commit()

        current_app.logger.info(
            "User updated: %s (changed: %s)",
            user.email,
            ", ".join(changes) or "none",
            extra={"log_type": "audit"},
        )
        flash(f'User "{user.email}" updated successfully!', "success")
        return redirect(url_for("admin.users_view"))

    return render_template(
        "admin/user_edit.html",
        user=user,
        all_roles=all_roles,
        subscription_types=SubscriptionType,
    )


@admin.route("/change_password", methods=["GET", "POST"])
@login_required
def change_password():
    user = db.session.get(User, current_user.id)
    if user.account_type != "local":
        flash("Password change is only available for local accounts.", "error")
        return redirect(url_for("admin.index"))

    if request.method == "POST":
        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not user.verify_password(current_password):
            flash("Current password is incorrect.", "error")
            return render_template("change_password.html")

        if new_password != confirm_password:
            flash("New passwords do not match.", "error")
            return render_template("change_password.html")

        try:
            user.set_password(new_password)
        except ValueError as ex:
            flash(str(ex), "error")
            return render_template("change_password.html")

        write_audit_log(
            AuditLogType.password_changed,
            creator_id=user.id,
            related_object_type="user",
            related_object_id=str(user.id),
        )
        db.session.commit()
        current_app.logger.info(
            "Password changed: %s (self)", user.email, extra={"log_type": "audit"}
        )
        flash("Password changed successfully!", "success")
        return redirect(url_for("admin.index"))

    return render_template("change_password.html")


@admin.route("/admin/set_password/<int:id>", methods=["GET", "POST"])
@login_required
@require_role("admin")
def set_password(id):
    user = db.session.get(User, id)
    if not user:
        flash(f'User ID "{id}" unknown!', "error")
        return redirect(url_for("admin.users_view"))

    if user.deleted_at is not None:
        flash(f'User "{user.email}" is deleted and cannot be edited.', "error")
        return redirect(url_for("admin.users_view"))

    if user.account_type != "local":
        flash("Password can only be set for local accounts.", "error")
        return redirect(url_for("admin.users_view"))

    if request.method == "POST":
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")

        if new_password != confirm_password:
            flash("Passwords do not match.", "error")
            return render_template("admin/set_password.html", user=user)

        try:
            user.set_password(new_password)
        except ValueError as ex:
            flash(str(ex), "error")
            return render_template("admin/set_password.html", user=user)

        write_audit_log(
            AuditLogType.password_set_by_admin,
            creator_id=current_user.id,
            related_object_type="user",
            related_object_id=str(user.id),
        )
        db.session.commit()
        current_app.logger.info(
            "Password set by admin for: %s", user.email, extra={"log_type": "audit"}
        )
        flash(f'Password for "{user.email}" updated successfully!', "success")
        return redirect(url_for("admin.users_view"))

    return render_template("admin/set_password.html", user=user)


@admin.route("/admin/user_delete/<int:id>", methods=["POST"])
@login_required
@require_role("admin")
def user_delete(id):
    user = db.session.get(User, id)

    if not user:
        flash(f'User ID "{id}" unknown!', "error")
        return redirect(url_for("admin.users_view"))

    if user.deleted_at is not None:
        flash(f'User "{user.email}" is already deleted.', "error")
        return redirect(url_for("admin.users_view"))

    if user.is_system:
        flash("System users cannot be deleted.", "error")
        return redirect(url_for("admin.users_view"))

    deleted_email = user.email
    deleted_language = user.language
    deleted_id = user.id
    user.deleted_at = datetime.now(timezone.utc)
    user.active = False
    write_audit_log(
        AuditLogType.user_deleted,
        creator_id=current_user.id,
        related_object_type="user",
        related_object_id=str(deleted_id),
    )
    db.session.commit()

    current_app.logger.info(
        "User soft-deleted: %s", deleted_email, extra={"log_type": "audit"}
    )
    notify_account_cancellation(deleted_email, deleted_language)
    flash(f'User "{deleted_email}" deleted!', "success")
    return redirect(url_for("admin.users_view"))


def _pending_user_or_redirect(id):
    """Return (user, None) for a pending, non-system user, else (None, redirect)."""
    user = db.session.get(User, id)
    if not user or user.deleted_at is not None:
        flash(f'User ID "{id}" unknown!', "error")
    elif user.is_system:
        flash("System users cannot be activated.", "error")
    elif not user.activation_pending:
        flash(f'User "{user.email}" is not pending activation.', "error")
    else:
        return user, None
    return None, redirect(url_for("admin.users_view"))


@admin.route("/admin/user_activate/<int:id>", methods=["POST"])
@login_required
@require_role("admin")
def user_activate(id):
    user, error = _pending_user_or_redirect(id)
    if error:
        return error

    user.active = True
    user.activation_pending = False
    user.activation_token = None
    write_audit_log(
        AuditLogType.user_activated,
        creator_id=current_user.id,
        related_object_type="user",
        related_object_id=str(user.id),
    )
    db.session.commit()

    current_app.logger.info(
        "User activated by admin: %s", user.email, extra={"log_type": "audit"}
    )
    flash(f'User "{user.email}" activated!', "success")
    return redirect(url_for("admin.users_view"))


@admin.route("/admin/user_resend_activation/<int:id>", methods=["POST"])
@login_required
@require_role("admin")
def user_resend_activation(id):
    user, error = _pending_user_or_redirect(id)
    if error:
        return error

    user.activation_token = secrets.token_urlsafe(32)
    user.activation_token_created_at = datetime.now(timezone.utc)
    write_audit_log(
        AuditLogType.activation_token_resent,
        creator_id=current_user.id,
        related_object_type="user",
        related_object_id=str(user.id),
    )
    db.session.commit()

    notify_activation_email(user.id)
    current_app.logger.info(
        "Activation email resent by admin: %s",
        user.email,
        extra={"log_type": "audit"},
    )
    flash(f'Activation email sent to "{user.email}".', "success")
    return redirect(url_for("admin.users_view"))


@admin.route("/admin/user_gdpr_export/<int:user_id>", methods=["POST"])
@login_required
@require_role("admin")
def user_gdpr_export(user_id):
    # db.session.get() returns soft-deleted users — intentional for GDPR
    user = db.session.get(User, user_id)
    if not user:
        flash(f'User ID "{user_id}" not found.', "error")
        return redirect(url_for("admin.users_view"))

    # --- Collect data ---
    user_data = {
        "id": user.id,
        "email": user.email,
        "active": user.active,
        "account_type": user.account_type,
        "subscription": user.subscription.value,
        "language": user.language,
        "created_at": user.created_at.isoformat() if user.created_at else None,
        "last_login": user.last_login.isoformat() if user.last_login else None,
        "deleted_at": user.deleted_at.isoformat() if user.deleted_at else None,
    }
    # auth_string (password hash / Google sub) intentionally excluded

    libraries = (
        db.session.execute(select(Library).where(Library.user_id == user_id))
        .scalars()
        .all()
    )
    libraries_data = [
        {
            "id": lib.id,
            "uuid": lib.uuid,
            "name": lib.name,
            "created_at": lib.created_at.isoformat() if lib.created_at else None,
            "archived_at": lib.archived_at.isoformat() if lib.archived_at else None,
            "deleted_at": lib.deleted_at.isoformat() if lib.deleted_at else None,
            "finished_at": lib.finished_at.isoformat() if lib.finished_at else None,
            "download_enabled": lib.download_enabled,
        }
        for lib in libraries
    ]

    library_ids = [lib.id for lib in libraries]
    images_data = []
    photos_to_export = []
    if library_ids:
        images = (
            db.session.execute(select(Image).where(Image.library_id.in_(library_ids)))
            .scalars()
            .all()
        )
        images_data = [
            {
                "id": img.id,
                "uuid": img.uuid,
                "library_id": img.library_id,
                "original_filename": img.original_filename,
                "content_type": img.content_type,
                "size": img.size,
                "width": img.width,
                "height": img.height,
                "customer_state": img.customer_state.value,
                "created_at": img.created_at.isoformat() if img.created_at else None,
                "deleted_at": img.deleted_at.isoformat() if img.deleted_at else None,
            }
            for img in images
        ]
        photos_to_export = images

    audit_logs = (
        db.session.execute(select(AuditLog).where(AuditLog.creator_id == user_id))
        .scalars()
        .all()
    )
    audit_logs_data = [
        {
            "id": str(log.id),
            "audit_type": log.audit_type.value,
            "audit_date": log.audit_date.isoformat() if log.audit_date else None,
            "ip_address": log.ip_address,
            "related_object_type": log.related_object_type,
            "related_object_id": log.related_object_id,
        }
        for log in audit_logs
    ]

    tickets = (
        db.session.execute(
            select(SupportTicket)
            .where(SupportTicket.user_id == user_id)
            .options(selectinload(SupportTicket.comments))
        )
        .scalars()
        .all()
    )
    support_tickets_data = [t.to_dict() for t in tickets]

    notifications = (
        db.session.execute(select(Notification).where(Notification.user_id == user_id))
        .scalars()
        .all()
    )
    notifications_data = [n.to_dict() for n in notifications]

    feedbacks = (
        db.session.execute(select(Feedback).where(Feedback.user_id == user_id))
        .scalars()
        .all()
    )
    feedbacks_data = [f.to_dict() for f in feedbacks]

    # --- Build ZIP in memory ---
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("user.json", json.dumps(user_data, indent=2))
        zf.writestr("libraries.json", json.dumps(libraries_data, indent=2))
        zf.writestr("images.json", json.dumps(images_data, indent=2))
        zf.writestr("audit_logs.json", json.dumps(audit_logs_data, indent=2))
        zf.writestr("support_tickets.json", json.dumps(support_tickets_data, indent=2))
        zf.writestr("notifications.json", json.dumps(notifications_data, indent=2))
        zf.writestr("feedbacks.json", json.dumps(feedbacks_data, indent=2))

        for img in photos_to_export:
            for variant in ("originals", "previews", "thumbs"):
                try:
                    data = storage.get_object_bytes(img.storage_path(variant, user_id=user_id))
                    zf.writestr(
                        f"photos/{img.library_id}/{variant}/{img.original_filename}",
                        data,
                    )
                except Exception:
                    current_app.logger.warning(
                        "GDPR export: could not fetch S3 object for image %d variant %s",
                        img.id,
                        variant,
                    )

    # --- Upload to S3 ---
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    s3_key = f"gdpr-exports/{user_id}/{timestamp}.zip"
    storage.upload_fileobj(
        io.BytesIO(zip_buffer.getvalue()), key=s3_key, content_type="application/zip"
    )

    # --- Audit log ---
    write_audit_log(
        AuditLogType.gdpr_export,
        creator_id=current_user.id,
        related_object_type="user",
        related_object_id=str(user_id),
    )
    db.session.commit()

    current_app.logger.info(
        "GDPR export created for user %d: %s",
        user_id,
        s3_key,
        extra={"log_type": "audit"},
    )
    flash(f"GDPR export stored at: {s3_key}", "success")
    return redirect(url_for("admin.users_view"))


# ---------------------------------------------------------------------------
# Support ticket management (admin only)
# ---------------------------------------------------------------------------


@admin.route("/admin/support", methods=["GET"])
@login_required
@require_role("admin")
def support_list():
    tickets_paginated = db.paginate(
        select(SupportTicket)
        .options(selectinload(SupportTicket.user), selectinload(SupportTicket.comments))
        .order_by(
            # open tickets first, then by newest
            SupportTicket.status.asc(),
            SupportTicket.created_at.desc(),
        ),
        page=request.args.get("page", 1, type=int),
        per_page=SUPPORT_PAGE_SIZE,
        error_out=False,
    )
    return render_template(
        "admin/support_list.html",
        tickets_paginated=tickets_paginated,
    )


@admin.route("/admin/support/<int:ticket_id>", methods=["GET"])
@login_required
@require_role("admin")
def support_detail(ticket_id: int):
    ticket = db.session.execute(
        select(SupportTicket)
        .where(SupportTicket.id == ticket_id)
        .options(selectinload(SupportTicket.user), selectinload(SupportTicket.comments))
    ).scalar_one_or_none()

    if ticket is None:
        flash("Ticket not found.", "error")
        return redirect(url_for("admin.support_list"))

    return render_template("admin/support_detail.html", ticket=ticket)


@admin.route("/admin/support/<int:ticket_id>/comment", methods=["POST"])
@login_required
@require_role("admin")
def support_add_comment(ticket_id: int):
    ticket = db.session.get(SupportTicket, ticket_id)
    if ticket is None:
        flash("Ticket not found.", "error")
        return redirect(url_for("admin.support_list"))

    body = (request.form.get("body") or "").strip()
    if not body:
        flash("Comment body is required.", "error")
        return redirect(url_for("admin.support_detail", ticket_id=ticket_id))

    comment = SupportTicketComment(ticket_id=ticket_id, body=body)
    db.session.add(comment)

    if request.form.get("close") == "on":
        ticket.status = SupportTicketStatus.closed
        ticket.updated_at = datetime.now(timezone.utc)
        current_app.logger.info(
            "Support ticket #%d closed by admin with comment",
            ticket_id,
            extra={"log_type": "audit"},
        )
    else:
        ticket.updated_at = datetime.now(timezone.utc)

    notification = Notification(
        user_id=ticket.user_id,
        type=NotificationType.ticket_comment_added,
        related_object=str(ticket.id),
    )
    db.session.add(notification)

    db.session.commit()
    flash("Comment added.", "success")
    return redirect(url_for("admin.support_detail", ticket_id=ticket_id))


@admin.route("/admin/support/<int:ticket_id>/close", methods=["POST"])
@login_required
@require_role("admin")
def support_close(ticket_id: int):
    ticket = db.session.get(SupportTicket, ticket_id)
    if ticket is None:
        flash("Ticket not found.", "error")
        return redirect(url_for("admin.support_list"))

    ticket.status = SupportTicketStatus.closed
    ticket.updated_at = datetime.now(timezone.utc)
    db.session.commit()

    current_app.logger.info(
        "Support ticket #%d closed by admin", ticket_id, extra={"log_type": "audit"}
    )
    flash("Ticket closed.", "success")
    return redirect(url_for("admin.support_detail", ticket_id=ticket_id))


# ---------------------------------------------------------------------------
# Feedback management (admin only)
# ---------------------------------------------------------------------------


@admin.route("/admin/feedback", methods=["GET"])
@login_required
@require_role("admin")
def feedback_list():
    feedbacks_paginated = db.paginate(
        select(Feedback)
        .options(selectinload(Feedback.user))
        .order_by(Feedback.created_at.desc()),
        page=request.args.get("page", 1, type=int),
        per_page=FEEDBACK_PAGE_SIZE,
        error_out=False,
    )
    return render_template(
        "admin/feedback_list.html",
        feedbacks_paginated=feedbacks_paginated,
    )


@admin.route("/admin/feedback/<int:feedback_id>/note", methods=["POST"])
@login_required
@require_role("admin")
def feedback_add_note(feedback_id: int):
    feedback = db.session.get(Feedback, feedback_id)
    if feedback is None:
        flash("Feedback not found.", "error")
        return redirect(url_for("admin.feedback_list"))

    note = (request.form.get("note") or "").strip() or None
    if note and len(note) > FEEDBACK_MAX_NOTE_LENGTH:
        flash("Note must be 1000 characters or fewer.", "error")
        return redirect(url_for("admin.feedback_list"))

    feedback.admin_note = note
    db.session.commit()
    flash("Note saved.", "success")
    return redirect(url_for("admin.feedback_list"))


# ---------------------------------------------------------------------------
# AGB / Datenschutz change notification (AGB §13)
# ---------------------------------------------------------------------------


@admin.route("/admin/notify_agb", methods=["GET", "POST"])
@login_required
@require_role("admin")
def notify_agb():
    if request.method == "POST":
        agb_version = (request.form.get("agb_version") or "").strip()
        summary = (request.form.get("summary") or "").strip()
        effective_date_str = (request.form.get("effective_date") or "").strip()

        if not agb_version or not summary or not effective_date_str:
            flash(
                "Please enter the version, summary and effective date.",
                "error",
            )
            updates = (
                db.session.execute(
                    select(AgbUpdate).order_by(AgbUpdate.notified_at.desc()).limit(10)
                )
                .scalars()
                .all()
            )
            return render_template(
                "admin/notify_agb.html",
                updates=updates,
                default_effective_date=(date.today() + timedelta(days=30)).isoformat(),
            )

        try:
            effective_at = datetime.strptime(effective_date_str, "%Y-%m-%d").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            flash("Invalid date. Format: YYYY-MM-DD.", "error")
            return redirect(url_for("admin.notify_agb"))

        users = (
            db.session.execute(
                select(User).where(User.deleted_at.is_(None), User.active.is_(True))
            )
            .scalars()
            .all()
        )

        for user in users:
            notify_agb_change(
                user.email,
                agb_version,
                summary,
                effective_at.date().isoformat(),
                user.language,
            )

        agb_update = AgbUpdate(
            version=agb_version,
            summary=summary,
            effective_at=effective_at,
        )
        db.session.add(agb_update)
        db.session.commit()

        current_app.logger.info(
            "AGB change notification sent to %d users: version=%r effective_at=%s",
            len(users),
            agb_version,
            effective_at.date(),
            extra={"log_type": "audit"},
        )
        flash(
            f"Terms of Service notice sent to {len(users)} users. "
            f"Effective date: {effective_at.date()}.",
            "success",
        )
        return redirect(url_for("admin.notify_agb"))

    updates = (
        db.session.execute(
            select(AgbUpdate).order_by(AgbUpdate.notified_at.desc()).limit(10)
        )
        .scalars()
        .all()
    )
    return render_template(
        "admin/notify_agb.html",
        updates=updates,
        default_effective_date=(date.today() + timedelta(days=30)).isoformat(),
    )


# ---------------------------------------------------------------------------
# Audit logs viewer
# ---------------------------------------------------------------------------


@admin.route("/admin/auditlogs", methods=["GET"])
@login_required
@require_role("admin")
def audit_logs():
    from_date_str = request.args.get("from_date", "").strip()
    to_date_str = request.args.get("to_date", "").strip()
    audit_type_str = request.args.get("audit_type", "").strip()

    filters = [True]

    if from_date_str:
        try:
            from_dt = datetime.strptime(from_date_str, "%Y-%m-%d").replace(
                tzinfo=timezone.utc
            )
            filters.append(AuditLog.audit_date >= from_dt)
        except ValueError:
            pass

    if to_date_str:
        try:
            to_dt = datetime.strptime(to_date_str, "%Y-%m-%d").replace(
                hour=23, minute=59, second=59, tzinfo=timezone.utc
            )
            filters.append(AuditLog.audit_date <= to_dt)
        except ValueError:
            pass

    if audit_type_str:
        try:
            filters.append(AuditLog.audit_type == AuditLogType(audit_type_str))
        except ValueError:
            pass

    audit_logs_paginated = db.paginate(
        select(AuditLog)
        .where(*filters)
        .options(selectinload(AuditLog.creator))
        .order_by(desc(AuditLog.audit_date)),
        page=request.args.get("page", 1, type=int),
        per_page=AUDIT_LOG_PAGE_SIZE,
        error_out=False,
    )

    return render_template(
        "admin/audit_logs.html",
        audit_logs_paginated=audit_logs_paginated,
        audit_types=AuditLogType,
        from_date=from_date_str,
        to_date=to_date_str,
        audit_type=audit_type_str,
    )
