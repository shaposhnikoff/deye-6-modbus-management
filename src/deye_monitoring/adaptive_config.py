"""Bounded settings shared by the simulator and foreground controller."""

from dataclasses import dataclass, fields
from pathlib import Path

import yaml


@dataclass(frozen=True)
class Settings:
    critical_v: int = 200
    decrease_v: int = 205
    increase_v: int = 215
    step_up_a: int = 5
    step_down_a: int = 10
    stable_s: int = 300
    cooldown_s: int = 1800
    max_cooldown_s: int = 14400
    poll_s: int = 1
    hourly_limit: int = 10
    daily_limit: int = 30
    early_rollback: bool = False

    def __post_init__(self):
        for f in fields(self):
            if type(getattr(self, f.name)) is not f.type:
                raise ValueError(f"Неверный тип параметра {f.name}")
        if not 200 <= self.critical_v < self.decrease_v < self.increase_v <= 253 or (
            self.decrease_v < 205 or self.increase_v < 215
        ):
            raise ValueError("Пороги должны возрастать в пределах 200/205/215..253 В")
        if not (1 <= self.step_up_a <= 5 and 5 <= self.step_down_a <= 45):
            raise ValueError("Шаг повышения 1..5 А, снижения 5..45 А")
        if not (300 <= self.stable_s <= self.cooldown_s <= self.max_cooldown_s <= 86400):
            raise ValueError("Ожидается 300 <= stable_s <= cooldown_s <= max_cooldown_s <= 86400")
        if not (
            1 <= self.poll_s <= 10
            and 1 <= self.hourly_limit <= 10
            and self.hourly_limit <= self.daily_limit <= 30
        ):
            raise ValueError("Опрос 1..10 с, попыток не более 10 в час и 30 за сутки")


DEFAULTS = Settings()


def load_settings(path: Path | None) -> Settings:
    if path is None:
        return DEFAULTS
    try:
        source = path.read_text(encoding="utf-8")
        node = yaml.compose(source, Loader=yaml.SafeLoader)
        if not isinstance(node, yaml.MappingNode):
            raise ValueError("Ожидается YAML со списком параметров")
        keys = [key.value for key, _ in node.value if isinstance(key, yaml.ScalarNode)]
        if len(set(keys)) != len(node.value) or set(keys) - {f.name for f in fields(Settings)}:
            raise ValueError("Неизвестный или повторяющийся ключ конфигурации")
        return Settings(**yaml.safe_load(source))
    except yaml.YAMLError as exc:
        raise ValueError(f"Неверный YAML: {exc}") from exc
