from django.conf import settings
from django.db import DEFAULT_DB_ALIAS


def is_shared_catalog():
    """Whether local dev is reading another database's catalog, usually production's."""
    return settings.WAREHOUSE_DB != DEFAULT_DB_ALIAS


class WarehouseRouter:
    def db_for_read(self, model, **hints):
        return settings.WAREHOUSE_DB if model._meta.app_label == 'warehouse' else None

    db_for_write = db_for_read

    def allow_migrate(self, db, app_label, **hints):
        # The shared catalog's schema is migrated by the production deploy only.
        return False if db == 'warehouse' else None
