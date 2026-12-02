import asyncio
import gzip
import logging
import os
from pathlib import Path

from app.core.exec_sql import DSN, close_db, exec_sql, get_connection, init_db

logger = logging.getLogger(__name__)

SUPPORTED_DUMP_SUFFIXES = (".sql", ".sql.gz", ".dump", ".backup", ".pgdump", ".tar")


def resolve_pg_dump_dir() -> Path:
    """Resolves and ensures the gitignored pg_dump directory exists."""
    pg_dump_dir = Path(__file__).resolve().parents[4] / "data" / "pg_dump"
    pg_dump_dir.mkdir(parents=True, exist_ok=True)
    return pg_dump_dir


async def _is_db_populated() -> bool:
    """Checks whether core course tables already contain data."""
    async with get_connection() as conn:
        return bool(await conn.fetchval("SELECT EXISTS (SELECT 1 FROM semesters LIMIT 1)"))


async def _run_restore_command(cmd: list[str], stdin_bytes: bytes | None = None) -> None:
    """Executes a PostgreSQL restore command and raises on non-zero exit."""
    env = os.environ.copy()
    if db_pwd := os.getenv("DB_PWD"):
        env["PGPASSWORD"] = db_pwd

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    stdout, stderr = await proc.communicate(input=stdin_bytes)
    if stdout:
        logger.debug(stdout.decode(errors="replace"))
    if proc.returncode != 0:
        err_msg = stderr.decode(errors="replace").strip()
        raise RuntimeError(f"Command {' '.join(cmd)} failed ({proc.returncode}): {err_msg}")


async def _restore_dump_file(dump_file: Path) -> None:
    """Restores a single PostgreSQL dump file (.sql, .sql.gz, or pg_restore archive)."""
    name_lower = dump_file.name.lower()
    if name_lower.endswith(".sql.gz"):
        decompressed = await asyncio.to_thread(lambda: gzip.decompress(dump_file.read_bytes()))
        await _run_restore_command(
            ["psql", DSN, "-v", "ON_ERROR_STOP=1"],
            stdin_bytes=decompressed,
        )
    elif name_lower.endswith(".sql"):
        await _run_restore_command(["psql", DSN, "-v", "ON_ERROR_STOP=1", "-f", str(dump_file)])
    else:
        await _run_restore_command(
            [
                "pg_restore",
                "--no-owner",
                "--no-privileges",
                "--clean",
                "--if-exists",
                "-d",
                DSN,
                str(dump_file),
            ]
        )


async def bootstrap_db() -> dict[str, int] | None:
    """Bootstraps DB from PostgreSQL dump files located in data/pg_dump."""
    try:
        await init_db()
        await exec_sql(command_name="create_tables")
        await exec_sql(command_name="tutors/bootstrap_tutor")

        if await _is_db_populated():
            logger.info("DB already populated; skipping pg_dump bootstrap.")
            return {"restored_files": 0}

        pg_dump_dir = resolve_pg_dump_dir()
        dump_files = sorted(
            p
            for p in pg_dump_dir.iterdir()
            if p.is_file() and p.name.lower().endswith(SUPPORTED_DUMP_SUFFIXES)
        )

        if not dump_files:
            logger.info("No pg_dump files found in %s; skipping restore.", pg_dump_dir)
            return {"restored_files": 0}

        for dump_file in dump_files:
            logger.info("Restoring database from %s...", dump_file.name)
            await _restore_dump_file(dump_file)

        summary = {"restored_files": len(dump_files)}
        logger.info("DB bootstrap complete: %s", summary)
        return summary
    except Exception as e:
        logger.exception("Error occurred during pg_dump bootstrap", exc_info=e)
        return None
    finally:
        await close_db()
