"""
Tests for database models (User, Role) and the password handler module.
"""
import pytest
from datetime import datetime, timezone
from config import SUBSCRIPTION_LIMITS
from models import db, User, Role, SubscriptionType
from password_handler import hash_password, verify_password


class TestPasswordHandler:
    def test_hash_returns_string(self):
        hashed = hash_password("mypassword")
        assert isinstance(hashed, str)
        assert len(hashed) > 0

    def test_hash_is_not_plaintext(self):
        pw = "mypassword"
        assert hash_password(pw) != pw

    def test_verify_correct_password(self):
        hashed = hash_password("correct_password")
        assert verify_password("correct_password", hashed) is True

    def test_verify_wrong_password(self):
        hashed = hash_password("correct_password")
        assert verify_password("wrong_password", hashed) is False

    def test_two_hashes_of_same_password_differ(self):
        # Argon2 uses random salts – same plaintext should produce different hashes
        h1 = hash_password("samepassword")
        h2 = hash_password("samepassword")
        assert h1 != h2


class TestRoleModel:
    def test_create_role(self):
        role = Role(name="editor", description="Can edit content")
        db.session.add(role)
        db.session.commit()

        saved = db.session.get(Role, role.id)
        assert saved is not None
        assert saved.name == "editor"
        assert saved.description == "Can edit content"

    def test_role_name_is_unique(self):
        db.session.add(Role(name="unique_role"))
        db.session.commit()

        db.session.add(Role(name="unique_role"))
        with pytest.raises(Exception):
            db.session.commit()
        db.session.rollback()


class TestUserModel:
    def test_create_user(self):
        user = User(email="test@example.com", active=True)
        user.set_password("ValidPass1!")
        db.session.add(user)
        db.session.commit()

        saved = db.session.get(User, user.id)
        assert saved is not None
        assert saved.email == "test@example.com"
        assert saved.active is True

    def test_email_is_unique(self):
        u1 = User(email="dup@example.com", active=True)
        u1.set_password("ValidPass1!")
        db.session.add(u1)
        db.session.commit()

        u2 = User(email="dup@example.com", active=True)
        u2.set_password("ValidPass1!")
        db.session.add(u2)
        with pytest.raises(Exception):
            db.session.commit()
        db.session.rollback()

    def test_set_password_stores_hash(self):
        user = User(email="hash@example.com", active=True)
        user.set_password("PlainPassword1!")
        assert user.auth_string != "PlainPassword1!"
        assert len(user.auth_string) > 20

    def test_set_password_too_short_raises(self):
        user = User(email="short@example.com", active=True)
        with pytest.raises(ValueError):
            user.set_password("short")

    def test_set_password_exactly_min_length(self):
        # Exactly 8 characters should succeed (MIN_PASSWORD_LENGTH=8 in test env)
        user = User(email="minlen@example.com", active=True)
        user.set_password("Exactly8")  # 8 chars
        assert user.auth_string is not None

    def test_verify_password_correct(self):
        user = User(email="verify@example.com", active=True)
        user.set_password("CorrectPass1!")
        db.session.add(user)
        db.session.commit()

        assert user.verify_password("CorrectPass1!") is True

    def test_verify_password_wrong(self):
        user = User(email="wrong@example.com", active=True)
        user.set_password("CorrectPass1!")
        db.session.add(user)
        db.session.commit()

        assert user.verify_password("WrongPass1!") is False

    def test_set_password_sets_password_changed_at(self):
        user = User(email="changed@example.com", active=True)
        assert user.password_changed_at is None
        before = datetime.now(timezone.utc)
        user.set_password("ChangedPass1!")
        assert user.password_changed_at is not None
        assert user.password_changed_at >= before
        assert user.password_changed_at_epoch == int(
            user.password_changed_at.timestamp()
        )

    def test_failed_set_password_keeps_password_changed_at(self):
        user = User(email="short@example.com", active=True)
        with pytest.raises(ValueError):
            user.set_password("short")
        assert user.password_changed_at is None

    def test_rehash_in_verify_password_keeps_password_changed_at(self):
        from argon2 import PasswordHasher

        user = User(email="rehash@example.com", active=True)
        # A hash made with other parameters than the configured ones needs a rehash
        user.auth_string = PasswordHasher(time_cost=3, memory_cost=64, parallelism=1).hash(
            "RehashPass1!"
        )
        changed = datetime(2020, 1, 1, tzinfo=timezone.utc)
        user.password_changed_at = changed
        db.session.add(user)
        db.session.commit()
        old_hash = user.auth_string

        assert user.verify_password("RehashPass1!") is True
        db.session.commit()

        assert user.auth_string != old_hash  # rehashed
        assert user.password_changed_at == changed

    def test_password_changed_at_epoch_treats_naive_as_utc(self):
        user = User(email="naive@example.com", active=True)
        user.password_changed_at = datetime(2020, 1, 1, 0, 0, 0)
        assert user.password_changed_at_epoch == 1577836800

    def test_is_authenticated_active_user(self):
        user = User(email="active@example.com", active=True)
        assert user.is_authenticated is True

    def test_is_authenticated_inactive_user(self):
        user = User(email="inactive@example.com", active=False)
        assert user.is_authenticated is False

    def test_user_role_assignment(self):
        role = Role(name="tester", description="Tester role")
        user = User(email="roled@example.com", active=True)
        user.set_password("RoledPass1!")
        user.roles.append(role)
        db.session.add(user)
        db.session.commit()

        saved = db.session.get(User, user.id)
        assert len(saved.roles) == 1
        assert saved.roles[0].name == "tester"

    def test_user_multiple_roles(self):
        r1 = Role(name="viewer")
        r2 = Role(name="writer")
        user = User(email="multi@example.com", active=True)
        user.set_password("MultiPass1!")
        user.roles.extend([r1, r2])
        db.session.add(user)
        db.session.commit()

        saved = db.session.get(User, user.id)
        role_names = {r.name for r in saved.roles}
        assert role_names == {"viewer", "writer"}

    def test_user_no_roles_by_default(self):
        user = User(email="noroles@example.com", active=True)
        user.set_password("NoRoles1!!")
        db.session.add(user)
        db.session.commit()

        saved = db.session.get(User, user.id)
        assert saved.roles == []


class TestUserEffectiveLimits:
    @pytest.mark.parametrize("tier", list(SubscriptionType))
    def test_effective_limits_match_subscription_tier(self, tier):
        user = User(email=f"{tier.value}@example.com", active=True, subscription=tier)
        assert user.effective_limits == SUBSCRIPTION_LIMITS[tier.value]

    def test_user_has_no_legacy_quota_columns(self):
        assert not hasattr(User, "max_libraries")
        assert not hasattr(User, "max_images_per_library")


class _LibraryAccessError(AssertionError):
    pass


def _no_library_access(monkeypatch, model):
    """Make any access to ``model.library`` blow up."""

    def boom(self):
        raise _LibraryAccessError("library relationship was accessed")

    monkeypatch.setattr(model, "library", property(boom))


class TestImageStoragePath:
    def test_storage_path_with_explicit_user_id(self, monkeypatch):
        from models import Image

        _no_library_access(monkeypatch, Image)
        image = Image(library_id=7, s3_key="abc.jpg")
        assert image.storage_path("thumbs", user_id=3) == "photos/3/7/thumbs/abc.jpg"

    def test_storage_path_fallback_to_library(self, app):
        from models import Image, Library

        with app.app_context():
            user = User(email="path@test.com", active=True)
            db.session.add(user)
            db.session.flush()
            lib = Library(user_id=user.id, name="L")
            db.session.add(lib)
            db.session.flush()
            image = Image(library_id=lib.id, s3_key="abc.jpg")
            image.library = lib
            assert (
                image.storage_path("originals")
                == f"photos/{user.id}/{lib.id}/originals/abc.jpg"
            )
            db.session.rollback()


class TestVideoStoragePath:
    def test_video_storage_path_with_explicit_user_id(self, monkeypatch):
        from models import Video

        _no_library_access(monkeypatch, Video)
        video = Video(library_id=7, s3_key="abc.mp4")
        assert video.storage_path("originals", user_id=3) == "photos/3/7/originals/abc.mp4"
        assert video.storage_path("thumbs", user_id=3) == "photos/3/7/thumbs/abc.jpg"

    def test_video_storage_path_fallback_to_library(self, app):
        from models import Video, Library

        with app.app_context():
            user = User(email="vpath@test.com", active=True)
            db.session.add(user)
            db.session.flush()
            lib = Library(user_id=user.id, name="L")
            db.session.add(lib)
            db.session.flush()
            video = Video(library_id=lib.id, s3_key="abc.mp4")
            video.library = lib
            assert (
                video.storage_path("thumbs")
                == f"photos/{user.id}/{lib.id}/thumbs/abc.jpg"
            )
            db.session.rollback()


class TestImageProcessingStatus:
    def _library(self):
        from models import Library

        user = User(email="img-model@test.com", active=True)
        db.session.add(user)
        db.session.commit()
        lib = Library(user_id=user.id, name="Lib")
        db.session.add(lib)
        db.session.commit()
        return lib

    def test_new_rows_default_to_ready_and_to_dict_reports_the_status(self):
        from models import Image, ImageProcessingStatus

        lib = self._library()
        img = Image(
            library_id=lib.id, s3_key="a.jpg", original_filename="a.jpg",
            content_type="image/jpeg", size=1,
        )
        db.session.add(img)
        db.session.commit()
        assert img.processing_status == ImageProcessingStatus.ready
        assert img.to_dict()["processing_status"] == "ready"

        img.processing_status = ImageProcessingStatus.processing
        db.session.commit()
        assert img.to_dict()["processing_status"] == "processing"


class TestLibraryWatermarkRunState:
    def _library(self, **kw):
        from models import Library

        user = User(email="run-model@test.com", active=True)
        db.session.add(user)
        db.session.commit()
        lib = Library(user_id=user.id, name="Lib", **kw)
        db.session.add(lib)
        db.session.commit()
        return lib

    def test_none_before_the_first_run(self):
        lib = self._library()
        assert lib.watermark_run_state() is None
        assert lib.to_dict()["watermark_run"] is None

    @pytest.mark.parametrize(
        "total, done, failed, expected",
        [
            (3, 1, 0, {"total": 3, "done": 1, "failed": 0, "active": True}),
            (3, 2, 1, {"total": 3, "done": 2, "failed": 1, "active": False}),
            (0, 0, 0, {"total": 0, "done": 0, "failed": 0, "active": False}),
            # a recounted job never pushes the run past its total
            (2, 3, 1, {"total": 2, "done": 2, "failed": 0, "active": False}),
        ],
    )
    def test_state(self, total, done, failed, expected):
        lib = self._library(
            watermark_run_id="run",
            watermark_run_total=total,
            watermark_run_done=done,
            watermark_run_failed=failed,
        )
        assert lib.watermark_run_state() == expected
        assert lib.to_dict()["watermark_run"] == expected

    @pytest.mark.parametrize("hours, active", [(5, True), (7, False)])
    def test_unfinished_run_older_than_stale_limit_is_not_active(self, hours, active):
        """A lost job must not keep the run (button disabled, SPA polling) active."""
        from datetime import datetime, timedelta, timezone

        lib = self._library(
            watermark_run_id="run",
            watermark_run_total=3,
            watermark_run_done=1,
            watermark_run_failed=0,
            watermark_run_started_at=datetime.now(timezone.utc) - timedelta(hours=hours),
        )
        assert lib.watermark_run_state()["active"] is active
