from __future__ import annotations

import importlib
import os
import socket
import unittest
from unittest import mock


class DatabaseConfigTests(unittest.TestCase):
    def test_get_database_url_falls_back_to_localhost_when_postgres_is_unresolvable(self) -> None:
        from adam.db import config as db_config

        with mock.patch.dict(
            os.environ,
            {
                "POSTGRES_HOST": "postgres",
                "POSTGRES_PORT": "5432",
                "POSTGRES_DB": "adam",
                "POSTGRES_USER": "adam",
                "POSTGRES_PASSWORD": "secret",
            },
            clear=False,
        ):
            with mock.patch.object(
                db_config.socket,
                "getaddrinfo",
                side_effect=socket.gaierror("host not found"),
            ):
                url = db_config.get_database_url()

        self.assertEqual(url, "postgresql+psycopg://adam:secret@localhost:5432/adam")

    def test_get_database_url_keeps_postgres_when_hostname_resolves(self) -> None:
        from adam.db import config as db_config

        with mock.patch.dict(
            os.environ,
            {
                "POSTGRES_HOST": "postgres",
                "POSTGRES_PORT": "5432",
                "POSTGRES_DB": "adam",
                "POSTGRES_USER": "adam",
                "POSTGRES_PASSWORD": "secret",
            },
            clear=False,
        ):
            with mock.patch.object(
                db_config.socket,
                "getaddrinfo",
                return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 5432))],
            ):
                url = db_config.get_database_url()

        self.assertEqual(url, "postgresql+psycopg://adam:secret@postgres:5432/adam")


class DatabaseSessionRetryTests(unittest.TestCase):
    def test_ensure_db_initialized_respects_retry_cooldown_after_failure(self) -> None:
        from adam.db import session as db_session

        session_module = importlib.reload(db_session)
        self.addCleanup(importlib.reload, db_session)

        with mock.patch.object(session_module, "_ensure_engine_is_usable"):
            with mock.patch.object(session_module, "init_db", return_value=False) as init_db_mock:
                with mock.patch.object(session_module.os, "getpid", return_value=1234):
                    with mock.patch.object(session_module.time, "monotonic", side_effect=[100.0, 105.0]):
                        first_result = session_module.ensure_db_initialized()
                        second_result = session_module.ensure_db_initialized()

        self.assertFalse(first_result)
        self.assertFalse(second_result)
        init_db_mock.assert_called_once()
