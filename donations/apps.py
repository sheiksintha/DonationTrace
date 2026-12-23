from django.apps import AppConfig
from django.db.backends.signals import connection_created


def _configure_sqlite_connection(sender, connection, **kwargs):
    """Enforce foreign-key checks on SQLite connections without altering journal_mode."""
    if connection.vendor == 'sqlite':
        with connection.cursor() as cursor:
            cursor.execute('PRAGMA foreign_keys = ON;')


class DonationsConfig(AppConfig):
    name = 'donations'

    def ready(self):
        from . import checks  # noqa: F401
        connection_created.connect(
            _configure_sqlite_connection,
            dispatch_uid='donations_configure_sqlite_fk',
        )
