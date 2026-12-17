from __future__ import annotations

import argparse

from rumiaxis.frontends.server import main as run_server


def main() -> None:
    parser = argparse.ArgumentParser(
        description="RumiAxis v2 Goose UX yerel web sunucusu (sadece 127.0.0.1)"
    )
    parser.add_argument(
        "--config",
        default="configs/full.yaml",
        help="YAML yapılandırma dosyası (varsayılan: configs/full.yaml)",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Dinleme adresi (güvenlik gereği yalnızca 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Port numarası (varsayılan: 8765)",
    )
    args = parser.parse_args()
    run_server(config_path=args.config, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
