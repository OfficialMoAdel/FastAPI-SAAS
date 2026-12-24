"""Entry point for running the ARQ background worker with optimal settings."""

import sys

from arq.cli import cli

from src.app.core.logger import get_logger, setup_logging


def main() -> None:
    """Configure structured logging, install uvloop on Unix, and run the ARQ worker (P2-C 42.4)."""
    setup_logging()
    logger = get_logger(__name__)

    if sys.platform != "win32":
        try:
            import uvloop

            uvloop.install()
            logger.info("Configured uvloop as the event loop for the worker")
        except ImportError:
            logger.warning("uvloop not installed, falling back to default asyncio event loop")

    # Execute ARQ CLI
    # Provide the default settings path if no arguments are provided
    if len(sys.argv) == 1:
        sys.argv.append("src.app.core.worker.settings.WorkerSettings")

    cli()


if __name__ == "__main__":
    main()
