import time
from datetime import timedelta
from flask import Flask, session
from authlib.integrations.flask_client import OAuth
from flask_cors import CORS
from log import setup_app_logger
from config import (
    POSTGRES_USER,
    POSTGRES_PASSWORD,
    POSTGRES_HOST,
    POSTGRES_PORT,
    POSTGRES_DB,
    SECRET_KEY,
    SQLALCHEMY_TRACK_MODIFICATIONS,
    SQLALCHEMY_ENGINE_OPTIONS,
    DEBUG,
    REDIS_URL,
    MIN_PASSWORD_LENGTH,
    GOOGLE_CLIENT_ID,
    GOOGLE_CLIENT_SECRET,
    MAX_CONTENT_LENGTH,
    GIT_HASH,
    APP_VERSION,
    OTEL_SERVICE_NAME,
    OTEL_SERVICE_VERSION,
    OTEL_EXPORTER_ENDPOINT,
    LANDINGPAGE_URL,
    RATELIMIT_ENABLED,
    ADMIN_SESSION_LIFETIME_SECONDS,
)
from models import User
from current_user import current_user
from flask_talisman import Talisman
from flask_wtf.csrf import CSRFProtect
from flask_session import Session
from flask_limiter import Limiter
from services.login_protection import get_client_ip


csrf = CSRFProtect()
server_session = Session()
if REDIS_URL:
    limiter = Limiter(
        key_func=get_client_ip,
        default_limits=["10 per second"],
        storage_uri=REDIS_URL,
    )
else:
    limiter = Limiter(
        key_func=get_client_ip,
        default_limits=["10 per second"],
        storage_uri="memory://",
    )


oauth = OAuth()


def _init_tracing(app: Flask) -> None:
    """Set up OpenTelemetry tracing with an OTLP exporter (e.g. Jaeger)."""
    if not OTEL_EXPORTER_ENDPOINT:
        return
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.instrumentation.flask import FlaskInstrumentor
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
        OTLPSpanExporter,
    )

    resource = Resource.create(
        {
            "service.name": OTEL_SERVICE_NAME,
            "service.version": OTEL_SERVICE_VERSION,
        }
    )
    provider = TracerProvider(resource=resource)

    insecure = True if DEBUG else False
    exporter = OTLPSpanExporter(endpoint=OTEL_EXPORTER_ENDPOINT, insecure=insecure)

    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    FlaskInstrumentor().instrument_app(app)

    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

    SQLAlchemyInstrumentor().instrument()


def create_app(test_config=None):
    app = Flask(__name__)

    _init_tracing(app)
    app.logger.info(
        f"Tracing: {'enabled' if OTEL_EXPORTER_ENDPOINT else 'disabled'}",
        extra={"log_type": "startup"},
    )

    if DEBUG:
        app.config["DEBUG"] = True  # Auto-reloads templates!
        app.jinja_env.auto_reload = True
        app.jinja_env.cache = None

    # Config
    app.config["SECRET_KEY"] = SECRET_KEY
    app.config["SQLALCHEMY_DATABASE_URI"] = (
        f"postgresql+psycopg://{POSTGRES_USER}:{POSTGRES_PASSWORD}@{POSTGRES_HOST}:{POSTGRES_PORT}/{POSTGRES_DB}"
    )
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = SQLALCHEMY_TRACK_MODIFICATIONS
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = SQLALCHEMY_ENGINE_OPTIONS

    app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH
    app.config["RATELIMIT_ENABLED"] = RATELIMIT_ENABLED
    # Admin UI sessions: server-side key TTL and cookie expiry. The absolute
    # limit (counted from login) is enforced in load_current_user.
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(
        seconds=ADMIN_SESSION_LIFETIME_SECONDS
    )

    # Allow tests to override any config value before extensions are initialised
    if test_config is not None:
        app.config.update(test_config)

    # Logging
    setup_app_logger(app)

    from sentry import init_sentry

    init_sentry(app)

    # Server-side sessions (Redis if available, filesystem fallback via cachelib).
    # A test_config that already names a SESSION_TYPE wins.
    if "SESSION_TYPE" not in app.config:
        if REDIS_URL:
            from services.redis_client import get_redis_session

            app.config["SESSION_TYPE"] = "redis"
            app.config["SESSION_REDIS"] = get_redis_session()
            # REDIS_URL may carry the password, so log the host only.
            redis_host = REDIS_URL.rsplit("@", 1)[-1]
            app.logger.info(
                f"Sessions: Redis ({redis_host})", extra={"log_type": "startup"}
            )
        else:
            from cachelib.file import FileSystemCache

            app.config["SESSION_TYPE"] = "cachelib"
            app.config["SESSION_CACHELIB"] = FileSystemCache(
                "/tmp/flask_sessions", threshold=500, mode=0o600
            )
            app.logger.info(
                "Sessions: filesystem (no REDIS_URL set)", extra={"log_type": "startup"}
            )
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = not DEBUG
    server_session.init_app(app)

    # enable caching (can be disabled via RATELIMIT_ENABLED=false for integration tests)
    limiter.init_app(app)

    # Init extensions
    from models import db, migrate

    db.init_app(app)
    migrate.init_app(app, db)

    # Google OAuth
    app.config["GOOGLE_CLIENT_ID"] = GOOGLE_CLIENT_ID
    app.config["GOOGLE_CLIENT_SECRET"] = GOOGLE_CLIENT_SECRET
    oauth.init_app(app)
    oauth.register(
        name="google",
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email"},
    )

    # Security extensions
    csrf.init_app(app)
    Talisman(
        app,
        force_https=not DEBUG,
        strict_transport_security=not DEBUG,
        content_security_policy={
            "default-src": "'self'",
            # GIS client script
            "script-src": "'self' https://accounts.google.com/gsi/client",
            # GIS renders its button with inline styles
            "style-src": "'self' https://accounts.google.com/gsi/ 'unsafe-inline'",
            # Profile pictures come from Google's CDN
            "img-src": "'self' data: https://lh3.googleusercontent.com",
            "font-src": "'self'",
            # GIS uses an iframe for the One Tap / button flow
            "frame-src": "https://accounts.google.com/gsi/",
            # GIS makes XHR calls back to Google
            "connect-src": "'self' https://accounts.google.com/gsi/",
        },
    )

    # add current_user to each request
    @app.before_request
    def load_current_user():
        user_id = session.get("user_id")
        if not user_id:
            current_user.set_user(None)
            return
        user = db.session.get(User, user_id)
        if user is not None and not _session_is_valid(user):
            session.clear()
            user = None
        current_user.set_user(user)

    def _session_is_valid(user):
        """An admin session ends ADMIN_SESSION_LIFETIME_SECONDS after login (the
        sliding cookie refresh cannot extend it) and when the user's password
        changed after login (or after ``pw_auth_at``, set when this session's
        own user changed it). Sessions without ``auth_at`` predate this check."""
        auth_at = session.get("auth_at")
        if not isinstance(auth_at, int):
            return False
        lifetime = int(app.config["PERMANENT_SESSION_LIFETIME"].total_seconds())
        if time.time() - auth_at > lifetime:
            return False
        pw_auth_at = session.get("pw_auth_at", auth_at)
        if not isinstance(pw_auth_at, int):
            return False
        changed = user.password_changed_at_epoch
        return changed is None or pw_auth_at >= changed

    # add current_user to jinja templates
    @app.context_processor
    def inject_current_user():
        return dict(current_user=current_user)

    # add require_role function to jinja tempaltes
    @app.context_processor
    def utility_functions():
        def require_role(role_name):
            return current_user.has_role(role_name)

        return dict(require_role=require_role)

    @app.context_processor
    def inject_config():
        return dict(
            MIN_PASSWORD_LENGTH=MIN_PASSWORD_LENGTH,
            GIT_HASH=GIT_HASH,
            APP_VERSION=APP_VERSION,
        )

    # Register blueprints
    from blueprints.auth import auth

    app.register_blueprint(auth)

    from blueprints.admin import admin

    app.register_blueprint(admin)

    from blueprints.health import health

    app.register_blueprint(health)

    from commands import (
        purge_deleted_accounts,
        purge_audit_logs,
        purge_notifications,
        apply_agb_acceptance,
        seed_test_data,
        create_admin_user,
        set_admin_password,
        check_storage,
    )

    app.cli.add_command(purge_deleted_accounts)
    app.cli.add_command(purge_audit_logs)
    app.cli.add_command(purge_notifications)
    app.cli.add_command(apply_agb_acceptance)
    app.cli.add_command(seed_test_data)
    app.cli.add_command(create_admin_user)
    app.cli.add_command(set_admin_password)
    app.cli.add_command(check_storage)

    from blueprints.api import api
    from blueprints.api.auth import auth_api
    from blueprints.api.libraries import libraries_api
    from blueprints.api.images import images_api
    from blueprints.api.videos import videos_api
    from blueprints.api.public import public_api
    from blueprints.api.notifications import notifications_api
    from blueprints.api.support import support_api
    from blueprints.api.feedback import feedback_api

    # csrf.exempt only covers the named blueprint's own views. Child blueprints
    # registered on a parent have their own blueprint name ("auth_api", not "api"),
    # so each one must be exempted explicitly.
    csrf.exempt(api)
    csrf.exempt(auth_api)
    csrf.exempt(libraries_api)
    csrf.exempt(images_api)
    csrf.exempt(videos_api)
    csrf.exempt(public_api)
    csrf.exempt(notifications_api)
    csrf.exempt(support_api)
    csrf.exempt(feedback_api)
    app.register_blueprint(api)

    # Allow the landing page to call the public API cross-origin.
    # Only /api/v1/public/* is exposed; all other routes stay same-origin only.
    # When LANDINGPAGE_URL is set (production) only that origin is accepted;
    # otherwise any origin is allowed (local dev without the env var).
    CORS(
        app,
        resources={r"/api/v1/public/*": {"origins": LANDINGPAGE_URL or "*"}},
        methods=["GET", "POST"],
    )

    return app
