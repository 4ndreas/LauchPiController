from __future__ import annotations

import argparse
from pathlib import Path
from typing import Sequence

from launch_pi_controller.backend import LaunchPiBackend
from launch_pi_controller.config import BackendConfig, default_config_path, load_config


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Pi Launchpad Controller runtime")
    parser.add_argument(
        "--backend",
        action="store_true",
        help="Run the headless UDP JSON backend instead of the pygame touchscreen UI.",
    )
    parser.add_argument(
        "--backend-bind-host",
        dest="backend_bind_host",
        default=None,
        help="Override the backend bind host from config.json.",
    )
    parser.add_argument(
        "--backend-port",
        dest="backend_port",
        type=int,
        default=None,
        help="Override the backend UDP port from config.json.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    base_dir = Path(__file__).resolve().parent
    if args.backend:
        backend_cfg = None
        if args.backend_bind_host is not None or args.backend_port is not None:
            config = load_config(default_config_path(base_dir))
            backend_cfg = BackendConfig(
                bind_host=args.backend_bind_host or config.backend.bind_host,
                port=args.backend_port or int(config.backend.port),
            )
        backend = LaunchPiBackend(base_dir, backend_cfg)
        try:
            return backend.run()
        finally:
            backend.close()

    from launch_pi_controller.app import LaunchPiControllerApp

    return LaunchPiControllerApp(base_dir).run()


if __name__ == "__main__":
    raise SystemExit(main())
