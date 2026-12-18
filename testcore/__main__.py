# Copyright (c) 2026 Alessandro Ricco
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
# See LICENSE file for details.

"""Entry point for running TestCore server."""

import argparse
import asyncio
import logging
import sys
from .server import run_server


def setup_logging(loglevel: str = 'info'):
    """Configure logging."""
    level = getattr(logging, loglevel.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        handlers=[
            logging.StreamHandler(sys.stdout)
        ]
    )


def parse_args():
    """Parse command-line arguments (spec §11)."""
    parser = argparse.ArgumentParser(
        description='TestCore Server',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python -m testcore                           # Start on 127.0.0.1:6399
  python -m testcore --port 6400               # Custom port
  python -m testcore --bind 0.0.0.0 --port 6399  # Listen on all interfaces
  python -m testcore --loglevel debug          # Enable debug logging
  python -m testcore --bench bench.cfg         # Load instruments at startup
  python -m testcore --journal-file run.log    # Write the journal to a file too
"""
    )

    parser.add_argument(
        '--bind',
        default='127.0.0.1',
        help='Listen address (default: 127.0.0.1)'
    )

    parser.add_argument(
        '--port',
        type=int,
        default=6399,
        help='Listen port - 6399 by spec to avoid Redis conflicts (default: 6399)'
    )

    parser.add_argument(
        '--driver-timeout',
        type=float,
        default=5.0,
        help='Watchdog timeout in seconds for driver calls (default: 5.0)'
    )

    parser.add_argument(
        '--max-clients',
        type=int,
        default=64,
        help='Maximum simultaneous client connections (default: 64)'
    )

    parser.add_argument(
        '--journal-size',
        type=int,
        default=1000,
        help='Journal ring buffer size (default: 1000)'
    )

    parser.add_argument(
        '--journal-file',
        metavar='FILE',
        default=None,
        help='Append every journal line to this file as well; it is kept '
             'under 5 MB, with one previous file as FILE.1 (default: no file)'
    )

    parser.add_argument(
        '--bench',
        metavar='FILE',
        default=None,
        help='Bench config file: load instruments at startup (default: none)'
    )

    parser.add_argument(
        '--loglevel',
        choices=['debug', 'info', 'warning', 'error'],
        default='info',
        help='Logging verbosity (default: info)'
    )

    return parser.parse_args()


def main():
    """Main entry point."""
    args = parse_args()
    setup_logging(args.loglevel)

    logger = logging.getLogger(__name__)
    from . import __version__
    logger.info(f"TestCore Server v{__version__}")
    logger.info(f"Starting server on {args.bind}:{args.port}")

    # Initialize registry with driver timeout before starting server
    from .instruments import get_registry
    get_registry(driver_timeout=args.driver_timeout)
    logger.info(f"Driver timeout: {args.driver_timeout}s")

    # Initialize journal with configured size
    from .journal import get_journal
    journal = get_journal(maxlen=args.journal_size)
    logger.info(f"Journal size: {args.journal_size}")
    if args.journal_file:
        # Asked for and not available: do not start without the witness
        try:
            journal.open_file(args.journal_file)
        except OSError as e:
            sys.exit(f"cannot open the journal file {args.journal_file}: {e}")
        logger.info(f"Journal file: {args.journal_file}")

    try:
        asyncio.run(run_server(args.bind, args.port, args.max_clients,
                               bench_file=args.bench))
    except KeyboardInterrupt:
        print("\nShutdown complete")


if __name__ == "__main__":
    main()
