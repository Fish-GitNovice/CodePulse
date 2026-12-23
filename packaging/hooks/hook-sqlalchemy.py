"""APScheduler opens its local jobs database with the stdlib SQLite driver."""

excludedimports = ["sqlalchemy.testing"]
hiddenimports = [
    "sqlite3",
    "sqlalchemy.dialects.sqlite.pysqlite",
    "sqlalchemy.sql.default_comparator",
    "sqlalchemy.ext.baked",
]
