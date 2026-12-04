"""File entry point for hosts that supervise a worker script by path."""
from gopro_video_repair.worker import main

if __name__ == '__main__':
    raise SystemExit(main())
