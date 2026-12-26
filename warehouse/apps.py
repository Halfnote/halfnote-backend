from django.apps import AppConfig
from django.db.backends.signals import connection_created


def make_shared_catalog_read_only(connection, **kwargs):
    if connection.alias == 'warehouse':
        connection.connection.set_session(readonly=True)


class WarehouseConfig(AppConfig):
    name = 'warehouse'

    def ready(self):
        connection_created.connect(make_shared_catalog_read_only)
