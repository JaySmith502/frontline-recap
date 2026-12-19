"""Runs against the compose database (`make test`)."""

from recap import db


def test_app_role_is_subject_to_row_level_security() -> None:
    db.assert_rls_effective()  # raises if the role is superuser or BYPASSRLS
