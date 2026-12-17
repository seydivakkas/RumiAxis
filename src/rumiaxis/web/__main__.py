from __future__ import annotations

import argparse

from rumiaxis.web.server import main as run_server


def main() -> None:
    parser = argparse.ArgumentParser(description="RumiAxis v2 Goose UX Web Sunucusu")
    parser.add_argument("--config", default="configs/full.yaml", help="YAML yapılandırma dosyası")
    parser.add_argument("--host", default=None, help="Dinleme adresi (varsayılan: config web.host)")
    parser.add_argument("--port", type=int, default=None, help="Port numarası (varsayılan: config web.port)")
    args = parser.parse_args()
    run_server(config_path=args.config, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
