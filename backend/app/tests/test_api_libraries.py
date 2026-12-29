"""
Tests for the JSON API libraries endpoints: /api/v1/libraries/*

Coverage targets:
  GET    /api/v1/libraries           list photographer's libraries
  POST   /api/v1/libraries           create library
  PATCH  /api/v1/libraries/<id>      rename library
  DELETE /api/v1/libraries/<id>      soft-delete library
"""

from unittest.mock import PropertyMock, patch

import pytest

from models import db, User, Role, Library, SubscriptionType
from services.token import create_token

BASE = "/api/v1/libraries"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def auth_header(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def make_token(user: User) -> str:
    return create_token(user.id, user.email, [r.name for r in user.roles])


def _patch_library_limit(max_libraries: int):
    return patch.object(
        User,
        "effective_limits",
        new_callable=PropertyMock,
        return_value={
            "max_libraries": max_libraries,
            "max_images_per_library": 5000,
            "max_storage_bytes": 10**9,
        },
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def photographer_role():
    role = Role(name="photographer", description="Photographer")
    db.session.add(role)
    db.session.commit()
    return role


@pytest.fixture
def photographer(photographer_role):
    user = User(
        email="photo@test.com", active=True,
        subscription=SubscriptionType.premium,
    )
    user.set_password("PhotoPass123!")
    user.roles.append(photographer_role)
    db.session.add(user)
    db.session.commit()
    return user


@pytest.fixture
def other_photographer(photographer_role):
    user = User(
        email="other@test.com", active=True,
        subscription=SubscriptionType.premium,
    )
    user.set_password("OtherPass123!")
    user.roles.append(photographer_role)
    db.session.add(user)
    db.session.commit()
    return user


@pytest.fixture
def library(photographer):
    lib = Library(user_id=photographer.id, name="Wedding 2025")
    db.session.add(lib)
    db.session.commit()
    return lib


# ---------------------------------------------------------------------------
# GET /api/v1/libraries
# ---------------------------------------------------------------------------


class TestListLibraries:
    def test_returns_200_for_photographer(self, client, photographer):
        token = make_token(photographer)
        res = client.get(BASE, headers=auth_header(token))
        assert res.status_code == 200

    def test_returns_empty_list_when_no_libraries(self, client, photographer):
        token = make_token(photographer)
        res = client.get(BASE, headers=auth_header(token))
        data = res.get_json()
        assert data["libraries"] == []
        assert data["total"] == 0

    def test_returns_existing_libraries(self, client, photographer, library):
        token = make_token(photographer)
        res = client.get(BASE, headers=auth_header(token))
        data = res.get_json()
        assert data["total"] == 1
        assert data["libraries"][0]["name"] == "Wedding 2025"

    def test_returns_max_libraries(self, client, photographer):
        token = make_token(photographer)
        res = client.get(BASE, headers=auth_header(token))
        assert res.get_json()["max_libraries"] == 1000

    def test_does_not_return_deleted_libraries(self, client, photographer, library):
        from datetime import datetime, timezone

        library.deleted_at = datetime.now(timezone.utc)
        db.session.commit()
        token = make_token(photographer)
        res = client.get(BASE, headers=auth_header(token))
        assert res.get_json()["total"] == 0

    def test_does_not_return_other_photographers_libraries(
        self, client, photographer, other_photographer
    ):
        lib = Library(user_id=other_photographer.id, name="Other Library")
        db.session.add(lib)
        db.session.commit()
        token = make_token(photographer)
        res = client.get(BASE, headers=auth_header(token))
        assert res.get_json()["total"] == 0

    def test_cover_url_is_null_without_cover(self, client, photographer, library):
        res = client.get(BASE, headers=auth_header(make_token(photographer)))
        assert res.get_json()["libraries"][0]["cover_url"] is None

    def test_cover_url_is_presigned_from_cover_key(self, client, photographer, library):
        library.cover_key = "photos/1/1/covers/cover-abcd1234.jpg"
        db.session.commit()
        with patch("services.covers.storage") as st:
            st.get_presigned_url.return_value = "http://signed/cover"
            res = client.get(BASE, headers=auth_header(make_token(photographer)))
        assert res.get_json()["libraries"][0]["cover_url"] == "http://signed/cover"
        st.get_presigned_url.assert_called_once_with("photos/1/1/covers/cover-abcd1234.jpg")

    def test_cover_key_itself_is_not_exposed(self, client, photographer, library):
        library.cover_key = "photos/1/1/covers/cover-abcd1234.jpg"
        db.session.commit()
        with patch("services.covers.storage") as st:
            st.get_presigned_url.return_value = "http://signed/cover"
            res = client.get(BASE, headers=auth_header(make_token(photographer)))
        assert "cover_key" not in res.get_json()["libraries"][0]

    def test_presign_error_gives_null_cover_url(self, client, photographer, library):
        library.cover_key = "photos/1/1/covers/cover-abcd1234.jpg"
        db.session.commit()
        with patch("services.covers.storage") as st:
            st.get_presigned_url.side_effect = RuntimeError("boom")
            res = client.get(BASE, headers=auth_header(make_token(photographer)))
        assert res.status_code == 200
        assert res.get_json()["libraries"][0]["cover_url"] is None

    def test_other_photographers_cover_is_not_listed(
        self, client, photographer, other_photographer
    ):
        lib = Library(
            user_id=other_photographer.id, name="Other", cover_key="photos/2/2/covers/c.jpg"
        )
        db.session.add(lib)
        db.session.commit()
        with patch("services.covers.storage") as st:
            res = client.get(BASE, headers=auth_header(make_token(photographer)))
        assert res.get_json()["libraries"] == []
        st.get_presigned_url.assert_not_called()

    def test_no_auth_returns_401(self, client):
        res = client.get(BASE)
        assert res.status_code == 401

    def test_non_photographer_returns_403(self, client, regular_user):
        token = make_token(regular_user)
        res = client.get(BASE, headers=auth_header(token))
        assert res.status_code == 403


# ---------------------------------------------------------------------------
# POST /api/v1/libraries
# ---------------------------------------------------------------------------


class TestCreateLibrary:
    def test_creates_library_and_returns_201(self, client, photographer):
        token = make_token(photographer)
        res = client.post(
            BASE, json={"name": "Summer Shoot"}, headers=auth_header(token)
        )
        assert res.status_code == 201

    def test_response_contains_id_uuid_name(self, client, photographer):
        token = make_token(photographer)
        res = client.post(
            BASE, json={"name": "Summer Shoot"}, headers=auth_header(token)
        )
        data = res.get_json()
        assert data["name"] == "Summer Shoot"
        assert "id" in data
        assert "uuid" in data

    def test_missing_name_returns_400(self, client, photographer):
        token = make_token(photographer)
        res = client.post(BASE, json={}, headers=auth_header(token))
        assert res.status_code == 400

    def test_empty_name_returns_400(self, client, photographer):
        token = make_token(photographer)
        res = client.post(BASE, json={"name": "   "}, headers=auth_header(token))
        assert res.status_code == 400

    def test_name_too_long_returns_400(self, client, photographer):
        token = make_token(photographer)
        res = client.post(BASE, json={"name": "x" * 256}, headers=auth_header(token))
        assert res.status_code == 400

    def test_library_limit_returns_422(self, client, photographer):
        token = make_token(photographer)
        with _patch_library_limit(5):
            # Fill up to max_libraries (5)
            for i in range(5):
                client.post(BASE, json={"name": f"Lib {i}"}, headers=auth_header(token))
            res = client.post(
                BASE, json={"name": "One Too Many"}, headers=auth_header(token)
            )
        assert res.status_code == 422

    def test_deleted_libraries_do_not_count_toward_limit(self, client, photographer):
        token = make_token(photographer)
        with _patch_library_limit(5):
            for i in range(5):
                r = client.post(
                    BASE, json={"name": f"Lib {i}"}, headers=auth_header(token)
                )
                lib_id = r.get_json()["id"]
            # Delete one
            client.delete(f"{BASE}/{lib_id}", headers=auth_header(token))
            # Should now be able to create again
            res = client.post(
                BASE, json={"name": "New Lib"}, headers=auth_header(token)
            )
        assert res.status_code == 201

    def test_no_auth_returns_401(self, client):
        res = client.post(BASE, json={"name": "Test"})
        assert res.status_code == 401


# ---------------------------------------------------------------------------
# PATCH /api/v1/libraries/<id>
# ---------------------------------------------------------------------------


class TestRenameLibrary:
    def test_renames_library_and_returns_200(self, client, photographer, library):
        token = make_token(photographer)
        res = client.patch(
            f"{BASE}/{library.id}", json={"name": "Renamed"}, headers=auth_header(token)
        )
        assert res.status_code == 200
        assert res.get_json()["name"] == "Renamed"

    def test_empty_body_returns_200_no_op(self, client, photographer, library):
        token = make_token(photographer)
        res = client.patch(f"{BASE}/{library.id}", json={}, headers=auth_header(token))
        assert res.status_code == 200

    def test_empty_name_returns_400(self, client, photographer, library):
        token = make_token(photographer)
        res = client.patch(f"{BASE}/{library.id}", json={"name": "  "}, headers=auth_header(token))
        assert res.status_code == 400

    def test_toggle_use_original_as_preview(self, client, photographer, library):
        token = make_token(photographer)
        res = client.patch(
            f"{BASE}/{library.id}",
            json={"use_original_as_preview": True},
            headers=auth_header(token),
        )
        assert res.status_code == 200
        assert res.get_json()["use_original_as_preview"] is True

    def test_invalid_use_original_as_preview_returns_400(self, client, photographer, library):
        token = make_token(photographer)
        res = client.patch(
            f"{BASE}/{library.id}",
            json={"use_original_as_preview": "yes"},
            headers=auth_header(token),
        )
        assert res.status_code == 400

    def test_other_photographers_library_returns_404(
        self, client, other_photographer, library
    ):
        token = make_token(other_photographer)
        res = client.patch(
            f"{BASE}/{library.id}", json={"name": "Hack"}, headers=auth_header(token)
        )
        assert res.status_code == 404

    def test_deleted_library_returns_404(self, client, photographer, library):
        from datetime import datetime, timezone

        library.deleted_at = datetime.now(timezone.utc)
        db.session.commit()
        token = make_token(photographer)
        res = client.patch(
            f"{BASE}/{library.id}", json={"name": "Renamed"}, headers=auth_header(token)
        )
        assert res.status_code == 404

    def test_no_auth_returns_401(self, client, library):
        res = client.patch(f"{BASE}/{library.id}", json={"name": "X"})
        assert res.status_code == 401

    def test_set_is_private_true_returns_200(self, client, photographer, library):
        token = make_token(photographer)
        res = client.patch(
            f"{BASE}/{library.id}",
            json={"is_private": True},
            headers=auth_header(token),
        )
        assert res.status_code == 200
        assert res.get_json()["is_private"] is True

    def test_set_is_private_false_returns_200(self, client, photographer, library):
        library.is_private = True
        from models import db
        db.session.commit()
        token = make_token(photographer)
        res = client.patch(
            f"{BASE}/{library.id}",
            json={"is_private": False},
            headers=auth_header(token),
        )
        assert res.status_code == 200
        assert res.get_json()["is_private"] is False

    def test_invalid_is_private_returns_400(self, client, photographer, library):
        token = make_token(photographer)
        res = client.patch(
            f"{BASE}/{library.id}",
            json={"is_private": "yes"},
            headers=auth_header(token),
        )
        assert res.status_code == 400

    def test_is_private_returned_in_library_list(self, client, photographer, library):
        token = make_token(photographer)
        res = client.get(BASE, headers=auth_header(token))
        data = res.get_json()
        assert "is_private" in data["libraries"][0]


# ---------------------------------------------------------------------------
# DELETE /api/v1/libraries/<id>
# ---------------------------------------------------------------------------


class TestGalleryPassword:
    def _patch(self, client, user, library_id, value):
        return client.patch(
            f"{BASE}/{library_id}",
            json={"password": value},
            headers=auth_header(make_token(user)),
        )

    def _stored_hash(self, library):
        db.session.expire_all()
        return db.session.get(Library, library.id).password_hash

    def test_set_change_and_remove(self, client, photographer, library):
        res = self._patch(client, photographer, library.id, "  summer2026  ")
        assert res.status_code == 200
        assert res.get_json()["has_password"] is True
        first = self._stored_hash(library)
        assert first.startswith("$argon2id$")
        assert db.session.get(Library, library.id).verify_password("summer2026")

        self._patch(client, photographer, library.id, "winter2026")
        assert self._stored_hash(library) != first

        res = self._patch(client, photographer, library.id, None)
        assert res.status_code == 200
        assert res.get_json()["has_password"] is False
        assert self._stored_hash(library) is None

    def test_other_patch_keeps_the_password(self, client, photographer, library):
        self._patch(client, photographer, library.id, "summer2026")
        stored = self._stored_hash(library)
        client.patch(
            f"{BASE}/{library.id}",
            json={"name": "Renamed"},
            headers=auth_header(make_token(photographer)),
        )
        assert self._stored_hash(library) == stored

    @pytest.mark.parametrize("value", ["a" * 6, "a" * 128])
    def test_length_limits_are_accepted(self, client, photographer, library, value):
        assert self._patch(client, photographer, library.id, value).status_code == 200

    @pytest.mark.parametrize("value", ["", "a" * 5, "  abcde  ", "a" * 129])
    def test_wrong_length_returns_400(self, client, photographer, library, value):
        res = self._patch(client, photographer, library.id, value)
        assert res.status_code == 400
        assert res.get_json() == {
            "error": "Gallery password must be between 6 and 128 characters"
        }
        assert self._stored_hash(library) is None

    @pytest.mark.parametrize("value", [123456, True, ["secret1"], {"a": 1}])
    def test_wrong_type_returns_400(self, client, photographer, library, value):
        res = self._patch(client, photographer, library.id, value)
        assert res.status_code == 400
        assert res.get_json() == {"error": "password must be a string or null"}

    def test_other_photographers_library_returns_404(
        self, client, other_photographer, library
    ):
        res = self._patch(client, other_photographer, library.id, "summer2026")
        assert res.status_code == 404
        assert self._stored_hash(library) is None

    def test_responses_hold_neither_password_nor_hash(
        self, client, photographer, library
    ):
        headers = auth_header(make_token(photographer))
        patched = self._patch(client, photographer, library.id, "summer2026")
        listed = client.get(BASE, headers=headers)
        detail = client.get(f"{BASE}/uuid/{library.uuid}", headers=headers)
        assert listed.get_json()["libraries"][0]["has_password"] is True
        assert detail.get_json()["has_password"] is True
        for res in (patched, listed, detail):
            body = res.get_data(as_text=True)
            assert "summer2026" not in body
            assert "argon2" not in body
            assert "password_hash" not in body


class TestDeleteLibrary:
    def test_soft_deletes_library_and_returns_204(self, client, photographer, library):
        token = make_token(photographer)
        res = client.delete(f"{BASE}/{library.id}", headers=auth_header(token))
        assert res.status_code == 204

    def test_deleted_library_disappears_from_list(self, client, photographer, library):
        token = make_token(photographer)
        client.delete(f"{BASE}/{library.id}", headers=auth_header(token))
        res = client.get(BASE, headers=auth_header(token))
        assert res.get_json()["total"] == 0

    def test_deleted_at_is_set_in_db(self, client, photographer, library):
        token = make_token(photographer)
        client.delete(f"{BASE}/{library.id}", headers=auth_header(token))
        db.session.refresh(library)
        assert library.deleted_at is not None

    def test_other_photographers_library_returns_404(
        self, client, other_photographer, library
    ):
        token = make_token(other_photographer)
        res = client.delete(f"{BASE}/{library.id}", headers=auth_header(token))
        assert res.status_code == 404

    def test_already_deleted_returns_404(self, client, photographer, library):
        from datetime import datetime, timezone

        library.deleted_at = datetime.now(timezone.utc)
        db.session.commit()
        token = make_token(photographer)
        res = client.delete(f"{BASE}/{library.id}", headers=auth_header(token))
        assert res.status_code == 404

    def test_no_auth_returns_401(self, client, library):
        res = client.delete(f"{BASE}/{library.id}")
        assert res.status_code == 401


# ---------------------------------------------------------------------------
# GET /api/v1/libraries — pagination
# ---------------------------------------------------------------------------


class TestListLibrariesPagination:
    def _make_libraries(self, photographer, count):
        for i in range(count):
            db.session.add(Library(user_id=photographer.id, name=f"Library {i}"))
        db.session.commit()

    def test_response_includes_pagination_fields(self, client, photographer, library):
        token = make_token(photographer)
        res = client.get(BASE, headers=auth_header(token))
        data = res.get_json()
        assert "total" in data
        assert "page" in data
        assert "page_size" in data
        assert "has_more" in data

    def test_default_page_is_1(self, client, photographer, library):
        token = make_token(photographer)
        data = client.get(BASE, headers=auth_header(token)).get_json()
        assert data["page"] == 1

    def test_total_reflects_all_libraries(self, client, photographer):
        self._make_libraries(photographer, 5)
        token = make_token(photographer)
        data = client.get(BASE, headers=auth_header(token)).get_json()
        assert data["total"] == 5

    def test_has_more_false_when_all_fit_on_page(self, client, photographer):
        self._make_libraries(photographer, 3)
        token = make_token(photographer)
        data = client.get(f"{BASE}?page_size=10", headers=auth_header(token)).get_json()
        assert data["has_more"] is False

    def test_has_more_true_when_more_pages_exist(self, client, photographer):
        self._make_libraries(photographer, 5)
        token = make_token(photographer)
        data = client.get(f"{BASE}?page_size=3", headers=auth_header(token)).get_json()
        assert data["has_more"] is True
        assert len(data["libraries"]) == 3

    def test_page_2_returns_remaining_items(self, client, photographer):
        self._make_libraries(photographer, 5)
        token = make_token(photographer)
        data = client.get(f"{BASE}?page=2&page_size=3", headers=auth_header(token)).get_json()
        assert len(data["libraries"]) == 2
        assert data["has_more"] is False


# ---------------------------------------------------------------------------
# PATCH public_upload_enabled
# ---------------------------------------------------------------------------


class TestPatchPublicUploadEnabled:
    @pytest.fixture
    def library(self, photographer):
        lib = Library(user_id=photographer.id, name="Test Library")
        db.session.add(lib)
        db.session.commit()
        return lib

    def test_patch_public_upload_enabled_true(self, client, photographer, library):
        token = make_token(photographer)
        res = client.patch(
            f"{BASE}/{library.id}",
            json={"public_upload_enabled": True},
            headers=auth_header(token),
        )
        assert res.status_code == 200
        assert res.get_json()["public_upload_enabled"] is True

    def test_patch_public_upload_enabled_invalid_type(self, client, photographer, library):
        token = make_token(photographer)
        res = client.patch(
            f"{BASE}/{library.id}",
            json={"public_upload_enabled": "yes"},
            headers=auth_header(token),
        )
        assert res.status_code == 400
