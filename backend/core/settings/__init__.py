"""Canonical strategy settings schema, strict validator, and reference generators."""

from __future__ import annotations

from backend.core.settings.docs import (
    export_frontend_settings_schema,
    generate_settings_reference_markdown,
)
from backend.core.settings.profiles import (
    AUTONOMOUS_PROFILE_VALUES,
    AUTONOMY_PROFILES,
    PROFILE_MANAGED_KEYS,
    SAFE_PROFILE_VALUES,
    VALID_APPLIABLE_PROFILES,
    apply_profile_to_dict,
    profile_values_for,
    resolve_post_patch_autonomy_profile,
)
from backend.core.settings.schema import (
    DEFAULT_FLEET_RESEARCH_TARGETS,
    DEFAULT_SHIPYARD_TARGETS,
    REMOVED_GA_NN_FIELDS,
    SETTING_GROUPS,
    VALID_AUTONOMY_PROFILES,
    VALID_HUB_LENDER_RESERVE_MODES,
    VALID_OPERATOR_ALERT_HOSTILE_MODES,
    VALID_PLANNER_MODES,
    VALID_PLANNER_VALUATIONS,
    VALID_PLAYSTYLES,
    SettingControlKind,
    SettingDefaultValue,
    SettingGroupSpec,
    SettingKind,
    SettingOption,
    SettingSpec,
)
from backend.core.settings.validator import (
    ALL_SETTING_SPECS,
    SETTING_SPEC_BY_KEY,
    SettingsValidationError,
    normalize_loaded_settings,
    normalize_planner_mode,
    validate_config_patch,
)

__all__ = [
    "ALL_SETTING_SPECS",
    "AUTONOMOUS_PROFILE_VALUES",
    "AUTONOMY_PROFILES",
    "DEFAULT_FLEET_RESEARCH_TARGETS",
    "DEFAULT_SHIPYARD_TARGETS",
    "PROFILE_MANAGED_KEYS",
    "REMOVED_GA_NN_FIELDS",
    "SAFE_PROFILE_VALUES",
    "SETTING_GROUPS",
    "SETTING_SPEC_BY_KEY",
    "SettingControlKind",
    "SettingDefaultValue",
    "SettingGroupSpec",
    "SettingKind",
    "SettingOption",
    "SettingSpec",
    "SettingsValidationError",
    "VALID_APPLIABLE_PROFILES",
    "VALID_AUTONOMY_PROFILES",
    "VALID_HUB_LENDER_RESERVE_MODES",
    "VALID_OPERATOR_ALERT_HOSTILE_MODES",
    "VALID_PLANNER_MODES",
    "VALID_PLANNER_VALUATIONS",
    "VALID_PLAYSTYLES",
    "apply_profile_to_dict",
    "export_frontend_settings_schema",
    "generate_settings_reference_markdown",
    "normalize_loaded_settings",
    "normalize_planner_mode",
    "profile_values_for",
    "resolve_post_patch_autonomy_profile",
    "validate_config_patch",
]
