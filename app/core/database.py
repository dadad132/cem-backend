from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncGenerator

from sqlmodel import SQLModel
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy import event

from .config import get_settings

_settings = get_settings()

_initialized: bool = False

# Columns added after the project table first existed. Kept here so every
# SQLite engine (tests, scripts, workers) and the long-lived data.db startup
# helper use exactly the same idempotent, PRAGMA-guarded migration.
PROJECT_QUOTATION_COLUMNS = (
    ("project", "quotation_filename", "VARCHAR(255)"),
    ("project", "quotation_original_name", "VARCHAR(255)"),
    ("project", "quotation_content_type", "VARCHAR(100)"),
    ("project", "quotation_size", "INTEGER"),
    ("project", "quotation_uploaded_at", "TIMESTAMP"),
)
# The workspace counter is reserved atomically before a file is written. It
# makes the per-company storage cap safe across concurrent requests/workers.
WORKSPACE_QUOTATION_COLUMNS = (
    ("workspace", "quotation_bytes", "INTEGER NOT NULL DEFAULT 0"),
)
QUOTATION_COLUMNS = PROJECT_QUOTATION_COLUMNS + WORKSPACE_QUOTATION_COLUMNS

# Weekly report preferences added to EmailSettings after the table existed.
# Used by both the async schema check and the testable startup helper below.
EMAIL_SETTINGS_WEEKLY_COLUMNS = (
    ("emailsettings", "weekly_report_enabled", "BOOLEAN NOT NULL DEFAULT 0"),
    ("emailsettings", "weekly_report_recipients", "VARCHAR"),
    ("emailsettings", "weekly_report_include_projects", "BOOLEAN NOT NULL DEFAULT 1"),
    ("emailsettings", "weekly_report_include_tickets", "BOOLEAN NOT NULL DEFAULT 1"),
)

MESHCENTRAL_SETTINGS_EXTRA_COLUMNS = (
    ("meshcentralsettings", "default_mesh_id", "VARCHAR"),
    ("meshcentralsettings", "default_mesh_name", "VARCHAR"),
    ("meshcentralsettings", "local_install_path", "VARCHAR"),
    ("meshcentralsettings", "local_port", "INTEGER"),
)

# Scoped API keys added after the apikey table first existed. Nullable columns
# leave legacy keys with full workspace access; the boolean defaults to false.
API_KEY_SCOPE_COLUMNS = (
    ("apikey", "scopes", "VARCHAR"),
    ("apikey", "allowed_company", "VARCHAR"),
    ("apikey", "allowed_email", "VARCHAR"),
    ("apikey", "allowed_email_domain", "VARCHAR"),
    ("apikey", "allowed_project_ids", "VARCHAR"),
    ("apikey", "allow_internal_comments", "BOOLEAN NOT NULL DEFAULT 0"),
    ("apikey", "webhook_url", "VARCHAR"),
    ("apikey", "webhook_secret", "VARCHAR"),
    ("apikey", "webhook_events", "VARCHAR"),
)

# Two-way sync: the partner's own ticket/work-order reference. Nullable so
# older tickets simply have no link until one is supplied.
TICKET_EXTERNAL_REF_COLUMNS = (
    ("ticket", "external_ref", "VARCHAR"),
)

# SQLite uses StaticPool by default with aiosqlite, so we don't set pool parameters
# For production with PostgreSQL, you would add: pool_size=10, max_overflow=20
engine: AsyncEngine = create_async_engine(
    _settings.database_url,
    echo=False,  # Disable SQL logging for performance
    future=True,
    pool_pre_ping=True,  # Check connections are alive
)

# Enable WAL mode and busy timeout for SQLite to allow concurrent reads/writes.
# Without WAL, every write acquires an exclusive lock blocking all other operations,
# which causes the email scheduler to timeout when the database is busy.
@event.listens_for(engine.sync_engine, "connect")
def _set_sqlite_pragma(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=30000")  # Wait up to 30s for locks
    cursor.execute("PRAGMA synchronous=NORMAL")  # Safe with WAL, better performance
    cursor.close()

async_session_factory = sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
    autocommit=False,
)


async def init_models() -> None:
    # Import models to register tables
    from app import models  # noqa: F401
    async with engine.begin() as conn:
        # Ensure WAL mode is active (belt-and-suspenders with the connect event listener)
        if engine.url.get_backend_name().startswith("sqlite"):
            await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            await conn.exec_driver_sql("PRAGMA busy_timeout=30000")
            await conn.exec_driver_sql("PRAGMA synchronous=NORMAL")
        # For SQLite dev usage: if schema drift is detected (e.g., missing columns
        # after model changes), drop and recreate all tables to avoid runtime errors.
        try:
            if engine.url.get_backend_name().startswith("sqlite"):
                # Drift check for user table (workspace_id) and task table (new scheduling columns)
                res_user = await conn.exec_driver_sql('PRAGMA table_info("user")')
                user_cols = [row[1] for row in res_user.fetchall()]
                need_rebuild = False
                # Rebuild if critical columns are missing
                for col in ("workspace_id", "preferred_meeting_platform", "email_verified", "verification_code", "verification_expires_at"):
                    if user_cols and col not in user_cols:
                        need_rebuild = True

                res_task = await conn.exec_driver_sql('PRAGMA table_info("task")')
                task_cols = [row[1] for row in res_task.fetchall()]
                expected_task_cols = {"start_date", "start_time", "due_date", "due_time"}
                if task_cols and not expected_task_cols.issubset(set(task_cols)):
                    need_rebuild = True

                # Note: project_member table check removed - table should be added via manual migration
                # to avoid losing data. The table structure is created by SQLModel.metadata.create_all
                # if it doesn't exist, without dropping existing tables.

                if need_rebuild:
                    await conn.run_sync(SQLModel.metadata.drop_all)
        except Exception:
            # Best-effort; continue to create_all
            pass
        await conn.run_sync(SQLModel.metadata.create_all)

        # create_all adds missing tables but never missing columns. Ensure the
        # ones added after a table already existed, here rather than only in
        # lifespan, so scripts, workers and tests that never run lifespan still
        # get a schema matching the models.
        if engine.url.get_backend_name().startswith("sqlite"):
            for table, column, ddl in (
                ("user", "is_superadmin", "BOOLEAN NOT NULL DEFAULT 0"),
                ("user", "display_name", "VARCHAR"),
                ("user", "created_at", "TIMESTAMP"),
                ("incoming_email_account", "imap_uid_state", "VARCHAR"),
                ("incoming_email_account", "ms365_tenant_id", "VARCHAR"),
                ("incoming_email_account", "ms365_client_id", "VARCHAR"),
                ("incoming_email_account", "ms365_client_secret", "VARCHAR"),
                ("incoming_email_account", "ms365_refresh_token", "VARCHAR"),
                ("incoming_email_account", "ms365_needs_reconnect", "BOOLEAN NOT NULL DEFAULT 0"),
                ("incoming_email_account", "ms365_oauth_tenant_id", "VARCHAR"),
                ("incoming_email_account", "ms365_oauth_client_id", "VARCHAR"),
                ("incoming_email_account", "ms365_oauth_client_secret", "VARCHAR"),
                ("ticket", "close_type", "VARCHAR"),
                ("ticketsignature", "signer_role", "VARCHAR"),
                ("ticket", "job_client_branch", "VARCHAR"),
                ("task", "customer_branch", "VARCHAR"),
                ("ticket", "due_date", "TIMESTAMP"),
                ("task", "close_type", "VARCHAR"),
                ("task", "completed_at", "TIMESTAMP"),
                ("workspace", "timezone", "VARCHAR"),
                ("workspace", "comment_timezone", "VARCHAR"),
                ("user", "dashboard_assigned_only", "BOOLEAN NOT NULL DEFAULT 0"),
                ("user", "default_landing_page", "VARCHAR"),
                *QUOTATION_COLUMNS,
                *EMAIL_SETTINGS_WEEKLY_COLUMNS,
                *MESHCENTRAL_SETTINGS_EXTRA_COLUMNS,
                *API_KEY_SCOPE_COLUMNS,
                *TICKET_EXTERNAL_REF_COLUMNS,
            ):
                try:
                    res = await conn.exec_driver_sql(f'PRAGMA table_info("{table}")')
                    cols = {row[1] for row in res.fetchall()}
                    if cols and column not in cols:
                        await conn.exec_driver_sql(
                            f'ALTER TABLE "{table}" ADD COLUMN {column} {ddl}'
                        )
                except Exception:
                    # Best effort; lifespan reports properly on a real startup
                    pass
            try:
                # SQLModel metadata creates this index on fresh DBs; upgraded
                # ones need it too so ?external_ref= stays indexed.
                await conn.exec_driver_sql(
                    'CREATE INDEX IF NOT EXISTS ix_ticket_external_ref ON ticket(external_ref)'
                )
            except Exception:
                pass
            try:
                await apply_data_changes(conn)
            except Exception:
                pass


async def apply_data_changes(conn) -> None:
    """One-time changes to existing data. Each is numbered in the database's
    own PRAGMA user_version, so it runs once per database (a restored older
    backup gets it again) and never undoes later choices."""
    version = (await conn.exec_driver_sql("PRAGMA user_version")).scalar() or 0
    if version < 1:
        # Ticket pop-ups muted for everyone without access to all tickets;
        # admins and "all tickets" users keep theirs (new users: see
        # muted_by_default in app/models/notification.py)
        await conn.exec_driver_sql(
            'UPDATE "user" SET mute_ticket_notifications = 1 '
            'WHERE is_admin = 0 AND can_see_all_tickets = 0'
        )
        await conn.exec_driver_sql("PRAGMA user_version = 1")
    if version < 2:
        # Times follow the server's own clock unless a company picked another
        # zone. UTC was only ever the default, and comments no longer have a
        # zone of their own (see app/core/clock.py).
        await conn.exec_driver_sql(
            "UPDATE workspace SET timezone = NULL "
            "WHERE timezone IS NULL OR TRIM(timezone) = '' OR UPPER(TRIM(timezone)) = 'UTC'"
        )
        await conn.exec_driver_sql("UPDATE workspace SET comment_timezone = NULL")
        await conn.exec_driver_sql("PRAGMA user_version = 2")
    if version < 3:
        # A super admin that already chose a company left the projects it made
        # with no company behind, where it could no longer open them
        await conn.exec_driver_sql(
            'UPDATE project SET workspace_id = '
            '(SELECT u.workspace_id FROM "user" u WHERE u.id = project.owner_id) '
            'WHERE workspace_id IS NULL AND owner_id IN '
            '(SELECT id FROM "user" WHERE is_superadmin = 1 AND workspace_id IS NOT NULL)'
        )
        await conn.exec_driver_sql("PRAGMA user_version = 3")
    if version < 4:
        # Finished work is now dated by archived_at. Tasks finished before that
        # column existed have none, so give them the date the old counts used.
        await conn.exec_driver_sql(
            "UPDATE task SET archived_at = updated_at WHERE status = 'done' AND archived_at IS NULL"
        )
        await conn.exec_driver_sql("PRAGMA user_version = 4")
    if version < 5:
        # Marking a task done no longer archives it: the finish time moved to
        # completed_at. Give older finished tasks the date the old reports used
        # so "done this week" does not lose history after the upgrade.
        await conn.exec_driver_sql(
            "UPDATE task SET completed_at = archived_at "
            "WHERE status = 'done' AND completed_at IS NULL AND archived_at IS NOT NULL"
        )
        await conn.exec_driver_sql("PRAGMA user_version = 5")
    if version < 6:
        # Existing paperwork predates the workspace quota counter. Seed it from
        # the linked rows so the first new upload cannot exceed the cap.
        try:
            workspace_cols = {
                row[1] for row in
                (await conn.exec_driver_sql('PRAGMA table_info("workspace")')).fetchall()
            }
            project_cols = {
                row[1] for row in
                (await conn.exec_driver_sql('PRAGMA table_info("project")')).fetchall()
            }
            if 'quotation_bytes' in workspace_cols and 'quotation_size' in project_cols:
                await conn.exec_driver_sql(
                    'UPDATE workspace SET quotation_bytes = COALESCE(('
                    'SELECT SUM(quotation_size) FROM project '
                    'WHERE project.workspace_id = workspace.id '
                    'AND quotation_size IS NOT NULL), 0)'
                )
                # Only mark complete once the backfill actually ran; a schema
                # that missed the ALTER gets another chance on the next startup.
                await conn.exec_driver_sql("PRAGMA user_version = 6")
        except Exception:
            # Best effort: init_models() already reports schema problems through
            # the normal startup path.
            pass


async def ensure_initialized() -> None:
    global _initialized
    if not _initialized:
        await init_models()
        _initialized = True


def _ensure_startup_columns(label: str, columns) -> None:
    """PRAGMA-guarded ALTERs for a long-lived data.db, used at startup.

    init_models() already does this for every SQLite engine (tests, scripts and
    workers included). Real startups also run against a data.db that predates
    these columns, so keep the same guarded ALTER there. Both PRAGMA checks
    make this a no-op on databases that are already current.
    """
    try:
        import sqlite3
        from pathlib import Path

        db_path = Path("data.db")
        if not db_path.exists():
            return
        conn = sqlite3.connect(str(db_path), timeout=30)
        try:
            for table, column, ddl in columns:
                cols = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
                if cols and column not in cols:
                    conn.execute(f'ALTER TABLE "{table}" ADD COLUMN {column} {ddl}')
                    conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        # A locked or read-only file must not stop the server from starting;
        # init_models() reports schema problems through the normal log path.
        import logging

        logging.getLogger(__name__).warning(
            f"Could not migrate {label}: {exc}"
        )


def ensure_user_preference_columns() -> None:
    """Web-only user preferences added after the user table first existed."""
    _ensure_startup_columns("user preference columns", (
        ("user", "dashboard_assigned_only", "BOOLEAN NOT NULL DEFAULT 0"),
        ("user", "default_landing_page", "VARCHAR"),
    ))


def ensure_project_quotation_columns() -> None:
    """Quotation metadata and the company quota counter added after launch."""
    _ensure_startup_columns("quotation columns", QUOTATION_COLUMNS)


def _weekly_report_db_path() -> Path:
    """The SQLite file behind the configured database URL (or ./data.db)."""
    from sqlalchemy.engine import make_url

    url = make_url(_settings.database_url)
    if url.get_backend_name() == 'sqlite' and url.database and url.database != ':memory:':
        return Path(url.database)
    return Path("data.db")


def _ensure_email_settings_weekly_columns(db_path: Path) -> None:
    """PRAGMA-guarded ALTERs for the weekly report settings on a long-lived DB.

    init_models() covers every SQLite engine, but deployed databases may predate
    these columns. Takes an explicit path so the migration can be tested against
    a throwaway file without touching the live one.
    """
    import logging
    import sqlite3

    path = Path(db_path)
    if not path.exists():
        return
    try:
        conn = sqlite3.connect(str(path), timeout=30)
        try:
            cols = {row[1] for row in conn.execute('PRAGMA table_info("emailsettings")')}
            if not cols:                 # an old database with no such table yet
                return
            for _, column, ddl in EMAIL_SETTINGS_WEEKLY_COLUMNS:
                if column not in cols:
                    conn.execute(f'ALTER TABLE emailsettings ADD COLUMN {column} {ddl}')
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        logging.getLogger(__name__).error("Could not migrate weekly report columns on %s: %s", path, exc)


def _ensure_api_key_scope_columns(db_path: Path) -> None:
    """PRAGMA-guarded ALTERs for scoped API key columns on a long-lived DB.

    init_models() covers every SQLite engine, but deployed databases may predate
    these columns. The explicit path keeps this helper testable without touching
    the live data.db; repeated runs are no-ops.
    """
    import logging
    import sqlite3

    path = Path(db_path)
    if not path.exists():
        return
    try:
        conn = sqlite3.connect(str(path), timeout=30)
        try:
            cols = {row[1] for row in conn.execute('PRAGMA table_info("apikey")')}
            if not cols:                 # an old database with no such table yet
                return
            for _, column, ddl in API_KEY_SCOPE_COLUMNS:
                if column not in cols:
                    conn.execute(f'ALTER TABLE apikey ADD COLUMN {column} {ddl}')
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        logging.getLogger(__name__).error("Could not migrate API key columns on %s: %s", path, exc)


def ensure_api_key_scope_columns() -> None:
    """Startup migration for the configured SQLite database."""
    _ensure_api_key_scope_columns(_weekly_report_db_path())


def _ensure_ticket_external_ref_column(db_path: Path) -> None:
    """PRAGMA-guarded ALTER for the two-way sync reference on a long-lived DB.

    Kept separate from init_models() so the explicit startup path is testable
    without touching the live data.db. Repeating it is a no-op.
    """
    import logging
    import sqlite3

    path = Path(db_path)
    if not path.exists():
        return
    try:
        conn = sqlite3.connect(str(path), timeout=30)
        try:
            cols = {row[1] for row in conn.execute('PRAGMA table_info("ticket")')}
            if not cols:                 # an old database with no ticket table yet
                return
            for _, column, ddl in TICKET_EXTERNAL_REF_COLUMNS:
                if column not in cols:
                    conn.execute(f'ALTER TABLE ticket ADD COLUMN {column} {ddl}')
            conn.execute('CREATE INDEX IF NOT EXISTS ix_ticket_external_ref ON ticket(external_ref)')
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        logging.getLogger(__name__).error("Could not migrate ticket external ref on %s: %s", path, exc)


def ensure_ticket_external_ref_column() -> None:
    """Startup migration for the configured SQLite database."""
    _ensure_ticket_external_ref_column(_weekly_report_db_path())


@asynccontextmanager
async def lifespan(app):  # FastAPI lifespan
    # Initialize database
    await init_models()
    ensure_user_preference_columns()
    ensure_project_quotation_columns()
    _ensure_email_settings_weekly_columns(_weekly_report_db_path())
    ensure_api_key_scope_columns()
    ensure_ticket_external_ref_column()

    # Setup graceful shutdown handlers
    from app.core.shutdown import shutdown_handler
    shutdown_handler.setup_handlers()
    
    import logging
    logger = logging.getLogger(__name__)
    
    # ─── Schema fixes ───────────────────────────────────────────────
    # These MUST run before any schedulers start, since the schedulers
    # read/write these tables. Direct sqlite3 connections use timeout
    # to avoid hanging if another process holds a lock.
    
    # Fix ticketattachment.uploaded_by_id NOT NULL constraint
    # The model says Optional[int] but the DB column may still have NOT NULL from original create
    # SQLite doesn't support ALTER COLUMN, so we recreate the table if needed
    try:
        import sqlite3
        from pathlib import Path
        
        db_path = Path("data.db")
        if db_path.exists():
            conn = sqlite3.connect(str(db_path), timeout=30)
            cursor = conn.cursor()
            
            # Check if uploaded_by_id is NOT NULL (notnull=1 in pragma)
            cursor.execute('PRAGMA table_info("ticketattachment")')
            cols = {row[1]: row for row in cursor.fetchall()}
            # PRAGMA table_info columns: cid, name, type, notnull, dflt_value, pk
            if "uploaded_by_id" in cols and cols["uploaded_by_id"][3] == 1:
                logger.info("🔧 Fixing ticketattachment.uploaded_by_id NOT NULL constraint...")
                cursor.execute("PRAGMA foreign_keys=OFF")
                cursor.execute("BEGIN TRANSACTION")
                try:
                    cursor.execute("""
                        CREATE TABLE ticketattachment_new (
                            id INTEGER PRIMARY KEY,
                            ticket_id INTEGER NOT NULL REFERENCES ticket(id),
                            comment_id INTEGER REFERENCES ticketcomment(id),
                            filename VARCHAR NOT NULL,
                            file_path VARCHAR NOT NULL,
                            file_size INTEGER NOT NULL,
                            mime_type VARCHAR,
                            uploaded_by_id INTEGER REFERENCES "user"(id),
                            uploaded_at TIMESTAMP DEFAULT (CURRENT_TIMESTAMP)
                        )
                    """)
                    cursor.execute("""
                        INSERT INTO ticketattachment_new
                            (id, ticket_id, comment_id, filename, file_path, file_size, mime_type, uploaded_by_id, uploaded_at)
                        SELECT id, ticket_id, comment_id, filename, file_path, file_size, mime_type, uploaded_by_id, uploaded_at
                        FROM ticketattachment
                    """)
                    cursor.execute("DROP TABLE ticketattachment")
                    cursor.execute("ALTER TABLE ticketattachment_new RENAME TO ticketattachment")
                    # Recreate indexes
                    cursor.execute("CREATE INDEX IF NOT EXISTS ix_ticketattachment_ticket_id ON ticketattachment(ticket_id)")
                    cursor.execute("CREATE INDEX IF NOT EXISTS ix_ticketattachment_comment_id ON ticketattachment(comment_id)")
                    cursor.execute("COMMIT")
                    logger.info("✅ Fixed ticketattachment.uploaded_by_id - now allows NULL for email attachments")
                except Exception:
                    cursor.execute("ROLLBACK")
                    raise
                finally:
                    cursor.execute("PRAGMA foreign_keys=ON")
            
            conn.close()
    except Exception as e:
        logger.warning(f"⚠️  Could not fix ticketattachment schema: {e}")
    
    # Fix attachment paths from absolute to relative on startup
    try:
        import sqlite3
        from pathlib import Path
        
        db_path = Path("data.db")
        if db_path.exists():
            conn = sqlite3.connect(str(db_path), timeout=30)
            cursor = conn.cursor()
            
            # Quick fix for comment_attachment
            cursor.execute("SELECT id, file_path FROM comment_attachment WHERE file_path LIKE '/%' OR file_path LIKE '_:%'")
            rows = cursor.fetchall()
            if rows:
                logger.info(f"🔧 Fixing {len(rows)} comment attachment paths...")
                for att_id, file_path in rows:
                    uuid_filename = Path(file_path).name
                    new_path = f"app/uploads/comments/{uuid_filename}"
                    cursor.execute("UPDATE comment_attachment SET file_path = ? WHERE id = ?", (new_path, att_id))
                conn.commit()
                logger.info(f"✅ Fixed {len(rows)} comment attachment paths")
            
            conn.close()
    except Exception as e:
        logger.warning(f"⚠️  Could not fix attachment paths: {e}")
    
    # Add gui_theme column to workspace table (added for 5-theme system)
    try:
        import sqlite3
        from pathlib import Path
        db_path = Path("data.db")
        if db_path.exists():
            conn = sqlite3.connect(str(db_path), timeout=30)
            cursor = conn.cursor()
            cursor.execute('PRAGMA table_info("workspace")')
            ws_cols = {row[1] for row in cursor.fetchall()}
            if ws_cols and "gui_theme" not in ws_cols:
                logger.info("🔧 Adding gui_theme column to workspace...")
                cursor.execute("ALTER TABLE workspace ADD COLUMN gui_theme VARCHAR DEFAULT 'crimson'")
                conn.commit()
                logger.info("✅ Added workspace.gui_theme")
            if ws_cols and "anthropic_api_key" not in ws_cols:
                cursor.execute("ALTER TABLE workspace ADD COLUMN anthropic_api_key VARCHAR")
                conn.commit()
            if ws_cols and "bubbles_ai_provider" not in ws_cols:
                cursor.execute("ALTER TABLE workspace ADD COLUMN bubbles_ai_provider VARCHAR")
                conn.commit()
            if ws_cols and "comment_time_format" not in ws_cols:
                cursor.execute("ALTER TABLE workspace ADD COLUMN comment_time_format VARCHAR DEFAULT '12hr'")
                conn.commit()
                logger.info("✅ Added workspace.comment_time_format")
            if ws_cols and "comment_timezone" not in ws_cols:
                cursor.execute("ALTER TABLE workspace ADD COLUMN comment_timezone VARCHAR")
                conn.commit()
                logger.info("✅ Added workspace.comment_timezone")
            conn.close()
    except Exception as e:
        logger.warning(f"⚠️  Could not migrate workspace schema: {e}")

    # Ensure support KB tables exist (added after initial deploy)
    # create_all handles this for new installs; belt-and-suspenders for upgrades
    try:
        import sqlite3
        from pathlib import Path
        db_path = Path("data.db")
        if db_path.exists():
            conn = sqlite3.connect(str(db_path), timeout=30)
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='supportconversation'")
            if not cursor.fetchone():
                logger.info("🔧 Creating supportconversation / supportarticle / supportcategory tables...")
                # Let SQLModel create them via create_all (already called above)
                # but in case it missed them, do a targeted create_all with those models registered
                from app.models.support_kb import SupportArticle, SupportConversation, SupportCategory  # noqa
                conn.close()
                async with engine.begin() as conn2:
                    await conn2.run_sync(SQLModel.metadata.create_all)
                logger.info("✅ Support tables created")
            else:
                conn.close()
    except Exception as e:
        logger.warning(f"⚠️  Could not verify support tables: {e}")

    # Add email_account column to processedmail and change unique constraint
    # from global message_id to per-account (message_id + email_account)
    try:
        import sqlite3
        from pathlib import Path
        
        db_path = Path("data.db")
        if db_path.exists():
            conn = sqlite3.connect(str(db_path), timeout=30)
            cursor = conn.cursor()
            
            cursor.execute('PRAGMA table_info("processedmail")')
            pm_cols = {row[1] for row in cursor.fetchall()}
            
            if "email_account" not in pm_cols:
                logger.info("🔧 Adding email_account column to processedmail...")
                cursor.execute("PRAGMA foreign_keys=OFF")
                cursor.execute("BEGIN TRANSACTION")
                try:
                    cursor.execute("ALTER TABLE processedmail ADD COLUMN email_account VARCHAR NOT NULL DEFAULT ''")
                    # Drop old unique indexes on message_id alone (may have different names)
                    cursor.execute("DROP INDEX IF EXISTS ix_processedmail_message_id")
                    cursor.execute("DROP INDEX IF EXISTS ix_processedmail_message_id_unique")
                    # Create new composite unique index
                    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_processedmail_msg_account ON processedmail(message_id, email_account)")
                    # Re-create regular indexes
                    cursor.execute("CREATE INDEX IF NOT EXISTS ix_processedmail_message_id ON processedmail(message_id)")
                    cursor.execute("CREATE INDEX IF NOT EXISTS ix_processedmail_email_account ON processedmail(email_account)")
                    cursor.execute("COMMIT")
                    logger.info("✅ Added email_account column - dedup is now per-account")
                except Exception:
                    cursor.execute("ROLLBACK")
                    raise
                finally:
                    cursor.execute("PRAGMA foreign_keys=ON")
            
            conn.close()
    except Exception as e:
        logger.warning(f"⚠️  Could not migrate processedmail schema: {e}")
    
    # ── Comprehensive task table column migration ──────────────────────
    # Covers all columns that may be absent on databases created before
    # the corresponding migration scripts were run manually.
    try:
        import sqlite3
        from pathlib import Path
        db_path = Path("data.db")
        if db_path.exists():
            conn = sqlite3.connect(str(db_path), timeout=30)
            cursor = conn.cursor()
            cursor.execute('PRAGMA table_info("task")')
            t_cols = {row[1] for row in cursor.fetchall()}
            task_ensure = {
                # customer info (added for job card / task-completion form)
                "customer_name":              "VARCHAR",
                "customer_surname":           "VARCHAR",
                "customer_email":             "VARCHAR",
                "customer_phone":             "VARCHAR",
                "customer_office_number":     "VARCHAR",
                # billable line items
                "billable_traveling":         "VARCHAR",
                "billable_labour_onsite":     "VARCHAR",
                "billable_remote_labour":     "VARCHAR",
                "billable_equipment_used":    "VARCHAR",
                # non-billable line items (kept for backwards compatibility)
                "non_billable_traveling":     "VARCHAR",
                "non_billable_labour_onsite": "VARCHAR",
                "non_billable_remote_labour": "VARCHAR",
                "non_billable_equipment_used":"VARCHAR",
                # completion notes
                "completion_notes":           "VARCHAR",
                # scheduling / display
                "tags":                       "VARCHAR",
                "working_days":               "VARCHAR DEFAULT '0,1,2,3,4'",
                "estimated_hours":            "FLOAT",
                "time_spent_hours":           "FLOAT",
                "is_archived":                "BOOLEAN NOT NULL DEFAULT 0",
                "archived_at":                "TIMESTAMP",
                "completed_at":               "TIMESTAMP",
                "parent_task_id":             "INTEGER",
            }
            added = []
            for col, col_type in task_ensure.items():
                if t_cols and col not in t_cols:
                    cursor.execute(f"ALTER TABLE task ADD COLUMN {col} {col_type}")
                    added.append(col)
            if added:
                conn.commit()
                logger.info(f"✅ Added task columns: {', '.join(added)}")
            conn.close()
    except Exception as e:
        logger.warning(f"⚠️  Could not migrate task schema: {e}")

    # ── Comprehensive ticket table column migration ─────────────────────
    # Covers all columns that may be absent on older production databases.
    try:
        import sqlite3
        from pathlib import Path
        db_path = Path("data.db")
        if db_path.exists():
            conn = sqlite3.connect(str(db_path), timeout=30)
            cursor = conn.cursor()
            cursor.execute('PRAGMA table_info("ticket")')
            tkt_cols = {row[1] for row in cursor.fetchall()}
            ticket_ensure = {
                # job card client details (latest addition)
                "job_client_name":            "VARCHAR",
                "job_client_surname":         "VARCHAR",
                "job_client_phone":           "VARCHAR",
                "job_client_office_number":   "VARCHAR",
                # billable line items
                "billable_traveling":         "VARCHAR",
                "billable_labour_onsite":     "VARCHAR",
                "billable_remote_labour":     "VARCHAR",
                "billable_equipment_used":    "VARCHAR",
                # non-billable line items (kept for backwards compatibility)
                "non_billable_traveling":     "VARCHAR",
                "non_billable_labour_onsite": "VARCHAR",
                "non_billable_remote_labour": "VARCHAR",
                "non_billable_equipment_used":"VARCHAR",
                # closing details
                "closing_notes":              "VARCHAR",
                # guest fields
                "guest_office_number":        "VARCHAR",
                # scheduling / archive
                "working_days":               "VARCHAR DEFAULT '0,1,2,3,4'",
                "scheduled_date":             "TIMESTAMP",
                "is_archived":                "BOOLEAN NOT NULL DEFAULT 0",
                "archived_at":                "TIMESTAMP",
                "closed_by_id":               "INTEGER",
                "related_project_id":         "INTEGER",
                "related_task_id":            "INTEGER",
            }
            added = []
            for col, col_type in ticket_ensure.items():
                if tkt_cols and col not in tkt_cols:
                    cursor.execute(f"ALTER TABLE ticket ADD COLUMN {col} {col_type}")
                    added.append(col)
            if added:
                conn.commit()
                logger.info(f"✅ Added ticket columns: {', '.join(added)}")
            conn.close()
    except Exception as e:
        logger.warning(f"⚠️  Could not migrate ticket schema: {e}")

    # ── Super admin (server operator) column ───────────────────────────
    # The super admin is the only role allowed to back up and restore the
    # whole server. The account is not seeded here: it is claimed once, by
    # the first person to visit /web/login/superadmin. See
    # web_superadmin_login in app/web/routes.py.
    try:
        import sqlite3
        from pathlib import Path
        db_path = Path("data.db")
        if db_path.exists():
            conn = sqlite3.connect(str(db_path), timeout=30)
            cursor = conn.cursor()
            cursor.execute('PRAGMA table_info("user")')
            user_cols = {row[1] for row in cursor.fetchall()}
            if user_cols and "is_superadmin" not in user_cols:
                logger.info("🔧 Adding is_superadmin column to user...")
                cursor.execute(
                    "ALTER TABLE user ADD COLUMN is_superadmin BOOLEAN NOT NULL DEFAULT 0"
                )
                conn.commit()
                logger.info("✅ Added user.is_superadmin")

            cursor.execute("SELECT COUNT(*) FROM user WHERE is_superadmin = 1")
            if cursor.fetchone()[0] == 0:
                logger.warning(
                    "⚠️  No super admin yet. The first person to open "
                    "/web/login/superadmin will claim the role — do this now, "
                    "before the server is reachable by anyone else."
                )
            conn.close()
    except Exception as e:
        logger.warning(f"⚠️  Could not check super admin column: {e}")

    # ── Timers left running on resolved/closed tickets ─────────────────
    # End them when the ticket was finished, so their time is right
    try:
        from app.core.work_timer import stop_timers_left_running
        async with async_session_factory() as db:
            stopped = await stop_timers_left_running(db)
        if stopped:
            logger.info(f"✅ Stopped {stopped} timer(s) left running on resolved/closed tickets")
    except Exception as e:
        logger.warning(f"⚠️  Could not stop timers on finished tickets: {e}")

    # ─── Background schedulers ──────────────────────────────────────
    # Start these AFTER all schema fixes are done, so they don't read
    # tables that are being modified.
    
    # Start automatic backup system
    from app.core.backup import backup_manager
    
    try:
        await backup_manager.start_auto_backup()
        logger.info("✅ Automatic backup system started")
    except Exception as e:
        logger.error(f"⚠️  Failed to start backup system: {e}")

    # Start per-company backups. The server-wide backup above stays as the
    # operator's disaster-recovery net; this one gives each company its own
    # restorable archive containing only its data.
    try:
        from app.core.tenant_backup import (
            start_workspace_backup_scheduler, verify_scope_coverage
        )
        coverage = verify_scope_coverage("data.db")
        if coverage["unmapped"]:
            logger.warning(
                "⚠️  Tables missing from the tenant scope map (excluded from "
                f"per-company backups): {', '.join(coverage['unmapped'])}"
            )
        asyncio.create_task(start_workspace_backup_scheduler())
        logger.info("✅ Per-company backup scheduler started")
    except Exception as e:
        logger.warning(f"⚠️  Per-company backup scheduler not started: {e}")
    
    # Start email-to-ticket scheduler (V2 - uses database settings)
    try:
        from app.core.email_scheduler_v2 import start_email_scheduler
        await start_email_scheduler()
        logger.info("✅ Email-to-Ticket scheduler started (V2 - database config)")
    except Exception as e:
        logger.warning(f"⚠️  Email-to-Ticket scheduler not started: {e}")
    
    # Start system log cleanup scheduler (deletes logs older than 7 days)
    try:
        from app.core.system_logger import start_log_cleanup_scheduler, cleanup_old_logs
        await cleanup_old_logs()  # Run once on startup
        asyncio.create_task(start_log_cleanup_scheduler())
        logger.info("✅ System log cleanup scheduler started")
    except Exception as e:
        logger.warning(f"⚠️  System log cleanup scheduler not started: {e}")
    
    # Start data retention scheduler (cleans notifications, bot conversations, behavior tracking)
    try:
        from app.core.data_retention import start_data_retention_scheduler, cleanup_old_data
        await cleanup_old_data()  # Run once on startup
        asyncio.create_task(start_data_retention_scheduler())
        logger.info("✅ Data retention scheduler started")
    except Exception as e:
        logger.warning(f"⚠️  Data retention scheduler not started: {e}")

    # Weekly report to each Board View project with a linked e-mail, Mondays 08:00
    try:
        from app.core.project_weekly_report import start_weekly_report_scheduler
        asyncio.create_task(start_weekly_report_scheduler())
        logger.info("✅ Weekly project report scheduler started")
    except Exception as e:
        logger.warning(f"⚠️  Weekly project report scheduler not started: {e}")
    
    yield
    
    # Cleanup on shutdown - execute graceful shutdown sequence
    try:
        logger.info("🛑 Application shutdown requested...")
        await shutdown_handler.shutdown_sequence()
        
        # Stop email scheduler
        from app.core.email_scheduler_v2 import stop_email_scheduler
        await stop_email_scheduler()
        logger.info("✅ Email-to-Ticket scheduler stopped")
    except Exception as e:
        logger.error(f"⚠️  Error during graceful shutdown: {e}")


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency that yields an AsyncSession.

    Note: do NOT wrap this with @asynccontextmanager — FastAPI expects an async
    generator (uses `yield`) and will manage the context for the dependency.
    Returning the context manager object causes the dependency to be the
    context manager itself, which doesn't have DB methods like `execute`.
    """
    await ensure_initialized()
    async with async_session_factory() as session:
        yield session
