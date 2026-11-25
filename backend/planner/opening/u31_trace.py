"""Sanitized Universe 31 first-96h empirical constants extracted from PostgreSQL telemetry."""

from __future__ import annotations

from types import MappingProxyType

# Bot first connected at t = 2.3805h after initial Tutorial 1-5 bootstrap; speedup=20.0x.
U31_SPEEDUP_FACTOR: float = 20.0
U31_BOT_START_H: float = 2.3805
U31_HORIZON_H: float = 96.0

U31_HW_COORDS: str = "02:380:12"
U31_HW_TEMP_C: int = 31
U31_HW_FIELDS_MAX: int = 230
U31_START_STOCK: tuple[float, float, float, float] = (2707.0, 432.0, 7095.0, 974.0)

U31_HW_START_LEVELS: MappingProxyType[str, int] = MappingProxyType(
    {
        "b1": 12,
        "b2": 11,
        "b3": 11,
        "b4": 8,
        "b5": 13,
        "b7": 4,
        "b8": 1,
        "b9": 2,
        "b10": 2,
        "b11": 5,
        "b12": 4,
        "b13": 5,
        "b14": 3,
    }
)

U31_RES_START_LEVELS: MappingProxyType[str, int] = MappingProxyType(
    {
        "r1": 0,
        "r2": 2,
        "r3": 2,
        "r4": 4,
        "r5": 0,
        "r6": 0,
        "r7": 0,
        "r8": 0,
        "r9": 0,
        "r10": 0,
    }
)

U31_HW_END_LEVELS: MappingProxyType[str, int] = MappingProxyType(
    {
        "b1": 22,
        "b2": 22,
        "b3": 21,
        "b4": 17,
        "b5": 24,
        "b7": 9,
        "b8": 8,
        "b9": 8,
        "b10": 7,
        "b11": 5,
        "b12": 4,
        "b13": 5,
        "b14": 3,
    }
)

U31_RES_END_LEVELS: MappingProxyType[str, int] = MappingProxyType(
    {
        "r1": 10,
        "r2": 7,
        "r3": 6,
        "r4": 8,
        "r5": 8,
        "r6": 0,
        "r7": 6,
        "r8": 0,
        "r9": 4,
        "r10": 4,
    }
)

# Observed >15-minute offline/outage spans (hours from T0) during [2.38h, 96.0h].
U31_OUTAGES_H: tuple[tuple[float, float], ...] = (
    (6.23, 6.49),
    (12.26, 12.89),
    (19.09, 19.57),
    (24.59, 25.34),
    (28.10, 28.81),
    (34.08, 37.32),
    (38.29, 38.62),
    (39.81, 40.72),
    (41.84, 42.97),
    (43.03, 43.28),
    (43.97, 46.76),
    (47.06, 47.31),
    (48.66, 48.91),
    (49.28, 49.62),
    (52.69, 54.32),
    (54.42, 59.17),
    (68.33, 68.59),
    (71.18, 72.34),
    (76.57, 77.90),
    (78.78, 79.04),
)

# Kept colonies settled in U31 0-96h: (coords, temp_c, fields_max, roll_tries, buildings_96h).
U31_COLONIES: tuple[tuple[str, int, int, int, dict[str, int]], ...] = (
    (
        "02:379:05",
        -15,
        315,
        3,
        {
            "b1": 20,
            "b2": 17,
            "b3": 16,
            "b4": 12,
            "b5": 19,
            "b7": 7,
            "b8": 5,
            "b9": 7,
            "b10": 5,
            "b11": 5,
            "b12": 4,
            "b13": 5,
        },
    ),
    (
        "02:380:08",
        28,
        334,
        4,
        {
            "b1": 20,
            "b2": 12,
            "b3": 15,
            "b4": 15,
            "b5": 20,
            "b7": 9,
            "b8": 5,
            "b9": 7,
            "b10": 6,
            "b11": 5,
            "b12": 4,
            "b13": 5,
            "b14": 3,
        },
    ),
    (
        "02:380:06",
        0,
        337,
        4,
        {
            "b1": 18,
            "b2": 14,
            "b3": 17,
            "b4": 10,
            "b5": 19,
            "b7": 7,
            "b8": 2,
            "b9": 5,
            "b10": 4,
            "b11": 5,
            "b12": 4,
            "b13": 5,
        },
    ),
    (
        "02:379:04",
        10,
        302,
        5,
        {"b1": 20, "b2": 17, "b3": 15, "b4": 11, "b5": 19, "b7": 8, "b8": 1, "b9": 0, "b10": 5, "b11": 5, "b12": 4},
    ),
    (
        "02:379:06",
        3,
        320,
        4,
        {"b1": 15, "b2": 16, "b3": 18, "b4": 12, "b5": 18, "b7": 7, "b8": 1, "b9": 0, "b10": 5, "b11": 5},
    ),
    (
        "02:381:08",
        -1,
        330,
        1,
        {"b1": 19, "b2": 15, "b3": 15, "b4": 10, "b5": 19, "b7": 7, "b8": 1, "b9": 0, "b10": 4, "b11": 5},
    ),
    (
        "02:381:10",
        3,
        333,
        3,
        {"b1": 15, "b2": 11, "b3": 10, "b4": 6, "b5": 15, "b7": 5, "b8": 1, "b9": 0, "b10": 3, "b11": 4},
    ),
    (
        "02:381:04",
        10,
        325,
        7,
        {"b1": 16, "b2": 9, "b3": 9, "b4": 7, "b5": 14, "b7": 5, "b8": 1, "b9": 0, "b10": 3, "b11": 4},
    ),
    (
        "02:381:07",
        1,
        327,
        4,
        {"b1": 15, "b2": 9, "b3": 9, "b4": 6, "b5": 14, "b7": 5, "b8": 1, "b9": 0, "b10": 2, "b11": 4},
    ),
    (
        "02:381:05",
        0,
        304,
        6,
        {"b1": 9, "b2": 8, "b3": 7, "b4": 5, "b5": 10, "b7": 4, "b8": 1, "b9": 0, "b10": 0, "b11": 3},
    ),
)

# Measured 0-96h raid + recycle + tutorial loot/rewards amortized per hour over [2.38h, 96h].
U31_RAID_INCOME_PER_H: MappingProxyType[str, float] = MappingProxyType(
    {
        "pig_iron": 3500.0,
        "metal": 4500.0,
        "kryptonite": 5500.0,
        "spice": 3500.0,
    }
)

U31_CHECKPOINTS: MappingProxyType[str, float] = MappingProxyType(
    {
        "r4_8_h": 48.04,
        "first_s8_launch_h": 62.68,
        "eleven_planets_h": 83.71,
        "speq_per_h_96h": 487439.5,
    }
)
