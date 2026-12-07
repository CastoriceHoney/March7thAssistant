from pathlib import Path
from typing import Optional


def detect_server_for_game_path(game_path: Optional[str]) -> Optional[str]:
    if not game_path:
        return None
    target = Path(game_path)
    game_dir = target if target.is_dir() else target.parent
    if not target.is_dir() and target.name.lower() != "starrail.exe":
        return None
    info = game_dir / "StarRail_Data" / "app.info"
    try:
        names = tuple(line.strip() for line in info.read_text(encoding="utf-8-sig").strip().splitlines())
    except (OSError, UnicodeError):
        return None
    return {
        ("miHoYo", "崩坏：星穹铁道"): "cn",
        ("Cognosphere", "Star Rail"): "global",
    }.get(names)
